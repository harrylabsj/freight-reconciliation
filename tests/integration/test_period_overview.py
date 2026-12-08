from io import BytesIO
from types import SimpleNamespace

from openpyxl import load_workbook

from adapters import admin_server


def test_overview_counts_each_evidence_group_once_and_pages_by_priority(golden_case):
    svc, run_id = (golden_case[k] for k in ("svc", "run_id"))
    view = svc.freight_get_overview(run_id)
    evidence = svc.freight_get_overview(run_id, priority="evidence")
    second_page = svc.freight_get_overview(run_id, offset=view["next_offset"], limit=20)
    assert (view["comparable_line_count"], view["bill_line_count"]) == (9, 12)
    assert view["comparable_billed_minor"] == 885000
    assert view["noncomparable_billed_minor"] == 177000
    assert view["positive_difference_minor"] == 165000
    assert view["negative_difference_minor"] == -5000
    assert view["pending_evidence_group_count"] == 2
    assert view["pending_evidence_comparable_billed_minor"] == 125000
    matching = svc.db.conn.execute(
        "SELECT SUM(billed_minor) FROM results WHERE run_id=? AND evidence_status='MISSING'",
        (run_id,),
    ).fetchone()[0]
    assert view["pending_evidence_billed_minor"] == matching
    assert view["priority_group_count"] == second_page["priority_group_count"] == 8
    assert [item["trip_id"] for item in view["priorities"]] == ["T004", "T002", "T006"]
    assert view["priorities"][2]["delta_yuan"] == "-50.00"
    first = view["priorities"][0]
    assert len(first["bill_locations"]) == 2
    assert "bill.csv" in first["bill_locations"][0]["locator"]
    assert first["bill_locations"][0]["row_number"] >= 2
    assert first["bill_locations"][0]["original_columns"]["amount_minor"] == "amount_minor"
    assert "疑似重复" in first["reason"] and "逐条核对" in first["next_step"]
    assert evidence["priorities"][0]["issue_codes"] == ["MISSING_RECEIPT"]
    assert evidence["priorities"][0]["delta_yuan"] == "未知"
    assert evidence["priorities"][1]["issue_codes"] == ["MISSING_POD"]
    assert not ({item["group_id"] for item in view["priorities"]} &
                {item["group_id"] for item in second_page["priorities"]})


def test_unreadable_or_uncalculated_amounts_are_explicitly_unknown():
    from freight_core.overview import build_overview

    summary = {"bill_line_count": 1, "comparable_line_count": 0, "group_count": 1,
               "comparable_group_count": 0, "source_signed_total_minor": 90,
               "positive_difference_minor": 0, "negative_difference_minor": 0}
    view = build_overview(summary, [], amount_complete=False)
    assert view["bill_total_yuan"] == "未知"
    assert view["parsed_bill_total_yuan"] == "0.90"
    assert view["positive_difference_yuan"] == view["negative_difference_yuan"] == "未知"


def _release(svc, case_id, run_id, projection, mode):
    prepared = svc.freight_prepare_export(case_id, run_id, "test", projection=projection, mode=mode)
    result = svc.admin_confirm(prepared["confirmation_id"])
    artifact = next(a for a in result["artifacts"] if a["kind"] == "xlsx")
    content = svc.exports.read_artifact(svc.workspace_id, result["export_id"], artifact["name"])
    return prepared, result, load_workbook(BytesIO(content))


def _overview_cells(workbook):
    cells = {}
    for row in workbook["总览"].values:
        cells.update({row[i]: row[i + 1] for i in (0, 2) if row[i]})
    return cells


def _render_page(monkeypatch, svc, path):
    monkeypatch.setattr(admin_server, "STATE", SimpleNamespace(service=svc, sessions={"test": "csrf"}))
    handler = object.__new__(admin_server.Handler)
    handler.headers = {"Cookie": "fsession=test"}
    handler._lang = lambda: "zh"
    handler.path = path
    responses = []
    handler._html = lambda body, status=200: responses.append((status, body))
    handler.do_GET()
    [(status, body)] = responses
    assert status == 200
    return body


def test_handoff_only_for_frozen_internal_xlsx_and_admin_can_open_it(golden_case, monkeypatch):
    svc, case_id, run_id = (golden_case[k] for k in ("svc", "case_id", "run_id"))
    _, draft, draft_book = _release(svc, case_id, run_id, "INTERNAL_FULL", "DRAFT")
    assert "handoff" not in draft
    assert "冻结" in draft["draft_next_step"]
    assert "月结交接" not in _overview_cells(draft_book)
    assert "草稿下一步" in _overview_cells(draft_book)
    draft_book.close()

    assert svc.admin_confirm_freeze(case_id, run_id)["frozen"]
    prepared, result, internal = _release(svc, case_id, run_id, "INTERNAL_FULL", "REQUEST_FREEZE")
    _, carrier, carrier_book = _release(svc, case_id, run_id, "CARRIER_REDACTED", "REQUEST_FREEZE")
    assert "handoff" not in carrier
    handoff = result["handoff"]
    assert handoff["expert_name"] == "物流月结差异追踪"
    assert handoff["period"] == "2026-09"
    assert handoff["workbook_name"] in handoff["prompt"]
    assert svc.admin_confirm(prepared["confirmation_id"])["handoff"] == handoff

    cells = _overview_cells(internal)
    assert cells["导出用途"] == "已冻结核对材料"
    assert cells["账期"].endswith("2026-10-01T00:00:00+08:00")
    assert cells["待补证账单(元)"] > cells["其中已可比(元)"] == 1250
    assert cells["原始正向差额(元)"] == 1650
    assert cells["原始反向差额(元)"] == -50
    assert "月结交接" in cells
    assert "月结交接" not in _overview_cells(carrier_book)
    legacy = ("group_id", "账单净额(分)", "应计(分)", "差额(分)", "异常", "规则", "result_digest")
    for book in (internal, carrier_book):
        diff = iter(book["待核差异"].values)
        header = next(diff)
        assert header[:len(legacy)] == legacy
        assert any(row[3] == -5000 and row[header.index("差额(元)")] == -50 for row in diff)
        book.close()

    body = _render_page(monkeypatch, svc, f"/cases/{case_id}")
    assert "本账期核对摘要" in body
    assert "待补证账单" in body and "其中已可比 1,250.00 元" in body
    assert "bill.csv" in body and "原金额列 amount_minor" in body
    body = _render_page(monkeypatch, svc, f"/cases/{case_id}/issues?priority=evidence")
    assert "凭证冲突优先" in body and "全部待核组（8）" in body
    body = _render_page(monkeypatch, svc, f"/cases/{case_id}/versions")
    assert body.count("发送下面这段话") == 1
    assert f'/download/{result["export_id"]}/{handoff["workbook_name"]}' in body
    assert "下载完整 XLSX" in body and "草稿下一步" in body


def test_mapping_confirmation_displays_original_column_and_unit(svc, monkeypatch):
    case = svc.freight_create_case("11月对账", "C-DEMO", "2026-11-01T00:00:00+08:00",
                                   "2026-12-01T00:00:00+08:00")
    from conftest import HEADERS

    header = ["应付运费" if column == "amount_minor" else column for column in HEADERS["bill"]]
    svc.freight_prepare_mapping(case["id"], "bill", header,
                                fields={"应付运费": "amount_minor"},
                                amount_units={"amount_minor": "yuan"})
    body = _render_page(monkeypatch, svc, "/admin/confirmations")
    assert "源金额单位" in body and "<td>应付运费</td><td>amount_minor</td><td>元</td>" in body
