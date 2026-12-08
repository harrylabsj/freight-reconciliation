import json
from datetime import UTC, datetime, timedelta

import pytest

from freight_core.pilot import PilotMetrics
from freight_core.storage.db import Database

START = datetime(2026, 6, 1, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    with Database(tmp_path / "freight.db") as database:
        yield database


def create_case(conn, case_id, month=1, carrier="carrier-private", business=None, workspace="workspace-private"):
    conn.execute(
        "INSERT INTO cases (id, workspace_id, title, carrier_id, amount_basis, period_from, period_to,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (case_id, workspace, "case title private", carrier, "GROSS",
         f"2026-{month:02d}-01T00:00:00+08:00", f"2026-{month + 1:02d}-01T00:00:00+08:00",
         START.isoformat(), START.isoformat()),
    )
    if business is not None:
        conn.execute("UPDATE cases SET organization_ref=? WHERE id=?", (business, case_id))


def asset(conn, case_id, asset_id, sha, at, *, kind="bill", lines=1):
    conn.execute(
        "INSERT INTO assets (id, workspace_id, case_id, kind, original_name, sha256, byte_size,"
        " imported_at, parser_version, detail_rows, file_path, parsed_total_minor)"
        " VALUES (?, 'workspace-private', ?, ?, 'invoice-private.xlsx', ?, 1, ?, 'parser', ?,"
        " '/private/source.xlsx', 12345678)",
        (asset_id, case_id, kind, sha, at.isoformat(), lines),
    )


def run(conn, case_id, run_id, asset_id, at, *, comparable=True, source=True, status="PARTIAL"):
    conn.execute(
        "INSERT INTO runs (run_id, case_id, workspace_id, case_revision, rule_bundle_digest,"
        " mapping_digest, matching_digest, input_digest, engine_version, source_ids, created_at,"
        " status, comparable_line_count) VALUES (?, ?, 'workspace-private', 1, 'rule', 'mapping',"
        " 'matching', 'input', 'engine', ?, ?, ?, ?)",
        (run_id, case_id, json.dumps([asset_id]), at.isoformat(), status, int(comparable)),
    )
    conn.execute(
        "INSERT INTO results (run_id, group_id, comparison_status, evidence_status, billed_minor,"
        " issues, trace, source_refs, result_digest) VALUES (?, 'group', ?, 'VERIFIED', 12345678,"
        " '[]', '[\"trace step\"]', ?, 'result')",
        (run_id, "COMPARABLE" if comparable else "UNRESOLVED", '["source"]' if source else '[]'),
    )


def released(conn, case_id, export_id, at, *, mode="REQUEST_FREEZE", projection="INTERNAL_FULL",
             status="RELEASED"):
    confirmation_id = f"confirmation-{export_id}"
    conn.execute(
        "INSERT INTO confirmation_requests (id, kind, workspace_id, case_id, object_digest, payload,"
        " status, nonce, confirmed_at, created_at) VALUES (?, 'export', 'workspace-private', ?,"
        " 'digest', ?, 'CONFIRMED', 'nonce', ?, ?)",
        (confirmation_id, case_id, json.dumps({"mode": mode, "export_id": export_id,
                                               "run_id": "run", "projection": projection}),
         at.isoformat(), at.isoformat()),
    )
    conn.execute(
        "INSERT INTO exports (export_id, workspace_id, case_id, run_id, input_digest, projection,"
        " purpose, status, actor_id, confirmation_ref, created_at) VALUES (?, 'workspace-private', ?,"
        " 'run', 'digest', ?, 'purpose', ?, 'actor-private', ?, ?)",
        (export_id, case_id, projection, status, confirmation_id, at.isoformat()),
    )


def pilot(db, actor="actor-private", version="0.5.0"):
    return PilotMetrics(db, "workspace-private", actor, version)


def test_first_bill_tracks_unbound_selection_and_uses_reviewable_imported_source(db):
    metrics = pilot(db)
    with db.write() as conn:
        create_case(conn, "case-private")
        asset(conn, "case-private", "asset-legacy", "legacy-fingerprint", START - timedelta(days=1))
    assert metrics.summary(START)["observed_from"] is None
    assert metrics.record_selection(None, "new-fingerprint", at=START)
    assert metrics.record_preflight("new-fingerprint", 300, at=START)
    assert not metrics.record_selection(None, "new-fingerprint", at=START + timedelta(hours=1))
    assert not metrics.record_preflight("new-fingerprint", 900, at=START + timedelta(hours=1))
    assert metrics.summary(START)["first_bill_24h"] == {
        "numerator": 0, "denominator": 0, "pending": 1, "rate": None,
    }
    with db.write() as conn:
        case = "case-private"
        asset(conn, case, "asset-private", "new-fingerprint", START + timedelta(hours=1))
        assert metrics.record_import(case, "asset-private", conn=conn)
        assert not metrics.record_import(case, "asset-private", conn=conn)
        asset(conn, case, "asset-empty", "empty-fingerprint", START, lines=0)
        assert not metrics.record_import(case, "asset-empty", conn=conn)
        asset(conn, case, "asset-trips", "trips-fingerprint", START, kind="trips")
        assert not metrics.record_import(case, "asset-trips", conn=conn)

        run(conn, case, "legacy-run", "asset-legacy", START + timedelta(hours=1))
        assert metrics.record_reviewable(case, "legacy-run", conn=conn)
        run(conn, case, "unresolved-run", "asset-private", START + timedelta(hours=2), comparable=False)
        assert not metrics.record_reviewable(case, "unresolved-run", conn=conn)
        run(conn, case, "failed-run", "asset-private", START + timedelta(hours=3), status="FAILED")
        assert not metrics.record_reviewable(case, "failed-run", conn=conn)
        run(conn, case, "missing-source-run", "asset-private", START + timedelta(hours=4), source=False)
        assert not metrics.record_reviewable(case, "missing-source-run", conn=conn)
        run(conn, case, "private-run", "asset-private", START + timedelta(hours=24))
        assert metrics.record_reviewable(case, "private-run", conn=conn)
        assert not metrics.record_reviewable(case, "private-run", conn=conn)
    assert metrics.summary(START + timedelta(hours=23))["first_bill_24h"]["numerator"] == 0
    report = metrics.summary(START + timedelta(hours=24))
    assert report["first_bill_24h"] == {"numerator": 1, "denominator": 1, "pending": 0, "rate": 1.0}
    assert report["totals"] == {"selected": 1, "imported": 1, "reviewable": 1,
                                "internal_exported": 0, "next_period_exported": 0}
    assert report["preflight"] == {"count": 1, "incomplete_count": 0, "known_failed_count": 0,
                                   "timed_count": 1, "median_ms": 300}
    assert report["same_period_reruns"] == 1
    assert len(report["groups"]) == 1
    assert report["groups"][0]["period_from"] == "2025-12-31T16:00:00.000000+00:00"


def test_demo_preflight_repeats_coverage_and_private_storage(db):
    metrics = pilot(db)
    with db.write() as conn:
        create_case(conn, "demo-case-private")
        metrics.record_case("demo-case-private", demo=True, conn=conn)
        asset(conn, "demo-case-private", "demo-asset-private", "demo-fingerprint", START)
        assert metrics.record_import("demo-case-private", "demo-asset-private", conn=conn)
        run(conn, "demo-case-private", "demo-run-private", "demo-asset-private", START)
        assert metrics.record_reviewable("demo-case-private", "demo-run-private", conn=conn)
    assert metrics.record_selection("demo-case-private", "demo-fingerprint", at=START)
    assert metrics.record_preflight("demo-fingerprint", 100, demo=True, at=START)
    assert metrics.record_preflight("preflight-private", None, at=START)
    assert metrics.record_repeat("preflight", "contact-private", at=START)
    assert not metrics.record_repeat("preflight", "contact-private", at=START)
    real_version = pilot(db, version="0.5.1")
    assert real_version.record_selection(None, "real-fingerprint", at=START)
    assert not metrics.record_selection(None, "real-fingerprint", at=START)

    report = metrics.summary(START + timedelta(days=2))
    assert report["first_bill_24h"] == {"numerator": 0, "denominator": 1, "pending": 0, "rate": 0.0}
    assert report["history_scope"] == "observed_events_only"
    assert report["preflight"] == {"count": 1, "incomplete_count": 1, "known_failed_count": 0,
                                   "timed_count": 0, "median_ms": None}
    assert report["duplicate_clicks"] == {"total": 1, "by_operation": {"preflight": 1}}
    assert report["demo"]["selected"] == report["demo"]["imported"] == report["demo"]["reviewable"] == 1
    assert report["demo"]["preflight"] == 1
    assert report["by_expert_version"][0]["first_bill_24h"]["denominator"] == 0
    assert report["by_expert_version"][1]["first_bill_24h"]["denominator"] == 1
    assert report["groups"][0]["period_from"] is None
    another = PilotMetrics(db, "another-workspace-private", "actor-private", "0.5.0")
    assert another.summary(START + timedelta(days=2))["first_bill_24h"]["rate"] is None

    persisted = json.dumps([list(row) for row in db.conn.execute("SELECT * FROM pilot_events")])
    for raw in ("actor-private", "workspace-private", "demo-case-private", "demo-fingerprint",
                "real-fingerprint", "demo-asset-private", "demo-run-private", "contact-private",
                "invoice-private.xlsx", "/private/source.xlsx", "12345678"):
        assert raw not in persisted
        assert raw not in json.dumps(report)


def test_reuse_requires_mature_local_user_and_adjacent_same_organization_and_carrier(db):
    initial = pilot(db)
    upgraded = pilot(db, version="0.5.1")
    no_reuse = pilot(db, actor="other actor", version="0.5.1")
    late = pilot(db, actor="late actor", version="0.5.1")
    with db.write() as conn:
        create_case(conn, "first-case", business="organization-a")
        create_case(conn, "same-period", business="organization-a")
        create_case(conn, "wrong-carrier", month=2, carrier="another carrier", business="organization-a")
        create_case(conn, "wrong-business", month=2, business="organization-b")
        create_case(conn, "skipped-period", month=3, business="organization-a")
        create_case(conn, "next-case", month=2, business="organization-a")
        for id_, details in (("draft", {"mode": "DRAFT"}), ("carrier", {"projection": "carrier"}),
                             ("prepared", {"status": "PREPARED"})):
            released(conn, "first-case", id_, START, **details)
            assert not initial.record_internal_export("first-case", id_, conn=conn)
        released(conn, "first-case", "first-export", START)
        assert initial.record_internal_export("first-case", "first-export", conn=conn)
        assert no_reuse.record_internal_export("first-case", "first-export", conn=conn)
        assert late.record_internal_export("first-case", "first-export", conn=conn)
        assert not upgraded.record_internal_export("first-case", "first-export", conn=conn)
        for index, case in enumerate(("same-period", "wrong-carrier", "wrong-business", "skipped-period"), 1):
            released(conn, case, f"export-{index}", START + timedelta(days=index))
            assert upgraded.record_internal_export(case, f"export-{index}", conn=conn)
            assert no_reuse.record_internal_export(case, f"export-{index}", conn=conn)
        released(conn, "next-case", "next-export", START + timedelta(days=44))
        assert upgraded.record_internal_export("next-case", "next-export", conn=conn)
        released(conn, "next-case", "late-export", START + timedelta(days=46))
        assert late.record_internal_export("next-case", "late-export", conn=conn)

    assert initial.summary(START + timedelta(days=44))["reuse_45d"] == {
        "numerator": 0, "denominator": 0, "pending": 3, "rate": None,
    }
    assert initial.summary(START + timedelta(days=45))["reuse_45d"] == {
        "numerator": 1, "denominator": 3, "pending": 0, "rate": 1 / 3,
    }
    report = initial.summary(START + timedelta(days=46))
    assert report["totals"]["next_period_exported"] == 2
    assert report["by_expert_version"][0]["reuse_45d"]["numerator"] == 1
    assert report["by_expert_version"][1]["reuse_45d"]["numerator"] == 0


def test_milestones_follow_business_transaction_and_survive_reopening(db):
    metrics = pilot(db)
    with pytest.raises(RuntimeError, match="simulated write failure"):
        with db.write() as conn:
            create_case(conn, "rolled-back")
            metrics.record_selection("rolled-back", "fingerprint-rolled-back", at=START, conn=conn)
            raise RuntimeError("simulated write failure")
    assert metrics.summary(START)["observed_from"] is None
    assert metrics.record_selection(None, "persisted-fingerprint", at=START)
    with Database(db.path) as reopened:
        assert not pilot(reopened).record_selection(None, "persisted-fingerprint", at=START)
        assert pilot(reopened).summary(START)["totals"]["selected"] == 1


def test_first_bill_follows_anonymous_actor_across_versions_and_stops_at_24h(db):
    first = pilot(db)
    upgrade = pilot(db, version="0.5.1")
    other = pilot(db, actor="other actor")
    assert first.record_selection(None, "file", at=START)
    assert other.record_selection(None, "file", at=START)
    with db.write() as conn:
        create_case(conn, "case")
        asset(conn, "case", "asset", "file", START + timedelta(hours=1))
        assert upgrade.record_import("case", "asset", conn=conn)
        run(conn, "case", "run", "asset", START + timedelta(hours=23))
        assert upgrade.record_reviewable("case", "run", conn=conn)
        run(conn, "case", "late-run", "asset", START + timedelta(hours=25))
        assert other.record_import("case", "asset", conn=conn)
        assert other.record_reviewable("case", "late-run", conn=conn)

    report = first.summary(START + timedelta(hours=25))
    assert report["first_bill_24h"] == {"numerator": 1, "denominator": 2, "pending": 0, "rate": 0.5}
    assert report["by_expert_version"][0]["first_bill_24h"]["numerator"] == 1
    assert report["by_expert_version"][1]["first_bill_24h"]["numerator"] == 0


def test_preflight_times_the_first_selection_through_multiple_steps(db):
    metrics = pilot(db)
    assert metrics.record_selection(None, "selected", at=START)
    assert metrics.record_selection(None, "waiting", at=START)
    assert metrics.record_selection(None, "failed", at=START)
    assert metrics.record_preflight_failure("selected", at=START + timedelta(seconds=1))
    assert metrics.record_preflight_failure("failed", at=START + timedelta(seconds=1))
    assert metrics.record_selection(None, "selected", demo=True, at=START)
    assert metrics.record_preflight("selected", 50, demo=True, at=START)
    assert not metrics.record_preflight("selected", 400, demo=True, at=START + timedelta(seconds=1))
    assert metrics.summary(START + timedelta(seconds=1))["preflight"] == {
        "count": 0, "incomplete_count": 3, "known_failed_count": 2, "timed_count": 0, "median_ms": None,
    }

    assert not metrics.record_selection(None, "selected", at=START + timedelta(seconds=3))
    assert metrics.record_preflight("selected", 75, at=START + timedelta(seconds=5))
    assert not metrics.record_preflight("selected", 100, at=START + timedelta(seconds=8))
    report = metrics.summary(START + timedelta(seconds=8))
    assert report["preflight"] == {
        "count": 1, "incomplete_count": 2, "known_failed_count": 1, "timed_count": 1, "median_ms": 5000,
    }
    assert report["demo"]["preflight"] == 1
