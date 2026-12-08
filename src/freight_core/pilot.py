"""Observed pilot activity within one local installation and workspace.

Operational hooks may pass their SQLite connection to commit the milestone with
the operation. Reports are computed only from recorded activity. Business rows
are used to validate milestones and are never backfilled into the pilot log.
"""
from __future__ import annotations

import hmac
import json
import math
import secrets
import statistics
from collections import Counter, defaultdict
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

from .domain import COMPARABLE, RUN_PARTIAL, RUN_SUCCEEDED
from .errors import InvalidInput
from .money import instant

_STAGES = ("selected", "imported", "reviewable", "internal_exported", "next_period_exported")
_REPEAT_OPERATIONS = frozenset(("selection", "preflight", "import", "run", "export"))
_SELECTION_EVENTS = frozenset(("selected", "preflight", "preflight_failed"))

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS pilot_key (id INTEGER PRIMARY KEY CHECK(id=1), secret BLOB NOT NULL)",
    "CREATE TABLE IF NOT EXISTS pilot_demo_cases (case_key TEXT PRIMARY KEY)",
    """CREATE TABLE IF NOT EXISTS pilot_events (
        workspace_key TEXT NOT NULL, user_key TEXT NOT NULL, expert_version TEXT NOT NULL,
        event_key TEXT PRIMARY KEY, event TEXT NOT NULL, at TEXT NOT NULL,
        case_key TEXT, business_key TEXT, carrier_key TEXT, period_from TEXT, period_to TEXT,
        demo INTEGER NOT NULL, elapsed_ms REAL, operation TEXT, source_keys TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_pilot_workspace_at ON pilot_events(workspace_key, at)",
)


def _stamp(at: datetime | None) -> str:
    at = datetime.now(UTC) if at is None else at
    if at.utcoffset() is None:
        raise InvalidInput("Pilot timestamps require an explicit timezone.")
    return at.astimezone(UTC).isoformat(timespec="microseconds")


def _key(secret: bytes, kind: str, *parts: str) -> str:
    data = json.dumps([kind, *parts], ensure_ascii=False, separators=(",", ":")).encode()
    return hmac.digest(secret, data, "sha256").hex()


class PilotMetrics:
    def __init__(self, db, workspace_id: str, actor_id: str, expert_version: str, *,
                 business_id: str | None = None):
        self.db = db
        self.workspace_id = workspace_id
        self.actor_id = actor_id
        self.expert_version = expert_version
        self.business_id = business_id

    def record_case(self, case_id: str, *, demo: bool = False, conn=None) -> None:
        """Persist a trusted demo designation for later hooks in other processes."""
        if demo:
            with self._write(conn) as conn:
                secret = self._secret(conn)
                case = self._case(conn, case_id)
                self._mark_demo(conn, self._case_fields(secret, case)[0])

    def record_selection(self, case_id: str | None, selection_id: str, *, demo: bool = False,
                         at: datetime | None = None, conn=None) -> bool:
        """Record a bill selection. Supply its local content fingerprint as selection_id."""
        return self._record("selected", selection_id, case_id, demo=demo, at=at, conn=conn)

    def record_preflight(self, preflight_id: str, elapsed_ms: float | None = None, *,
                         case_id: str | None = None, demo: bool = False,
                         at: datetime | None = None, conn=None) -> bool:
        """Save one single-table preflight sample per local input with optional duration."""
        if elapsed_ms is not None and (type(elapsed_ms) not in (int, float)
                                       or not math.isfinite(elapsed_ms) or elapsed_ms < 0):
            raise InvalidInput("Preflight duration must be a finite nonnegative millisecond value.")
        return self._record("preflight", preflight_id, case_id, demo=demo, at=at,
                            elapsed_ms=elapsed_ms, conn=conn)

    def record_preflight_failure(self, preflight_id: str, *, case_id: str | None = None,
                                 demo: bool = False, at: datetime | None = None, conn=None) -> bool:
        """Distinguish a known validation failure from a selection with no recorded outcome."""
        return self._record("preflight_failed", preflight_id, case_id, demo=demo, at=at, conn=conn)

    def record_import(self, case_id: str, asset_id: str, *, demo: bool = False, conn=None) -> bool:
        """Record a nonempty bill import using the persisted asset's time and fingerprint."""
        with self._write(conn) as conn:
            asset = conn.execute(
                "SELECT sha256, imported_at FROM assets WHERE id=? AND case_id=? AND workspace_id=?"
                " AND kind='bill' AND detail_rows>0 AND status='CONFIRMED'",
                (asset_id, case_id, self.workspace_id),
            ).fetchone()
            if asset is None:
                return False
            return self._record("imported", asset_id, case_id, demo=demo,
                                at=instant(asset["imported_at"]), fingerprint=asset["sha256"], conn=conn)

    def record_reviewable(self, case_id: str, run_id: str, *, demo: bool = False, conn=None) -> bool:
        """Record a completed run with at least one reviewable, comparable bill result."""
        with self._write(conn) as conn:
            run = conn.execute(
                "SELECT created_at, source_ids FROM runs WHERE run_id=? AND case_id=? AND workspace_id=?"
                " AND status IN (?,?) AND comparable_line_count>0"
                " AND EXISTS(SELECT 1 FROM results WHERE run_id=runs.run_id"
                " AND comparison_status=? AND trace<>'[]' AND source_refs<>'[]')",
                (run_id, case_id, self.workspace_id, RUN_SUCCEEDED, RUN_PARTIAL, COMPARABLE),
            ).fetchone()
            if run is None:
                return False
            return self._record("reviewable", run_id, case_id, demo=demo,
                                at=instant(run["created_at"]), source_assets=json.loads(run["source_ids"]),
                                conn=conn)

    def record_internal_export(self, case_id: str, export_id: str, *, demo: bool = False,
                               conn=None) -> bool:
        """Record the confirmed local release of a frozen, internal export."""
        with self._write(conn) as conn:
            release = conn.execute(
                "SELECT e.run_id, e.projection, c.confirmed_at, c.payload FROM exports e"
                " JOIN confirmation_requests c ON e.confirmation_ref=c.id"
                " AND c.workspace_id=e.workspace_id AND c.case_id=e.case_id"
                " WHERE e.export_id=? AND e.case_id=? AND e.workspace_id=?"
                " AND e.status IN ('RELEASED','DOWNLOADED') AND e.projection IN ('internal','INTERNAL_FULL')"
                " AND c.kind='export' AND c.status='CONFIRMED' AND c.confirmed_at IS NOT NULL",
                (export_id, case_id, self.workspace_id),
            ).fetchone()
            if release is None:
                return False
            payload = json.loads(release["payload"])
            if (payload.get("mode") != "REQUEST_FREEZE" or payload.get("export_id") != export_id
                    or payload.get("run_id") != release["run_id"]
                    or payload.get("projection") != release["projection"]):
                return False
            return self._record("internal_exported", export_id, case_id, demo=demo,
                                at=instant(release["confirmed_at"]), conn=conn)

    def record_repeat(self, operation: str, attempt_id: str, *, case_id: str | None = None,
                      demo: bool = False, at: datetime | None = None, conn=None) -> bool:
        """Count a separately observed click. Retries must reuse the same attempt_id."""
        if operation not in _REPEAT_OPERATIONS:
            raise InvalidInput("Unknown pilot repeat operation.")
        return self._record("repeat", attempt_id, case_id, operation=operation, demo=demo,
                            at=at, conn=conn)

    def summary(self, now: datetime | None = None) -> dict:
        """Return timestamped, aggregate pilot statistics for the current workspace."""
        as_of = _stamp(now)
        conn = self.db.conn
        initialized = conn.execute("SELECT 1 FROM sqlite_master WHERE name='pilot_key'").fetchone()
        secret = conn.execute("SELECT secret FROM pilot_key WHERE id=1").fetchone() if initialized else None
        rows = []
        if secret is not None:
            rows = conn.execute(
                "SELECT e.*, d.case_key IS NOT NULL AS case_demo FROM pilot_events e"
                " LEFT JOIN pilot_demo_cases d ON e.case_key=d.case_key"
                " WHERE workspace_key=? AND at<=? ORDER BY e.at, e.rowid",
                (_key(secret[0], "workspace", self.workspace_id), as_of),
            ).fetchall()
        return _summarize(rows, instant(as_of))

    def _write(self, conn):
        return self.db.write() if conn is None else nullcontext(conn)

    @staticmethod
    def _secret(conn) -> bytes:
        for statement in _SCHEMA:
            conn.execute(statement)
        row = conn.execute("SELECT secret FROM pilot_key WHERE id=1").fetchone()
        if row is not None:
            return row[0]
        secret = secrets.token_bytes(32)
        conn.execute("INSERT INTO pilot_key VALUES (1, ?)", (secret,))
        return secret

    def _case(self, conn, case_id):
        case = conn.execute("SELECT * FROM cases WHERE id=? AND workspace_id=?",
                            (case_id, self.workspace_id)).fetchone()
        if case is None:
            raise InvalidInput("Pilot case is outside this workspace or does not exist.")
        return case

    def _case_fields(self, secret, case) -> tuple:
        business = case["organization_ref"] if "organization_ref" in case.keys() else None
        business = business or self.business_id
        business_key = (_key(secret, "business", self.workspace_id, business) if business
                        else _key(secret, "workspace-business", self.workspace_id))
        return (
            _key(secret, "case", self.workspace_id, case["id"]),
            business_key, _key(secret, "carrier", self.workspace_id, case["carrier_id"]),
            _stamp(instant(case["period_from"])), _stamp(instant(case["period_to"])),
        )

    @staticmethod
    def _mark_demo(conn, case_key: str) -> None:
        conn.execute("INSERT OR IGNORE INTO pilot_demo_cases VALUES (?)", (case_key,))

    def _record(self, event, ref, case_id, *, demo, at, conn, elapsed_ms=None,
                operation=None, fingerprint=None, source_assets=None) -> bool:
        if not isinstance(ref, str) or not ref:
            raise InvalidInput("A local pilot event identifier is required.")
        with self._write(conn) as conn:
            secret = self._secret(conn)
            fields = (None,) * 5
            if case_id is not None:
                fields = self._case_fields(secret, self._case(conn, case_id))
                if demo:
                    self._mark_demo(conn, fields[0])
                demo = bool(conn.execute("SELECT 1 FROM pilot_demo_cases WHERE case_key=?",
                                         (fields[0],)).fetchone())
            user = _key(secret, "user", self.workspace_id, self.actor_id)
            demo_partition = str(bool(demo)) if event in _SELECTION_EVENTS else ""
            event_key = _key(secret, event, user, demo_partition, operation or "", ref)
            occurred_at = _stamp(at)
            source_keys = None
            if event in _SELECTION_EVENTS:
                source_keys = _key(secret, "selected", user, demo_partition, "", ref)
                if event == "preflight":
                    started = conn.execute("SELECT at FROM pilot_events WHERE event_key=?",
                                           (source_keys,)).fetchone()
                    if started is not None:
                        duration = (instant(occurred_at) - instant(started[0])).total_seconds() * 1000
                        if duration >= 0:
                            elapsed_ms = max(duration, elapsed_ms or 0)
            elif event == "imported":
                source_keys = _key(secret, "asset", self.workspace_id, ref)
            elif source_assets is not None:
                source_keys = json.dumps([_key(secret, "asset", self.workspace_id, asset_id)
                                          for asset_id in source_assets])
            added = conn.execute(
                "INSERT INTO pilot_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(event_key) DO NOTHING",
                (_key(secret, "workspace", self.workspace_id), user, self.expert_version,
                 event_key, event, occurred_at, *fields, bool(demo), elapsed_ms, operation, source_keys),
            ).rowcount
            if event == "selected":
                fingerprint = ref
            if fingerprint is not None and case_id is not None:
                # A bill selected outside of a case can now be attributed to its first case.
                selection_key = _key(secret, "selected", user, str(bool(demo)), "", fingerprint)
                conn.execute(
                    "UPDATE pilot_events SET case_key=?, business_key=?, carrier_key=?,"
                    " period_from=?, period_to=? WHERE event_key=? AND case_key IS NULL",
                    (*fields, selection_key),
                )
            return bool(added)


def _count_rate(total: int, success: int, pending: int) -> dict:
    denominator = total - pending
    return {"numerator": success, "denominator": denominator, "pending": pending,
            "rate": success / denominator if denominator else None}


def _cohort_report(cohorts, now: datetime, window: timedelta, *, mature_only=False) -> dict:
    success = pending = 0
    for first, followup in cohorts:
        deadline = instant(first["at"]) + window
        converted = followup is not None and instant(followup["at"]) <= deadline
        if now < deadline and (mature_only or not converted):
            pending += 1
        elif converted:
            success += 1
    return _count_rate(len(cohorts), success, pending)


def _period(row) -> tuple:
    return row["business_key"], row["carrier_key"], row["period_from"], row["period_to"]


def _summarize(rows, now: datetime) -> dict:
    stages = Counter()
    demo = Counter()
    repeats = Counter()
    groups = defaultdict(Counter)
    preflights, preflight_failures, selected_inputs = {}, set(), set()
    selections, imports, exports = {}, defaultdict(set), defaultdict(list)
    reviewable = {}
    review_periods, export_periods = set(), set()
    reruns = 0

    def count(row, event):
        stages[event] += 1
        groups[(row["user_key"], row["expert_version"], *_period(row))][event] += 1

    for row in rows:
        event, user = row["event"], row["user_key"]
        if row["demo"] or row["case_demo"]:
            demo[event] += 1
            continue
        if event == "preflight":
            preflights[row["source_keys"] or row["event_key"]] = row["elapsed_ms"]
        elif event == "preflight_failed":
            preflight_failures.add(row["source_keys"])
        elif event == "repeat":
            repeats[row["operation"]] += 1
        elif event == "selected":
            selections.setdefault(user, row)
            selected_inputs.add(row["event_key"])
            count(row, event)
        elif event == "imported":
            if user in selections:
                imports[user].add(row["source_keys"])
            count(row, event)
        elif event == "reviewable":
            if user in selections and imports[user].intersection(json.loads(row["source_keys"])):
                reviewable.setdefault(user, row)
            key = (user, *_period(row))
            if key in review_periods:
                reruns += 1
                groups[(user, row["expert_version"], *_period(row))]["same_period_reruns"] += 1
            else:
                review_periods.add(key)
                count(row, event)
        elif event == "internal_exported":
            key = (user, *_period(row))
            if key not in export_periods:
                export_periods.add(key)
                exports[user].append(row)
                count(row, event)

    first_bill = [(row, reviewable.get(user)) for user, row in selections.items()]
    reuse = []
    for entries in exports.values():
        first = entries[0]
        if first["period_from"] >= first["period_to"]:
            continue
        followup = next((row for row in entries[1:] if _period(row)[:2] == _period(first)[:2]
                         and row["period_from"] == first["period_to"]
                         and row["period_to"] > row["period_from"]), None)
        reuse.append((first, followup))
        if followup is not None:
            count(followup, "next_period_exported")

    def rates(first_cohorts, reuse_cohorts):
        return {
            "first_bill_24h": _cohort_report(first_cohorts, now, timedelta(hours=24)),
            "reuse_45d": _cohort_report(reuse_cohorts, now, timedelta(days=45), mature_only=True),
        }

    timed = [value for value in preflights.values() if value is not None]
    incomplete_preflights = selected_inputs - preflights.keys()
    group_keys = ("anonymous_user", "expert_version", "business", "carrier", "period_from", "period_to")
    versions = sorted({row["expert_version"] for row in rows})
    return {
        "as_of": _stamp(now),
        "observed_from": rows[0]["at"] if rows else None,
        "history_scope": "observed_events_only",
        **rates(first_bill, reuse),
        "totals": {event: stages[event] for event in _STAGES},
        "demo": {event: demo[event] for event in (*_STAGES[:-1], "preflight", "preflight_failed", "repeat")},
        "same_period_reruns": reruns,
        "duplicate_clicks": {"total": sum(repeats.values()), "by_operation": dict(repeats)},
        "preflight": {"count": len(preflights), "incomplete_count": len(incomplete_preflights),
                      "known_failed_count": len(incomplete_preflights & preflight_failures), "timed_count": len(timed),
                      "median_ms": statistics.median(timed) if timed else None},
        "groups": [dict(zip(group_keys, group), **{event: counts[event] for event in _STAGES},
                        same_period_reruns=counts["same_period_reruns"])
                   for group, counts in groups.items()],
        "by_expert_version": [dict(expert_version=version, **rates(
            [entry for entry in first_bill if entry[0]["expert_version"] == version],
            [entry for entry in reuse if entry[0]["expert_version"] == version],
        )) for version in versions],
    }
