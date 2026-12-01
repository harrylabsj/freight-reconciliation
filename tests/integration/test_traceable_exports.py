import pytest
from openpyxl import load_workbook

from conftest import HEADERS, write_csv
from freight_core.errors import IdempotencyConflict
from freight_core.reconcile.sources import compare_weights, weight_reading


@pytest.mark.parametrize(("billed", "transport", "expected"), [
    (("1.25", "吨"), ("1250", "kg"), "MATCH"),
    (("250", "克"), ("0.25", "公斤"), "MATCH"),
    (("1", "t"), ("999.99", "千克"), "WEIGHT_CONFLICT"),
    (("1", "箱"), ("1000", "kg"), "WEIGHT_EVIDENCE_MISSING"),
    (("1e3", "g"), ("1", "kg"), "WEIGHT_EVIDENCE_MISSING"),
    (("1", "kg"), ("", ""), "WEIGHT_EVIDENCE_MISSING"),
    (("", ""), ("28", "kg"), None),
])
def test_optional_freight_weight(billed, transport, expected):
    def reading(x):
        return weight_reading({"weight": x[0], "weight_unit": x[1]})
    assert compare_weights(reading(billed), reading(transport)) == expected


def test_old_run_traces_original_trip_after_a_replacement(golden_case, tmp_path):
    svc, cid, rid = (golden_case[k] for k in ("svc", "case_id", "run_id"))
    group = svc.db.conn.execute(
        "SELECT group_id FROM charge_groups WHERE run_id=? AND trip_id='T001'", (rid,)
    ).fetchone()[0]
    before = svc.freight_get_evidence(rid, group)
    assert before["trip"]["locator"]["file"] == "trips.csv"
    assert before["rules"][0]["locator"]["file"] == "rates.csv"
    assert before["rules"][0]["pricing_unit"] == "分/车次"
    assert before["bill_lines"][0]["locator"]["file"] == "bill.csv"
    replacement = {"trip_id":"T001", "carrier_id":"C-DEMO", "route_id":"new-route",
                   "vehicle_class":"new-class", "service_leg_id":"LEG-1",
                   "departed_at":"2026-09-29T12:00:00+08:00", "execution_status":"EXECUTED"}
    new_file = write_csv(tmp_path/"new-trips.csv", HEADERS["trips"], [replacement])
    svc.freight_register_asset(cid, new_file, "trips")
    assert svc.freight_get_evidence(rid, group) == before
    exp = svc.freight_prepare_export(cid, rid, "INTERNAL_REVIEW", projection="INTERNAL_FULL",
                                     mode="DRAFT")
    released = svc.admin_confirm(exp["confirmation_id"])
    path = svc.files.resolve(released["artifacts"][0]["path"])
    wb = load_workbook(path, read_only=True)
    try:
        table = iter(wb["核算组"].values)
        header = next(table)
        row = next(r for v in table if (r := dict(zip(header, v)))["group_id"] == group)
        assert "trips.csv[" in row["运单定位"] and "new-trips.csv" not in row["运单定位"]
        assert row["delta_minor"] == before["result"]["delta_minor"]
        assert type(row["billed_minor"]) is int
    finally:
        wb.close()


def test_same_import_key_does_not_hide_a_different_bill(svc, tmp_path):
    cid = svc.freight_create_case("dedup", "C-DEMO", "2026-11-01T00:00:00Z",
                                  "2026-12-01T00:00:00Z")["id"]
    svc.admin_confirm(svc.freight_prepare_mapping(cid, "bill", HEADERS["bill"])["confirmation_id"])
    bill = {"line_id":"B1","carrier_id":"C-DEMO","trip_ref":"T1","charge_code":"BASE",
            "currency":"CNY","amount_basis":"GROSS","amount_minor":100}
    a = write_csv(tmp_path/"a.csv", HEADERS["bill"], [bill])
    b = write_csv(tmp_path/"b.csv", HEADERS["bill"], [{**bill,"line_id":"B2"}])
    first = svc.freight_register_asset(cid, a, "bill", idempotency_key="file")
    revision = svc.get_case(cid)["case_revision"]
    repeated = svc.freight_register_asset(cid, a, "bill", idempotency_key="file")
    assert repeated["reimported"] and repeated["asset_id"] == first["asset_id"]
    assert svc.get_case(cid)["case_revision"] == revision
    with pytest.raises(IdempotencyConflict):
        svc.freight_register_asset(cid, b, "bill", idempotency_key="file")
    second = svc.freight_register_asset(cid, b, "bill", idempotency_key="second")
    assert second["asset_id"] != first["asset_id"]
    assert svc.db.conn.execute("SELECT SUM(amount_minor) FROM bill_lines WHERE case_id=?",
                               (cid,)).fetchone()[0] == 200


def test_supplement_sheet_separates_evidence_and_price_status(golden_case):
    svc, cid, rid = (golden_case[k] for k in ("svc", "case_id", "run_id"))
    plan = svc.freight_prepare_export(cid, rid, "INTERNAL_REVIEW", projection="INTERNAL_FULL",
                                      mode="DRAFT")
    released = svc.admin_confirm(plan["confirmation_id"])
    wb = load_workbook(svc.files.resolve(released["artifacts"][0]["path"]))
    try:
        ws = wb["待补证"]
        rows = iter(ws.values)
        header = next(rows)
        assert header[:11] == ("group_id", "证据状态", "异常", "来源定位", "运单定位", "规则",
                               "费率行定位", "计价单位", "账单净额(分)", "应计(分)", "差额(分)")
        index = {r["异常"]: r for row in rows if (r := dict(zip(header, row)))["异常"]}
        wrong_basis = index["BASIS_MISMATCH"]
        assert wrong_basis["证据状态"] == "COMPLETE" and "适用费率另行核对" in wrong_basis["证据状态说明"]
        assert "暂不可比" in wrong_basis["核算情况"] and "含税" in wrong_basis["需补材料或复核动作"]
        assert wrong_basis["应计(分)"] is None and wrong_basis["差额(分)"] is None
        assert "票据" in index["MISSING_RECEIPT"]["需补材料或复核动作"]
        assert "已按确认规则计算" in index["MISSING_POD"]["核算情况"]
    finally:
        wb.close()
