"""Case discovery and confirmed mapping reuse across billing periods."""
from __future__ import annotations

import json

import pytest

from conftest import HEADERS
from freight_core.errors import InvalidInput, NotFound, VersionConflict
from freight_core.periods import PeriodService
from freight_core.service import ReconciliationService


def _case(svc, month, *, title="华东月度账单", carrier="C-1", organization_ref="ORG-A",
          amount_basis="GROSS"):
    return svc.freight_create_case(title, carrier, f"2026-{month:02d}-01T00:00:00+08:00",
                                   f"2026-{month + 1:02d}-01T00:00:00+08:00",
                                   amount_basis=amount_basis, organization_ref=organization_ref)["id"]


def _confirm_mapping(svc, case_id, kind="bill", header=None, fields=None, amount_units=None):
    doc = svc.mappings.prepare(svc.workspace_id, case_id, kind, header or HEADERS[kind], fields,
                               amount_units=amount_units)
    svc.mappings.confirm(doc["id"], svc.actor_id, f"confirmed-{doc['id']}")
    return doc["id"]


def _rule(svc, case_id, name, start, end, *, route="R-1", status="CONFIRMED"):
    with svc.db.conn:
        svc.db.conn.execute(
            "INSERT INTO rate_rules (id, workspace_id, case_id, rule_id, version, carrier_id,"
            " route_id, vehicle_class, charge_code, currency, amount_basis, effective_from,"
            " effective_to, formula, rate_minor, confirmed, created_at, status)"
            " VALUES (?, ?, ?, ?, 1, 'C-1', ?, 'V-1', 'BASE', 'CNY', 'GROSS', ?, ?,"
            " 'PER_TRIP', 100, ?, '2026-09-01T00:00:00+08:00', ?)",
            (f"{case_id}-{name}", svc.workspace_id, case_id, name, route,
             f"2026-{start}T00:00:00+08:00", f"2026-{end}T00:00:00+08:00",
             int(status == "CONFIRMED"), status),
        )


def test_find_cases_matches_month_and_title_without_selecting(svc):
    foreign = ReconciliationService(svc.root, workspace_id="FOREIGN")
    try:
        service = PeriodService(svc.db, svc.mappings)
        first = _case(svc, 9, title="华东月度账单 A")
        second = _case(svc, 9, title="华东月度账单 B")
        _case(svc, 8, title="华东月度账单 上期")
        other_org = _case(svc, 9, title="华东月度账单 C", organization_ref="ORG-B")
        _case(foreign, 9, title="华东月度账单 外部")
        svc.freight_prepare_mapping(first, "bill", HEADERS["bill"])
        with svc.db.conn:
            for run_id, date, status in [("RUN-OLD", "09-09", "SUCCEEDED"),
                                         ("RUN-LATEST", "09-10", "PARTIAL")]:
                svc.db.conn.execute(
                    "INSERT INTO runs (run_id, case_id, workspace_id, case_revision,"
                    " rule_bundle_digest, mapping_digest, matching_digest, input_digest,"
                    " engine_version, created_at, status, amount_complete)"
                    " VALUES (?, ?, ?, 1, '', '', '', '', 'test', ?, ?, ?)",
                    (run_id, first, svc.workspace_id, f"2026-{date}T00:00:00+08:00", status,
                     int(status == "SUCCEEDED")),
                )
        found = service.find_cases(svc.workspace_id, carrier_id="C-1", period="2026-09", limit=1)
        assert found["count"] == 3
        assert found["selection_required"] is True and found["next_offset"] == 1
        by_title = service.find_cases(svc.workspace_id, title="华东月度账单 a")
        [match] = by_title["items"]
        assert by_title["selection_required"] is False
        assert match["case_id"] == first
        assert match["latest_run"]["run_id"] == "RUN-LATEST"
        assert match["latest_run"]["status"] == "PARTIAL"
        assert {todo["code"] for todo in match["todo"]} == {"PENDING_CONFIRMATION", "AMOUNT_INCOMPLETE"}
        filtered = service.find_cases(svc.workspace_id, carrier_id="C-1", period="2026-09",
                                      organization_ref="ORG-A")
        assert {item["case_id"] for item in filtered["items"]} == {first, second}
        assert other_org not in {item["case_id"] for item in filtered["items"]}
        with pytest.raises(InvalidInput, match="YYYY-MM"):
            service.find_cases(svc.workspace_id, carrier_id="C-1", period="2026-9")
    finally:
        foreign.close()


def test_candidate_scope_and_exact_reuse(svc):
    service = PeriodService(svc.db, svc.mappings)
    case = _case(svc, 9)
    same_period = _case(svc, 9)
    next_period = _case(svc, 10)
    other_carrier = _case(svc, 8, carrier="C-2")
    other_org = _case(svc, 8, organization_ref="ORG-B")
    legacy_org = _case(svc, 8, organization_ref=None)
    old = _case(svc, 7)
    prior = _case(svc, 8)
    trips_only = _case(svc, 8)
    overlap = svc.freight_create_case("重叠账期", "C-1", "2026-08-20T00:00:00+08:00",
                                      "2026-09-02T00:00:00+08:00", organization_ref="ORG-A")["id"]
    for candidate in [case, same_period, next_period, other_carrier, other_org, legacy_org, old, overlap]:
        _confirm_mapping(svc, candidate)
    _confirm_mapping(svc, trips_only, "trips")
    prior_mapping = _confirm_mapping(svc, prior)

    found = service.find_reusable_mappings(svc.workspace_id, case, "bill")
    assert [item["case_id"] for item in found["items"]] == [prior, old]
    assert found["selection_required"] is True
    assert found["items"][0]["mapping"]["id"] == prior_mapping
    with pytest.raises(NotFound):
        service.plan_mapping_reuse(svc.workspace_id, case, "bill", other_org, HEADERS["bill"])
    with pytest.raises(InvalidInput, match="earlier"):
        service.plan_mapping_reuse(svc.workspace_id, case, "bill", overlap, HEADERS["bill"])
    with pytest.raises(VersionConflict):
        service.plan_mapping_reuse(svc.workspace_id, case, "bill", prior, HEADERS["bill"],
                                   source_mapping_version_id="old-version")

    # An equivalent destination mapping can continue with its existing confirmation.
    plan = service.plan_mapping_reuse(svc.workspace_id, case, "bill", prior, HEADERS["bill"],
                                      source_mapping_version_id=prior_mapping)
    assert plan["exact_reuse"] and plan["can_prepare"] and plan["already_active"]
    assert plan["confirmation_items"] == []
    assert plan["amount_units"] == {"amount_minor": "minor"}


def test_only_changed_fields_and_units_need_reconfirmation(svc):
    service = PeriodService(svc.db, svc.mappings)
    prior = _case(svc, 8)
    case = _case(svc, 9)
    source_header = ["账单金额" if name == "amount_minor" else name for name in HEADERS["bill"]]
    source_fields = {name: name for name in source_header if name != "账单金额"}
    source_fields["账单金额"] = "amount_minor"
    _confirm_mapping(svc, prior, header=source_header, fields=source_fields,
                     amount_units={"amount_minor": "yuan"})

    exact = service.plan_mapping_reuse(svc.workspace_id, case, "bill", prior, source_header)
    assert exact["exact_reuse"] and exact["can_prepare"] and not exact["already_active"]
    assert exact["amount_units"] == {"amount_minor": "yuan"}
    unit_change = service.plan_mapping_reuse(svc.workspace_id, case, "bill", prior, source_header,
                                            amount_units={"amount_minor": "minor"})
    assert unit_change["can_prepare"] and not unit_change["exact_reuse"]
    assert unit_change["confirmation_items"] == [{"code": "AMOUNT_UNIT_CHANGED", "field": "amount_minor",
                                                  "previous": "yuan", "current": "minor"}]
    added = service.plan_mapping_reuse(svc.workspace_id, case, "bill", prior, source_header + ["备注"])
    assert added["can_prepare"] and not added["exact_reuse"]
    assert added["confirmation_items"] == [{"code": "COLUMN_ADDED", "column": "备注"}]
    assert added["stable_fields"] == exact["stable_fields"]

    new_header = ["结算金额" if name == "账单金额" else name for name in source_header]
    renamed = service.plan_mapping_reuse(svc.workspace_id, case, "bill", prior, new_header)
    assert not renamed["can_prepare"]
    assert "amount_minor" in renamed["missing_required"]
    no_unit = service.plan_mapping_reuse(svc.workspace_id, case, "bill", prior, new_header,
                                        fields={"结算金额": "amount_minor"})
    assert not no_unit["can_prepare"] and no_unit["missing_amount_units"] == ["amount_minor"]
    fixed = service.plan_mapping_reuse(svc.workspace_id, case, "bill", prior, new_header,
                                      fields={"结算金额": "amount_minor"},
                                      amount_units={"amount_minor": "minor"})
    assert fixed["can_prepare"] and not fixed["exact_reuse"]
    assert fixed["stable_fields"] == {k: v for k, v in exact["stable_fields"].items() if k != "账单金额"}
    assert {item["code"] for item in fixed["confirmation_items"]} == {
        "COLUMN_ADDED", "COLUMN_REMOVED", "FIELD_CHANGED", "AMOUNT_UNIT_CHANGED"}
    assert svc.mappings.get_confirmed(case, "bill") is None

    different_basis = _case(svc, 9, amount_basis="NET")
    changed = service.plan_mapping_reuse(svc.workspace_id, different_basis, "bill", prior, source_header)
    assert not changed["can_prepare"] and not changed["exact_reuse"]
    assert changed["amount_units"] == {} and changed["missing_amount_units"] == ["amount_minor"]
    assert "AMOUNT_BASIS_CHANGED" in {item["code"] for item in changed["confirmation_items"]}

    both_amounts = source_header + ["amount_minor"]
    conflict = service.plan_mapping_reuse(svc.workspace_id, case, "bill", prior, both_amounts,
                                         fields={})
    assert not conflict["can_prepare"]
    assert {"code": "MAPPING_TARGET_CONFLICT", "field": "amount_minor",
            "columns": ["amount_minor", "账单金额"]} in conflict["confirmation_items"]
    chosen = service.plan_mapping_reuse(svc.workspace_id, case, "bill", prior, both_amounts,
                                       fields={"amount_minor": "amount_minor"})
    assert chosen["can_prepare"] and chosen["amount_units"] == {"amount_minor": "minor"}


def test_legacy_identity_mapping_can_continue_without_unknown_columns(svc):
    service = PeriodService(svc.db, svc.mappings)
    prior = _case(svc, 8, organization_ref=None)
    case = _case(svc, 9, organization_ref=None)
    version = _confirm_mapping(svc, prior, "rates")
    with svc.db.conn:
        svc.db.conn.execute(
            "UPDATE mapping_versions SET fields = ?, header = NULL, amount_units = NULL,"
            " configuration_digest = NULL WHERE id = ?",
            (json.dumps({name: name for name in HEADERS["rates"]}), version),
        )
    plan = service.plan_mapping_reuse(svc.workspace_id, case, "rates", prior, HEADERS["rates"])
    assert plan["exact_reuse"] and plan["can_prepare"]
    assert plan["amount_units"] == {"cap_minor": "minor", "rate_minor": "minor"}
    assert "schema_version" not in plan["fields"]
    assert "workspace_id" not in plan["fields"]


def test_facade_reuses_one_confirmation_and_checks_source_version(svc):
    prior = _case(svc, 8)
    case = _case(svc, 9)
    source_id = _confirm_mapping(svc, prior)
    args = (case, "bill", prior, HEADERS["bill"])
    pending = svc.freight_prepare_mapping_reuse(*args, source_mapping_version_id=source_id)
    retry = svc.freight_prepare_mapping_reuse(*args)
    assert retry["confirmation_id"] == pending["confirmation_id"]
    assert not pending["confirmed"]
    assert svc.mappings.get_confirmed(case, "bill") is None

    newer_id = _confirm_mapping(svc, prior)
    with pytest.raises(VersionConflict, match="source mapping changed"):
        svc.admin_confirm(pending["confirmation_id"])
    assert svc.mappings.get_confirmed(case, "bill") is None
    updated = svc.freight_prepare_mapping_reuse(*args, source_mapping_version_id=newer_id)
    svc.admin_confirm(updated["confirmation_id"])
    assert svc.mappings.get_confirmed(case, "bill")["id"] == updated["id"]
    assert svc.admin_confirm(updated["confirmation_id"])["idempotent"] is True
    applied = svc.freight_prepare_mapping_reuse(*args)
    assert applied["already_active"] is True and "confirmation_id" not in applied
    assert not svc.rules.load_confirmed(case)


def test_expired_contract_and_gaps_do_not_activate_prices(svc):
    service = PeriodService(svc.db, svc.mappings)
    prior = _case(svc, 8)
    case = _case(svc, 9)
    _confirm_mapping(svc, prior)
    _rule(svc, prior, "expired", "08-01", "09-01")
    _rule(svc, prior, "middle", "09-06", "09-14")
    _rule(svc, prior, "tail", "09-14", "10-01")
    _rule(svc, prior, "future", "10-01", "11-01", route="R-2")
    _rule(svc, case, "current", "09-03", "09-10")
    _rule(svc, case, "draft", "09-10", "10-01", status="DRAFT")
    coverage = service.contract_coverage(svc.workspace_id, case, prior)
    assert {r["rule_id"]: r["validity"] for r in coverage["prior_clauses"]} == {
        "expired": "EXPIRED", "future": "NOT_YET_EFFECTIVE",
        "middle": "PARTIAL_PERIOD", "tail": "PARTIAL_PERIOD",
    }
    assert coverage["rates_inherited"] is False
    assert [(g["from"][:10], g["to"][:10]) for g in coverage["prior_coverage_gaps"]
            if g["route_id"] == "R-1"] == [("2026-09-01", "2026-09-06")]
    assert [(g["from"][:10], g["to"][:10]) for g in coverage["current_coverage_gaps"]
            if g["route_id"] == "R-1"] == [("2026-09-01", "2026-09-03"), ("2026-09-10", "2026-10-01")]
    assert [r["rule_id"] for r in svc.rules.load_confirmed(case)] == ["current"]
    assert service.plan_mapping_reuse(svc.workspace_id, case, "bill", prior,
                                      HEADERS["bill"])["contract_coverage"] == coverage
