from __future__ import annotations

import csv
import hashlib

import pytest
from openpyxl import Workbook

from freight_core.errors import InvalidInput, LimitExceeded
from freight_core.ingest.preview import preview_asset
from freight_core.ingest.reader import read_any
from freight_core.mapping.service import structure_digest
from freight_core.money import yuan_to_minor


def _bill_source(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(["九月运费账单"])
        writer.writerow(["行号", "承运商", "运单号", "运输段", "费用类型", "费用事件编号",
                         "金额（元）", "币种", "税口径", "冲销原行号", "凭证编号"])
        writer.writerows(rows)
    return path


def test_bill_precheck_has_local_evidence_and_a_signed_total(tmp_path):
    base = ["L01", "C", "001", "G", "基础运费", "BASE", "12.50", "人民币", "含税", "", ""]
    path = _bill_source(tmp_path / "bill.csv", [
        base, base,
        ["L02", "C", "001", "G", "等候费", "E1", "5.00", "CNY", "GROSS", "", ""],
        ["L03", "C", "001", "G", "等候费", "E1", "5.00", "CNY", "GROSS", "", ""],
        ["L04", "C", "001", "G", "等候费", "E2", "5.00", "CNY", "GROSS", "", "WAIT-2"],
        ["L05", "C", "001", "G", "等候费", "E1", "-5.00", "CNY", "GROSS", "L02", ""],
        ["L06", "C", "002", "G", "路桥费", "E3", "1.00", "CNY", "GROSS", "", ""],
    ])
    before = path.read_bytes()
    preview = preview_asset(path, header_row=2, amount_units={"amount_minor": "yuan"},
                            declared_total_minor=yuan_to_minor("35.00"))
    assert path.read_bytes() == before
    assert preview["source_digest"] == hashlib.sha256(before).hexdigest()
    assert preview["selected_sheet"] == "bill.csv"
    assert preview["mapping_status"] == "suggested"
    assert preview["row_count"] == 7
    assert preview["sample_rows"][0]["row_number"] == 3
    assert preview["sample_rows"][0]["values"]["运单号"] == "001"
    amount = next(item for item in preview["mapping_suggestions"] if item["target"] == "amount_minor")
    assert amount["source"] == "金额（元）" and amount["unit_hint"] == "yuan"
    assert amount["examples"][0]["value"] == "12.50"
    precheck = preview["precheck"]
    assert precheck["status"] == "complete"
    assert precheck["conversion_example"]["amount_minor"] == 1250
    assert [group["row_numbers"] for group in precheck["exact_duplicates"]] == [[3, 4]]
    assert [group["row_numbers"] for group in precheck["suspected_duplicates"]] == [[5, 6]]
    assert precheck["multi_fee_orders"][0]["charge_codes"] == ["BASE", "WAIT"]
    assert precheck["adjustments"] == [{"sheet": "bill.csv", "row_number": 8,
                                        "reversal_of": "L02", "amount_minor": -500}]
    assert [gap["row_number"] for gap in precheck["evidence_gaps"]] == [5, 6, 9]
    assert precheck["total"]["parsed_total_minor"] == 3600
    assert precheck["total"]["difference_minor"] == 100
    assert precheck["total"]["currency"] == "CNY"


def test_precheck_reports_amount_and_basis_gaps_without_inventing_a_difference(tmp_path):
    path = _bill_source(tmp_path / "bill.csv", [
        ["L1", "C", "", "G", "等候费", "E1", "12.50", "CNY", "含税", "", ""],
        ["L2", "C", "T2", "G", "路桥费", "E2", "12.50", "USD", "未税", "", ""],
        ["L3", "C", "T3", "G", "基础运费", "BASE", "abc", "", "", "", ""],
    ])
    unknown = preview_asset(path, header_row=2)["precheck"]
    assert unknown["status"] == "needs_configuration"
    assert unknown["issue_counts"]["AMOUNT_UNIT_REQUIRED"] == 1
    assert unknown["total"]["converted_row_count"] == 0
    actual = preview_asset(path, header_row=2, amount_units={"amount_minor": "yuan"},
                           declared_total_minor=2500)["precheck"]
    assert actual["issue_counts"]["MISSING_ORDER_REF"] == 1
    assert actual["issue_counts"]["INVALID_AMOUNT"] == 1
    assert actual["issue_counts"]["CURRENCY_UNKNOWN"] == 1
    assert actual["issue_counts"]["AMOUNT_BASIS_UNKNOWN"] == 1
    assert actual["issue_counts"]["MIXED_CURRENCIES"] == 1
    assert actual["issue_counts"]["MIXED_AMOUNT_BASES"] == 1
    assert actual["invalid_row_count"] == 1
    assert actual["total"]["converted_row_count"] == 2
    assert actual["total"]["comparable"] is False
    assert actual["total"]["difference_minor"] is None
    assert actual["total"]["parsed_total_minor"] is None
    assert actual["total"]["groups"] == [
        {"currency": "CNY", "amount_basis": "GROSS", "total_minor": 1250, "row_count": 1},
        {"currency": "USD", "amount_basis": "NET", "total_minor": 1250, "row_count": 1},
    ]


def test_explicit_mapping_declared_basis_and_bounded_pages(tmp_path):
    path = tmp_path / "custom.csv"
    path.write_text("reference,localcharge,billed\n001,WAIT,1250\n002,TOLL,300\n003,WAIT,200\n",
                    encoding="utf-8")
    preview = preview_asset(path, fields={"reference": "order_ref", "localcharge": "charge_code",
                                         "billed": "amount_minor"},
                            amount_units={"amount_minor": "minor"}, currency="人民币",
                            amount_basis="含税", declared_total_minor=1750, declared_currency="EUR",
                            offset=1, limit=1)
    assert preview["mapping_status"] == "provided"
    assert preview["import_fields"] == {"localcharge": "charge_code", "billed": "amount_minor"}
    assert preview["import_amount_units"] == {"amount_minor": "minor"}
    assert preview["next_offset"] == 2
    assert [row["row_number"] for row in preview["sample_rows"]] == [3]
    precheck = preview["precheck"]
    assert precheck["evidence_gap_count"] == 3
    assert precheck["issue_count"] == 4
    assert precheck["next_issue_offset"] == 2
    assert [(issue["code"], issue["row_number"]) for issue in precheck["issues"]] == [
        ("EVIDENCE_NOT_REFERENCED", 3),
    ]
    assert precheck["total"]["parsed_total_minor"] == 1750
    assert precheck["total"]["reason_codes"] == ["DECLARED_BASIS_MISMATCH"]
    assert precheck["total"]["difference_minor"] is None


def test_csv_header_selection_uses_original_physical_lines(tmp_path):
    path = tmp_path / "title.csv"
    path.write_bytes('标题\r\n上月 (不导入)\r\n运单号,说明\r\n002,"跨\r\n行"\r\n\r\n003,末行\r\n'.encode())
    parsed = read_any(path, sheet_name=path.name, header_row=3)
    sheet = parsed.sheets[0]
    assert sheet.header == ["运单号", "说明"]
    assert sheet.row_numbers == [4, 7]
    assert sheet.rows[0] == {"运单号": "002", "说明": "跨\r\n行"}
    assert sheet.sheet_index == 1
    with pytest.raises(InvalidInput) as invalid_header:
        read_any(path, header_row=5)
    assert invalid_header.value.field_path == "header_row"
    with pytest.raises(InvalidInput) as invalid_sheet:
        read_any(path, sheet_name="无此表")
    assert invalid_sheet.value.field_path == "sheet_name"


def test_xlsx_discovery_hidden_rows_and_cached_formula_rules(tmp_path):
    path = tmp_path / "workbook.xlsx"
    wb = Workbook()
    wb.active.title = "封面"
    wb.active.append(["运输月报"])
    sheet = wb.create_sheet("运费明细")
    sheet.sheet_state = "hidden"
    sheet.append(["九月账单"])
    sheet.append(["运单号", "费用类型", "金额（元）", "币种", "税口径"])
    sheet.append(["001", "基础运费", 12.50, "CNY", "GROSS"])
    sheet.append(["002", "路桥费", "=2+3", "CNY", "GROSS"])
    sheet.append([None, None, "=1+1"])
    sheet.row_dimensions[3].hidden = True
    wb.save(path)

    fingerprints = []
    discovery = preview_asset(path, header_row=2, on_selected=fingerprints.append)
    assert discovery["requires_sheet_selection"] and discovery["precheck"] is None
    assert discovery["source_digest"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert fingerprints == [discovery["source_digest"]]
    assert [(item["name"], item["sheet_index"]) for item in discovery["sheets"]] == [
        ("封面", 1), ("运费明细", 2),
    ]
    result = preview_asset(path, sheet_name="运费明细", header_row=2,
                           amount_units={"amount_minor": "yuan"})
    assert result["sheet_index"] == 2
    assert result["sheets"][0]["hidden"]
    assert result["sheets"][0]["no_cache_formula_cell_count"] == 2
    assert [(row["row_number"], row["hidden"]) for row in result["sample_rows"]] == [
        (3, True), (4, False), (5, False),
    ]
    assert result["sample_rows"][1]["values"]["运单号"] == "002"
    assert result["sample_rows"][1]["values"]["金额（元）"] is None
    assert result["sample_rows"][1]["parse_error"]
    assert result["precheck"]["issue_counts"]["INVALID_SOURCE_ROW"] == 2
    assert result["precheck"]["total"]["parsed_total_minor"] is None
    assert preview_asset(path, kind="other", sheet_name="运费明细", header_row=2)["precheck"] is None
    with pytest.raises(InvalidInput) as exc:
        read_any(path, sheet_name="封面", header_row=2)
    assert exc.value.field_path == "header_row"


def test_ambiguous_columns_preserve_the_source_cells(tmp_path):
    path = tmp_path / "ambiguous.csv"
    path.write_text("运单号,金额,金额\n001,200,50\n002,300,60,more\n", encoding="utf-8")
    result = preview_asset(path)
    assert result["sample_rows"][0]["cells"] == ["001", "200", "50", None]
    assert result["sample_rows"][1]["cells"] == ["002", "300", "60", "more"]
    assert result["precheck"]["issue_counts"]["DUPLICATE_COLUMNS"] == 1
    assert result["precheck"]["issue_counts"]["INVALID_SOURCE_ROW"] == 1
    hint = next(item for item in result["mapping_suggestions"] if item["source"] == "金额")
    assert hint["ambiguous"] is True
    with pytest.raises(InvalidInput):
        preview_asset(path, fields={"金额": "amount_minor"})


def test_preview_reuses_reader_cell_limit(tmp_path):
    path = tmp_path / "large.csv"
    path.write_text("金额\n" + "0" * 100_001, encoding="utf-8")
    with pytest.raises(LimitExceeded):
        preview_asset(path)


def test_header_pagination_reconstructs_the_confirmable_sheet_structure(tmp_path):
    path = tmp_path / "wide.csv"
    columns = [f"测试_{i}" for i in range(41)] + ["运单号", "金额(元)"]
    path.write_text(",".join(columns) + "\n" + ",".join(["test"] * 41 + ["01", "2.50"]) + "\n",
                    encoding="utf-8")
    first = preview_asset(path)
    second = preview_asset(path, column_offset=first["next_column_offset"])
    assert first["header"] + second["header"] == columns
    assert first["header_column_count"] == 43
    assert first["structure_digest"] == second["structure_digest"] == structure_digest("bill", columns)
    assert second["next_column_offset"] is None
    assert second["sample_rows"][0]["cells"] == ["test", "01", "2.50"]
    assert second["import_fields"] == {"运单号": "trip_ref", "金额(元)": "amount_minor"}
