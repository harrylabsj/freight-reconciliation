"""Regression tests for amount integrity, approval scope, exports and active runs."""
import time
from pathlib import Path
from threading import Event, current_thread

import pytest
from openpyxl import load_workbook

from conftest import HEADERS, write_csv
from freight_core.errors import VersionConflict
from freight_core.service import ReconciliationService

START = "2026-09-01T00:00:00+08:00"
END = "2026-10-01T00:00:00+08:00"
EXAMPLES = Path(__file__).resolve().parents[2] / "03_examples"


def _case_with_mapping(svc, kind):
    cid = svc.freight_create_case("P0 regression", "C-DEMO", START, END)["id"]
    svc.admin_confirm(svc.freight_prepare_mapping(cid, kind, HEADERS[kind])["confirmation_id"])
    return cid


def _bill(amount, line_id="P0-BILL"):
    return {"line_id": line_id, "carrier_id": "C-DEMO", "trip_ref": "T001",
            "service_leg_id": "LEG-1", "charge_code": "BASE", "occurrence_id": "BASE",
            "amount_minor": amount, "currency": "CNY", "amount_basis": "GROSS"}


def _rate(tmp_path, rule_id, route, rate=100000):
    row = {"rule_id": rule_id, "version": 1, "carrier_id": "C-DEMO", "route_id": route,
           "vehicle_class": "CLASS-DEMO", "charge_code": "BASE", "currency": "CNY",
           "amount_basis": "GROSS", "effective_from": START, "effective_to": END,
           "formula": "PER_TRIP", "rate_minor": rate, "source_refs": f"test:{rule_id}"}
    return write_csv(tmp_path / f"{rule_id}-{rate}.csv", HEADERS["rates"], [row])


def _wait(svc, job_id):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        job = svc.freight_get_job(job_id)
        if job["status"] in {"SUCCEEDED", "PARTIAL", "FAILED"}:
            return job
        time.sleep(0.01)
    pytest.fail("job did not reach a terminal state")


def _run(svc, case_id):
    return _wait(svc, svc.freight_start_run(case_id)["job_id"])


@pytest.mark.parametrize("split_files", [False, True])
def test_duplicate_bill_preserves_source_and_prevents_freeze(svc, tmp_path, split_files):
    cid = _case_with_mapping(svc, "bill")
    first, duplicate = _bill(100000), _bill(120000)
    if split_files:
        svc.freight_register_asset(cid, write_csv(tmp_path / "original.csv", HEADERS["bill"],
                                                   [first]), "bill")
    asset = svc.freight_register_asset(
        cid, write_csv(tmp_path / "new.csv", HEADERS["bill"],
                       [duplicate] if split_files else [first, duplicate]), "bill")

    job = _run(svc, cid)
    assert job["status"] == "PARTIAL"
    assert asset["parse_error_rows"] == 1
    assert "duplicate bill line" in asset["parse_errors"][0]["error"]
    rows = svc.db.conn.execute("SELECT payload FROM source_rows WHERE case_id=?", (cid,)).fetchall()
    assert len(rows) == 2
    assert svc.db.conn.execute("SELECT amount_minor FROM bill_lines WHERE case_id=?", (cid,)
                               ).fetchone()[0] == 100000
    assert svc.admin_confirm_freeze(cid, job["result"]["run_id"])["frozen"] is False


def test_empty_bill_cannot_freeze(svc, tmp_path):
    cid = _case_with_mapping(svc, "bill")
    svc.freight_register_asset(cid, write_csv(tmp_path / "empty.csv", HEADERS["bill"], []), "bill")
    job = _run(svc, cid)
    assert job["status"] == "PARTIAL"
    assert svc.admin_confirm_freeze(cid, job["result"]["run_id"])["frozen"] is False


def test_legacy_run_with_missing_bill_line_cannot_freeze(golden_case):
    svc, cid, rid = (golden_case[k] for k in ("svc", "case_id", "run_id"))
    # Reproduce the pre-patch shape: a run approved by the old integrity flag,
    # but its source asset claims more rows than the normalized ledger contains.
    with svc.db.conn:
        svc.db.conn.execute("UPDATE assets SET detail_rows=detail_rows+1 WHERE case_id=? AND kind='bill'",
                            (cid,))
    assert svc.freight_get_summary(rid)["amount_complete"] is True
    assert svc.admin_confirm_freeze(cid, rid)["frozen"] is False
    assert svc.get_case(cid)["frozen_run_id"] is None


def test_rule_approval_rejects_added_or_replaced_drafts(svc, tmp_path):
    cid = _case_with_mapping(svc, "rates")
    svc.freight_register_asset(cid, _rate(tmp_path, "P0-A", "ROUTE-A"), "rates")
    old = svc.freight_prepare_rate_rules(cid)["confirmation_id"]
    svc.freight_register_asset(cid, _rate(tmp_path, "P0-B", "ROUTE-B"), "rates")
    with pytest.raises(VersionConflict):
        svc.admin_confirm(old)
    assert svc.rules.load_confirmed(cid) == []

    replaced = svc.freight_prepare_rate_rules(cid)["confirmation_id"]
    svc.freight_register_asset(cid, _rate(tmp_path, "P0-A", "ROUTE-A", 90000), "rates")
    with pytest.raises(VersionConflict):
        svc.admin_confirm(replaced)
    current = svc.freight_prepare_rate_rules(cid)["confirmation_id"]
    assert svc.admin_confirm(current)["rule_count"] == 2
    confirmed = {r["rule_id"]: r["rate_minor"] for r in svc.rules.load_confirmed(cid)}
    assert confirmed == {"P0-A": 90000, "P0-B": 100000}


def test_old_run_export_uses_its_sources_rules_and_reviews(golden_case, tmp_path):
    svc, cid, rid = (golden_case[k] for k in ("svc", "case_id", "run_id"))
    first_group = svc.freight_list_issues(rid)["items"][0]["group_id"]
    old_review = svc.freight_prepare_review(cid, rid, first_group, "CONFIRMED_DIFFERENCE", "old review")
    svc.admin_confirm(old_review["confirmation_id"])

    svc.freight_register_asset(
        cid, write_csv(tmp_path / "later-input.csv", HEADERS["bill"], [_bill(120000)]), "bill")
    svc.freight_register_asset(cid, _rate(tmp_path, "P0-LATER", "ROUTE-LATER"), "rates")
    svc.admin_confirm(svc.freight_prepare_rate_rules(cid)["confirmation_id"])
    newer = _run(svc, cid)["result"]["run_id"]
    new_review = svc.freight_prepare_review(cid, newer, first_group, "CONFIRMED_DIFFERENCE", "later review")
    svc.admin_confirm(new_review["confirmation_id"])

    prep = svc.freight_prepare_export(cid, rid, "INTERNAL_REVIEW", projection="INTERNAL_FULL",
                                      mode="DRAFT")
    exported = svc.admin_confirm(prep["confirmation_id"])
    path = svc.files.resolve(exported["artifacts"][0]["path"])
    with path.open("rb") as f:
        workbook = load_workbook(f, read_only=True)
        try:
            dump = {sheet: list(workbook[sheet].values) for sheet in workbook.sheetnames}
        finally:
            workbook.close()
    assert any("bill.csv" in row for row in dump["来源清单"])
    assert all("later-input.csv" not in row for row in dump["来源清单"])
    assert all("P0-LATER" not in row for row in dump["规则引用"])
    assert any("old review" in row for row in dump["复核记录"])
    assert all("later review" not in row for row in dump["复核记录"])
    assert all(newer not in row for row in dump["版本变化"])


def test_second_service_keeps_active_job_and_prevents_second_run(golden_case, monkeypatch):
    svc, cid = (golden_case[k] for k in ("svc", "case_id"))
    entered, release = Event(), Event()
    do_run = svc._do_run
    workers = []

    def pause_run(*args):
        workers.append(current_thread())
        entered.set()
        assert release.wait(10)
        return do_run(*args)

    monkeypatch.setattr(svc, "_do_run", pause_run)
    job_id = svc.freight_start_run(cid)["job_id"]
    try:
        assert entered.wait(5)
        other = ReconciliationService(svc.root, workspace_id=svc.workspace_id)
        try:
            job = other.freight_get_job(job_id)
            assert job["status"] == "RUNNING"
            assert job["error"] is None
            with pytest.raises(VersionConflict):
                other.freight_start_run(cid)
        finally:
            other.close()
    finally:
        release.set()
        if workers:
            workers[0].join(12)
            assert not workers[0].is_alive()
    job = _wait(svc, job_id)
    assert job["status"] == "SUCCEEDED"
    assert job["error"] is None


def test_due_to_duplicate_across_sheets_both_source_locations_remain(svc, tmp_path):
    from openpyxl import Workbook

    cid = _case_with_mapping(svc, "bill")
    book = Workbook()
    first = book.active
    first.title = "第一张"
    second = book.create_sheet("第二张")
    for sheet, amount in [(first, 100000), (second, 120000)]:
        sheet.append(HEADERS["bill"])
        row = _bill(amount)
        sheet.append([row.get(header) for header in HEADERS["bill"]])
    path = tmp_path / "duplicate.xlsx"
    book.save(path)
    book.close()

    svc.freight_register_asset(cid, str(path), "bill")
    rows = [tuple(row) for row in svc.db.conn.execute(
        "SELECT sheet, row_number, parse_status FROM source_rows WHERE case_id=? ORDER BY id", (cid,),
    )]
    assert rows == [("第一张", 2, "OK"), ("第二张", 2, "FAILED")]
    assert _run(svc, cid)["status"] == "PARTIAL"


def test_rule_import_cannot_replace_confirmed_version(svc, tmp_path):
    from freight_core.errors import InvalidInput

    cid = _case_with_mapping(svc, "rates")
    svc.freight_register_asset(cid, _rate(tmp_path, "P0-A", "ROUTE-A"), "rates")
    approved = svc.freight_prepare_rate_rules(cid)["confirmation_id"]
    svc.admin_confirm(approved)
    with pytest.raises(InvalidInput, match="new version"):
        svc.freight_register_asset(cid, _rate(tmp_path, "P0-A", "ROUTE-A", 95000), "rates")
    assert svc.rules.load_confirmed(cid)[0]["rate_minor"] == 100000
    assert svc.admin_confirm(approved)["idempotent"] is True


def test_formal_export_rechecks_frozen_version_at_confirmation(golden_case, tmp_path):
    svc, cid, rid = (golden_case[k] for k in ("svc", "case_id", "run_id"))
    with pytest.raises(VersionConflict, match="frozen"):
        svc.freight_prepare_export(cid, rid, "CARRIER_CHECK", mode="REQUEST_FREEZE")
    assert svc.admin_confirm_freeze(cid, rid)["frozen"]
    prep = svc.freight_prepare_export(cid, rid, "CARRIER_CHECK", mode="REQUEST_FREEZE")
    svc.freight_register_asset(
        cid, write_csv(tmp_path / "supplement.csv", HEADERS["bill"], [_bill(120000)]), "bill")
    with pytest.raises(VersionConflict, match="changed"):
        svc.admin_confirm(prep["confirmation_id"])
    row = svc.db.conn.execute("SELECT status, artifacts FROM exports WHERE export_id=?",
                              (prep["export_id"],)).fetchone()
    assert tuple(row) == ("PREPARED", "[]")
    assert not (svc.files.files / "exports").exists()


def test_draft_export_via_mcp_stays_bound_to_prepared_review_and_marked(golden_case):
    import json

    from adapters.mcp_server import McpServer

    svc, cid, rid = (golden_case[k] for k in ("svc", "case_id", "run_id"))
    response = McpServer(service=svc).handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "freight_prepare_export",
                   "arguments": {"run_id": rid, "projection": "INTERNAL_FULL",
                                 "purpose": "INTERNAL_REVIEW", "mode": "DRAFT",
                                 "idempotency_key": "test-draft"}},
    })
    result = response["result"]
    assert not result["isError"], result
    prep = json.loads(result["content"][0]["text"])["data"]
    gid = svc.freight_list_issues(rid)["items"][0]["group_id"]
    later_review = svc.freight_prepare_review(cid, rid, gid, "CONFIRMED_DIFFERENCE",
                                             "after export preparation")
    svc.admin_confirm(later_review["confirmation_id"])

    released = svc.admin_confirm(prep["confirmation_id"])
    assert released["mode"] == "DRAFT"
    assert "草稿，仅供内部复核" in svc.files.resolve(released["artifacts"][1]["path"]).read_text()
    book = load_workbook(svc.files.resolve(released["artifacts"][0]["path"]), read_only=True)
    try:
        assert len(list(book["复核记录"].values)) == 1
        assert any("草稿，仅供内部复核" in row for row in book["总览"].values)
    finally:
        book.close()


def test_legacy_export_verifies_original_source_and_rule_digests(golden_case, tmp_path):
    svc, cid, rid = (golden_case[k] for k in ("svc", "case_id", "run_id"))
    with svc.db.conn:
        svc.db.conn.execute("DELETE FROM run_rule_snapshots WHERE run_id=?", (rid,))
    # The legacy run is still exportable while the runtime can prove its original rules.
    prep = svc.freight_prepare_export(cid, rid, "INTERNAL_REVIEW", mode="DRAFT")
    svc.freight_register_asset(cid, _rate(tmp_path, "P0-LEGACY-LATER", "ROUTE-LATER"), "rates")
    svc.admin_confirm(svc.freight_prepare_rate_rules(cid)["confirmation_id"])
    with pytest.raises(VersionConflict, match="cannot be verified"):
        svc.admin_confirm(prep["confirmation_id"])
    with pytest.raises(VersionConflict, match="cannot be verified"):
        svc.freight_prepare_export(cid, rid, "INTERNAL_REVIEW", mode="DRAFT")


def test_live_other_process_is_preserved_then_crash_is_recovered(golden_case, tmp_path):
    import subprocess
    import sys

    svc, cid = (golden_case[k] for k in ("svc", "case_id"))
    ready = tmp_path / "child-job"
    child_script = """
import sys
import time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from freight_core.service import ReconciliationService
svc = ReconciliationService(sys.argv[2], workspace_id=sys.argv[3])
original = svc._do_run
def stall(*args):
    original(*args)
    Path(sys.argv[5]).touch()
    time.sleep(60)
svc._do_run = stall
job = svc.freight_start_run(sys.argv[4])
Path(sys.argv[6]).write_text(job["job_id"])
time.sleep(60)
"""
    computed = tmp_path / "child-computed"
    before = svc.db.conn.execute("SELECT COUNT(*) FROM runs WHERE case_id=?", (cid,)).fetchone()[0]
    src = Path(__file__).resolve().parents[2] / "src"
    process = subprocess.Popen([sys.executable, "-c", child_script, str(src), svc.root,
                                svc.workspace_id, cid, str(computed), str(ready)])
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if computed.exists() and ready.exists() and ready.stat().st_size:
                break
            assert process.poll() is None, "child exited before its run was ready"
            time.sleep(0.02)
        assert computed.exists() and ready.exists()
        job_id = ready.read_text()
        other = ReconciliationService(svc.root, workspace_id=svc.workspace_id)
        try:
            assert other.freight_get_job(job_id)["status"] == "RUNNING"
            assert other.db.conn.execute(
                "SELECT COUNT(*) FROM runs WHERE case_id=?", (cid,),
            ).fetchone()[0] == before
        finally:
            other.close()
    finally:
        process.kill()
        process.wait(timeout=5)

    recovered = ReconciliationService(svc.root, workspace_id=svc.workspace_id)
    try:
        failed = recovered.freight_get_job(job_id)
        assert failed["status"] == "FAILED"
        assert failed["error"]["code"] == "RUN_INTERRUPTED"
        assert recovered.get_case(cid)["status"] == "READY"
        assert recovered.db.conn.execute(
            "SELECT COUNT(*) FROM runs WHERE case_id=?", (cid,),
        ).fetchone()[0] == before
        assert _run(recovered, cid)["status"] == "SUCCEEDED"
    finally:
        recovered.close()
