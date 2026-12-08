from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from conftest import HEADERS, write_csv
from freight_core.errors import IdempotencyConflict, InvalidInput
from freight_core.reconcile.sources import RunSourceRows, location_text
from freight_core.service import ReconciliationService

START = "2026-09-01T00:00:00+08:00"
END = "2026-10-01T00:00:00+08:00"
BILL_FIELDS = {
    "账单行号": "line_id", "承运商": "carrier_id", "运单号": "trip_ref",
    "运输段": "service_leg_id", "费用类型": "charge_code", "事件号": "occurrence_id",
    "结算金额": "amount_minor", "币种": "currency", "税口径": "amount_basis",
    "运输重量": "weight", "重量单位": "weight_unit", "凭证编号": "evidence_ref",
}
BILL_VALUES = ("B1", "C1", "T1", "LEG", "过路费", "EV", "2.01", "人民币", "含税",
               "1.25", "吨", "VOUCHER-1")


def _case(svc):
    return svc.freight_create_case("运费对账", "C1", START, END)["id"]


def _approve(svc, case_id, kind, fields, amount_units=None):
    draft = svc.freight_prepare_mapping(case_id, kind, list(fields), fields=fields,
                                       amount_units=amount_units)
    svc.admin_confirm(draft["confirmation_id"])
    return draft


def _write_mapped_csv(tmp_path, name, fields, values):
    return write_csv(tmp_path / f"{name}.csv", list(fields),
                     [dict(zip(fields, row, strict=True)) for row in values])


def _run(svc, case_id):
    job_id = svc.freight_start_run(case_id)["job_id"]
    for _ in range(300):
        job = svc.freight_get_job(job_id)
        if job["status"] in ("SUCCEEDED", "PARTIAL", "FAILED"):
            assert job["status"] in ("SUCCEEDED", "PARTIAL"), job
            return job
        time.sleep(0.01)
    pytest.fail("reconciliation did not finish")


@pytest.mark.parametrize(("receipt_currency", "receipt_basis", "issue", "expected"), [
    ("人民币", "含税", None, 101),
    ("USD", "含税", "BASIS_MISMATCH", None),
    ("人民币", "未税", "BASIS_MISMATCH", None),
])
def test_mapped_sources_keep_original_cells_and_drive_weight_and_receipt_calculations(
        svc, tmp_path, receipt_currency, receipt_basis, issue, expected):
    case_id = _case(svc)
    bill = Workbook()
    bill.active.title = "说明"
    bill.active.append(["仅供核对"])
    bill.active.append(["请查看账单"])
    detail = bill.create_sheet("九月明细")
    detail.append(["九月对账"])
    detail.append(list(BILL_FIELDS))
    detail.append(list(BILL_VALUES))
    path = tmp_path / "九月账单.xlsx"
    bill.save(path)
    bill.close()

    _approve(svc, case_id, "bill", BILL_FIELDS, {"amount_minor": "yuan"})
    with pytest.raises(InvalidInput, match="different header|mapping not confirmed"):
        svc.freight_register_asset(case_id, str(path), "bill", header_row=2)
    asset = svc.freight_register_asset(case_id, str(path), "bill", sheet_name="九月明细",
                                       header_row=2, declared_total_minor=201)
    assert asset["parsed_total_minor"] == 201
    assert asset["detail_rows"] == 1
    assert asset["selected_sheets"] == ["九月明细"]
    assert asset["import_configuration"]["amount_units"] == {"amount_minor": "yuan"}
    original = svc.db.conn.execute(
        "SELECT sheet, sheet_index, row_number, payload, normalized_payload FROM source_rows"
        " WHERE asset_id=?", (asset["asset_id"],)).fetchone()
    assert (original["sheet"], original["sheet_index"], original["row_number"]) == ("九月明细", 2, 3)
    assert json.loads(original["payload"])["结算金额"] == "2.01"
    assert json.loads(original["normalized_payload"])["amount_minor"] == 201

    trip_fields = {"运单号": "trip_id", "承运商": "carrier_id", "路线": "route_id",
                   "车型": "vehicle_class", "运输段": "service_leg_id", "发车时间": "departed_at",
                   "执行状态": "execution_status", "实载重量": "weight", "重量单位": "weight_unit"}
    _approve(svc, case_id, "trips", trip_fields)
    trips = _write_mapped_csv(tmp_path, "运单", trip_fields,
                             [("T1", "C1", "R1", "V", "LEG", START, "已执行", "1250", "公斤")])
    svc.freight_register_asset(case_id, trips, "trips")

    rate_fields = {"规则号": "rule_id", "版本": "version", "承运商": "carrier_id",
                   "路线": "route_id", "车型": "vehicle_class", "费用类型": "charge_code",
                   "币种": "currency", "税口径": "amount_basis", "起效时间": "effective_from",
                   "截止时间": "effective_to", "计价方式": "formula", "单价": "rate_minor",
                   "上限": "cap_minor"}
    _approve(svc, case_id, "rates", rate_fields, {"rate_minor": "yuan", "cap_minor": "minor"})
    rates = _write_mapped_csv(tmp_path, "费率", rate_fields, [
        ("R-TOLL", "1", "C1", "R1", "V", "过路费", "人民币", "含税",
         START, END, "凭票实报", "0.25", "101"),
    ])
    svc.freight_register_asset(case_id, rates, "rates")
    svc.admin_confirm(svc.freight_prepare_rate_rules(case_id)["confirmation_id"])
    assert tuple(svc.db.conn.execute("SELECT rate_minor, cap_minor FROM rate_rules").fetchone()) == (25, 101)

    receipt_fields = {"票号": "receipt_id", "运单号": "trip_id", "事件号": "occurrence_id",
                      "票面金额": "amount_minor", "币种": "currency", "税口径": "amount_basis",
                      "核验状态": "verified_status"}
    _approve(svc, case_id, "receipts", receipt_fields, {"amount_minor": "yuan"})
    receipts = _write_mapped_csv(tmp_path, "票据", receipt_fields,
                                [("RECEIPT", "T1", "EV", "1.05", receipt_currency,
                                  receipt_basis, "已核验")])
    svc.freight_register_asset(case_id, receipts, "receipts")
    job = _run(svc, case_id)
    run_id = job["result"]["run_id"]
    result = svc.db.conn.execute("SELECT * FROM results WHERE run_id=?", (run_id,)).fetchone()
    assert result["expected_minor"] == expected
    if issue:
        assert issue in json.loads(result["issues"])
        assert result["evidence_status"] == "CONFLICT"
    evidence = svc.freight_get_evidence(run_id, result["group_id"])
    line = evidence["bill_lines"][0]
    assert line["weight_check"] == "MATCH"
    assert line["evidence_ref"] == "VOUCHER-1"
    assert line["locator"]["columns"]["amount_minor"] == "结算金额"
    assert line["locator"]["column_indexes"]["amount_minor"] == 7
    assert location_text(line["locator"], carrier_view=True).endswith("#S2!R3")
    assert evidence["rules"][0]["locator"]["columns"]["cap_minor"] == "上限"

    source_ids = json.loads(svc.db.conn.execute(
        "SELECT source_ids FROM runs WHERE run_id=?", (run_id,)).fetchone()[0])
    source_rows = RunSourceRows(svc.db.conn, case_id, source_ids)
    receipt = source_rows.receipts[("T1", "EV")][0]
    assert receipt["amount_minor"] == 105
    assert receipt["locator"]["columns"]["amount_minor"] == "票面金额"
    assert location_text(receipt["locator"], carrier_view=True) in json.loads(result["source_refs"])

    draft = svc.freight_prepare_export(case_id, run_id, "INTERNAL_REVIEW",
                                       projection="INTERNAL_FULL", mode="DRAFT")
    output = svc.admin_confirm(draft["confirmation_id"])
    workbook = load_workbook(svc.files.resolve(output["artifacts"][0]["path"]), read_only=True)
    try:
        ledger = iter(workbook["逐行台账"].values)
        row = dict(zip(next(ledger), next(ledger)))
        assert row["amount_minor"] == 201
        assert "九月明细]!R3" in row["账单定位"]
        assert row["重量核验"] == "MATCH"
    finally:
        workbook.close()


def test_amount_units_are_confirmed_and_retries_keep_their_frozen_configuration(svc, tmp_path):
    case_id = _case(svc)
    header = list(BILL_FIELDS)
    path = _write_mapped_csv(tmp_path, "运费", BILL_FIELDS, [(*BILL_VALUES[:6], "2", *BILL_VALUES[7:])])
    pending = svc.freight_prepare_mapping(case_id, "bill", header, fields=BILL_FIELDS)
    assert pending["missing_amount_units"] == ["amount_minor"]
    with pytest.raises(InvalidInput, match="unit"):
        svc.admin_confirm(pending["confirmation_id"])
    with pytest.raises(InvalidInput, match="mapping not confirmed"):
        svc.freight_register_asset(case_id, path, "bill")

    yuan = _approve(svc, case_id, "bill", BILL_FIELDS, {"amount_minor": "yuan"})
    old = svc.freight_register_asset(case_id, path, "bill", idempotency_key="legacy-request")
    minor = _approve(svc, case_id, "bill", BILL_FIELDS, {"amount_minor": "minor"})
    assert minor["structure_digest"] == yuan["structure_digest"]
    assert minor["configuration_digest"] != yuan["configuration_digest"]
    assert minor["confirmation_id"] != yuan["confirmation_id"]
    assert old["parsed_total_minor"] == 200
    retry = svc.freight_register_asset(case_id, path, "bill", idempotency_key="legacy-request")
    assert retry["reimported"] and retry["asset_id"] == old["asset_id"]
    assert retry["import_configuration"]["amount_units"] == {"amount_minor": "yuan"}
    with pytest.raises(IdempotencyConflict, match="different mapping or amount unit"):
        svc.freight_register_asset(case_id, path, "bill")
    with pytest.raises(InvalidInput, match="conflicts"):
        svc.freight_register_asset(case_id, path, "bill", amount_unit="yuan")
    new_values = ("B2", *BILL_VALUES[1:6], "2", *BILL_VALUES[7:])
    new_path = _write_mapped_csv(tmp_path, "运费增补", BILL_FIELDS, [new_values])
    assert svc.freight_register_asset(case_id, new_path, "bill")["parsed_total_minor"] == 2


def test_standard_amount_header_accepts_yuan_only_when_confirmed(svc, tmp_path):
    case_id = _case(svc)
    header = HEADERS["bill"]
    fields = {name: name for name in header}
    standard = _approve(svc, case_id, "bill", fields)
    defaults = {"carrier_id": "C1", "trip_ref": "T1", "service_leg_id": "LEG",
                "charge_code": "BASE", "occurrence_id": "BASE", "currency": "CNY",
                "amount_basis": "GROSS"}
    original_path = write_csv(tmp_path / "原分模板.csv", header, [
        {**defaults, "line_id": "B1", "amount_minor": "12"},
    ])
    original = svc.freight_register_asset(case_id, original_path, "bill", idempotency_key="minor")
    assert original["parsed_total_minor"] == 12
    assert standard["amount_units"] == {"amount_minor": "minor"}

    yuan = svc.freight_prepare_mapping(case_id, "bill", header, amount_units={"amount_minor": "yuan"})
    assert yuan["configuration_digest"] != standard["configuration_digest"]
    new_path = write_csv(tmp_path / "元口径模板.csv", header, [
        {**defaults, "line_id": "B2", "amount_minor": "12.50"},
        {**defaults, "line_id": "B3", "amount_minor": "12"},
    ])
    with pytest.raises(InvalidInput, match="conflicts"):
        svc.freight_register_asset(case_id, new_path, "bill", amount_unit="yuan")
    svc.admin_confirm(yuan["confirmation_id"])
    with pytest.raises(InvalidInput, match="conflicts"):
        svc.freight_register_asset(case_id, new_path, "bill", amount_unit="minor")
    new = svc.freight_register_asset(case_id, new_path, "bill")
    assert new["parsed_total_minor"] == 2450 and new["amount_complete"]
    assert [tuple(row) for row in svc.db.conn.execute(
        "SELECT line_id, amount_minor FROM bill_lines ORDER BY line_id")] == [
            ("B1", 12), ("B2", 1250), ("B3", 1200),
        ]
    assert svc.freight_register_asset(case_id, original_path, "bill", idempotency_key="minor") == {
        **original, "reimported": True,
    }
    with pytest.raises(IdempotencyConflict, match="different mapping or amount unit"):
        svc.freight_register_asset(case_id, original_path, "bill")


def test_disjoint_worksheets_use_same_original_file_and_overlaps_are_rejected(svc, tmp_path):
    case_id = _case(svc)
    _approve(svc, case_id, "bill", BILL_FIELDS, {"amount_minor": "yuan"})
    book = Workbook()
    approved = book.active
    approved.title = "标准明细"
    approved.append(list(BILL_FIELDS))
    approved.append(list(BILL_VALUES))
    unapproved = book.create_sheet("另一承运商的模板")
    unapproved.append(list(reversed(BILL_FIELDS)))
    unapproved.append(list(reversed(("B2", *BILL_VALUES[1:]))))
    path = tmp_path / "多工作表.xlsx"
    book.save(path)
    book.close()

    with pytest.raises(InvalidInput, match="different header"):
        svc.freight_register_asset(case_id, str(path), "bill")
    assert svc.db.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0
    first = svc.freight_register_asset(case_id, str(path), "bill", sheet_name=approved.title,
                                       idempotency_key="first-sheet")
    assert first["detail_rows"] == 1
    with pytest.raises(IdempotencyConflict, match="worksheets overlap"):
        svc.freight_register_asset(case_id, str(path), "bill")

    _approve(svc, case_id, "bill", dict(reversed(list(BILL_FIELDS.items()))), {"amount_minor": "yuan"})
    with pytest.raises(IdempotencyConflict, match="different source or selection"):
        svc.freight_register_asset(case_id, str(path), "bill", sheet_name=unapproved.title,
                                   idempotency_key="first-sheet")
    second = svc.freight_register_asset(case_id, str(path), "bill", sheet_name=unapproved.title)
    assert first["sha256"] == second["sha256"] and first["file_path"] == second["file_path"]
    assert first["asset_id"] != second["asset_id"]
    assert second["parsed_total_minor"] == 201
    assert second["import_configuration"]["sheets"] == [{"sheet": unapproved.title, "sheet_index": 2}]
    retry = svc.freight_register_asset(case_id, str(path), "bill", sheet_name=approved.title,
                                       idempotency_key="first-sheet")
    assert retry["asset_id"] == first["asset_id"] and retry["reimported"]
    with pytest.raises(IdempotencyConflict, match="worksheets overlap"):
        svc.freight_register_asset(case_id, str(path), "bill")
    assert [tuple(row) for row in svc.db.conn.execute(
        "SELECT sheet_index, row_number FROM source_rows ORDER BY id")] == [(1, 2), (2, 2)]


def test_import_tracking_is_committed_once_with_the_new_ledger(svc, tmp_path):
    case_id = _case(svc)
    _approve(svc, case_id, "bill", BILL_FIELDS, {"amount_minor": "yuan"})
    path = _write_mapped_csv(tmp_path, "跟踪运费", BILL_FIELDS, [BILL_VALUES])
    picked = []
    imported = []

    def track(asset_id, *, conn):
        count = conn.execute("SELECT COUNT(*) FROM bill_lines WHERE asset_id=?", (asset_id,)).fetchone()[0]
        assert count == 1 and conn.in_transaction
        imported.append(asset_id)
        if len(imported) == 1:
            raise RuntimeError("tracking failed")

    def register():
        return svc.ingest.register_asset(svc.workspace_id, case_id, "bill", path, svc.actor_id,
                                         idempotency_key="tracked-import", on_selected=picked.append,
                                         on_imported=track)

    with pytest.raises(RuntimeError, match="tracking failed"):
        register()
    assert svc.db.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0
    registered = register()
    assert register()["asset_id"] == registered["asset_id"]
    assert len(imported) == 2 and imported[-1] == registered["asset_id"]
    assert picked == [registered["sha256"]] * 3


def test_explicit_row_units_cannot_override_the_confirmed_column_unit(svc, tmp_path):
    case_id = _case(svc)
    fields = {**BILL_FIELDS, "金额单位": "amount_unit"}
    _approve(svc, case_id, "bill", fields, {"amount_minor": "yuan"})
    path = _write_mapped_csv(tmp_path, "不同单位", fields, [
        (*BILL_VALUES, "元"), ("B2", *BILL_VALUES[1:], "分"), ("B3", *BILL_VALUES[1:], "未知"),
    ])
    asset = svc.freight_register_asset(case_id, path, "bill")
    assert asset["parsed_total_minor"] == 201 and asset["detail_rows"] == 1
    assert asset["parse_error_rows"] == 2 and not asset["amount_complete"]
    assert all("金额单位" in error["error"] for error in asset["parse_errors"])


@pytest.mark.parametrize(("header", "fields", "units", "message"), [
    (["金额", "金额"], {"金额": "amount_minor"}, None, "duplicate source columns"),
    (["金额", "总额"], {"金额": "amount_minor", "总额": "amount_minor"}, None, "multiple source columns"),
    (["amount_minor", "费用"], {"amount_minor": "line_id"}, None, "cannot map"),
    (["金额"], {"金额": "amount_minor"}, {"amount_minor": "unknown"}, "invalid amount unit"),
])
def test_ambiguous_or_contradictory_mapping_is_rejected(svc, header, fields, units, message):
    with pytest.raises(InvalidInput, match=message):
        svc.freight_prepare_mapping(_case(svc), "bill", header, fields=fields, amount_units=units)


@pytest.mark.parametrize(("field", "value", "error"), [
    ("结算金额", "1.001", "decimal string"),
    ("结算金额", "1,000.00", "decimal string"),
    ("费用类型", "", "charge_code"),
    ("币种", "", "currency"),
    ("税口径", "", "amount_basis"),
])
def test_invalid_mapped_data_keeps_raw_row_and_is_incomplete(svc, tmp_path, field, value, error):
    case_id = _case(svc)
    _approve(svc, case_id, "bill", BILL_FIELDS, {"amount_minor": "yuan"})
    row = {**dict(zip(BILL_FIELDS, BILL_VALUES, strict=True)), field: value}
    path = write_csv(tmp_path / "错误明细.csv", list(BILL_FIELDS), [row])
    out = svc.freight_register_asset(case_id, path, "bill")
    assert not out["amount_complete"]
    assert out["detail_rows"] == 0
    assert out["parse_error_rows"] == 1
    assert error in out["parse_errors"][0]["error"]
    assert svc.db.conn.execute("SELECT COUNT(*) FROM bill_lines").fetchone()[0] == 0
    assert json.loads(svc.db.conn.execute("SELECT payload FROM source_rows").fetchone()[0])[field] == value


def test_old_database_columns_are_added_without_rewriting_a_frozen_run(golden_case, tmp_path):
    svc, case_id, run_id = (golden_case[key] for key in ("svc", "case_id", "run_id"))
    assert svc.admin_confirm_freeze(case_id, run_id)["frozen"]
    before = svc.freight_get_summary(run_id)
    group = svc.db.conn.execute(
        "SELECT group_id FROM charge_groups WHERE run_id=? AND trip_id='T001'", (run_id,)).fetchone()[0]
    svc.close()
    path = Path(svc.root) / "freight.db"
    with sqlite3.connect(path) as connection:
        for table, columns in {
                "cases": ["organization_ref"],
                "assets": ["import_configuration"],
                "source_rows": ["sheet_index", "normalized_payload", "original_cells"],
                "mapping_versions": ["header", "amount_units", "configuration_digest"],
                "evidence_links": ["source_ref"],
        }.items():
            for column in columns:
                connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        declaration = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='assets' AND type='table'").fetchone()[0]
        connection.execute("ALTER TABLE assets RENAME TO assets_without_legacy_constraint")
        connection.execute(declaration.rsplit(")", 1)[0] + ", UNIQUE (case_id, kind, sha256))")
        connection.execute("INSERT INTO assets SELECT * FROM assets_without_legacy_constraint")
        connection.execute("DROP TABLE assets_without_legacy_constraint")
        connection.execute("CREATE INDEX idx_asset_name_example ON assets(original_name)")
    migrated = ReconciliationService(svc.root, svc.workspace_id, svc.actor_id)
    try:
        assert migrated.freight_get_summary(run_id) == before
        indices = {row["name"]: row["origin"] for row in migrated.db.conn.execute("PRAGMA index_list(assets)")}
        assert {"idx_assets_case", "idx_assets_source", "idx_asset_name_example"} <= indices.keys()
        assert "u" not in indices.values()
        evidence = migrated.freight_get_evidence(run_id, group)
        assert evidence["bill_lines"][0]["locator"]["file"] == "bill.csv"
        assert evidence["rules"][0]["locator"]["file"] == "rates.csv"
        assert migrated.mappings.get_confirmed(case_id, "bill")["amount_units"] == {"amount_minor": "minor"}
        bill_rows = [{"line_id": "NEW-LINE", "carrier_id": "C-DEMO", "service_leg_id": "LEG-1",
                      "trip_ref": "T001", "charge_code": "BASE", "occurrence_id": "BASE",
                      "amount_minor": "503", "currency": "CNY", "amount_basis": "GROSS"}]
        bill_path = write_csv(tmp_path / "new-bill.csv", HEADERS["bill"], bill_rows)
        assert migrated.freight_register_asset(case_id, bill_path, "bill")["parsed_total_minor"] == 503
        assert migrated.freight_get_summary(run_id) == before
    finally:
        migrated.close()
