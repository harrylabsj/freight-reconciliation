"""Workspace-scoped case discovery and explicit cross-period mapping proposals."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime

from .domain import ASSET_KINDS, CASE_ARCHIVED, CASE_FROZEN, MAX_PAGE_LIMIT
from .errors import InvalidInput, NotFound, VersionConflict
from .mapping import service as mapping
from .money import instant

_MONTH = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
_RATE_SCOPE = ("route_id", "vehicle_class", "charge_code", "currency", "amount_basis")


class PeriodService:
    def __init__(self, db, mappings):
        self.db = db
        self.mappings = mappings

    def find_cases(self, workspace_id: str, *, title: str | None = None,
                   carrier_id: str | None = None, period: str | None = None,
                   organization_ref: str | None = None, offset: int = 0,
                   limit: int = 50) -> dict:
        month = _parse_month(period) if period is not None else None
        for key, value in (("title", title), ("carrier_id", carrier_id),
                           ("organization_ref", organization_ref)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise InvalidInput("case search filter must be nonempty text", field_path=key)
        if not (title or carrier_id):
            raise InvalidInput("provide a case title or carrier_id to search")
        if offset < 0:
            raise InvalidInput("case search offset must be nonnegative")
        limit = min(max(limit, 1), MAX_PAGE_LIMIT)

        sql = "SELECT * FROM cases WHERE workspace_id = ?"
        params = [workspace_id]
        if carrier_id is not None:
            sql += " AND carrier_id = ?"
            params.append(carrier_id)
        if organization_ref is not None:
            sql += " AND organization_ref = ?"
            params.append(organization_ref)
        rows = self.db.conn.execute(sql + " ORDER BY updated_at DESC, id", params)
        search_title = title.strip().casefold() if title else None
        cases = [dict(row) for row in rows
                 if (search_title is None or search_title in row["title"].casefold())
                 and (month is None or _overlaps_month(row, month))]
        end = offset + limit
        return {"items": [self._case_snapshot(case) for case in cases[offset:end]],
                "count": len(cases), "selection_required": len(cases) > 1,
                "next_offset": end if end < len(cases) else None}

    def find_reusable_mappings(self, workspace_id: str, case_id: str, kind: str) -> dict:
        """List confirmed templates from completed periods, newest period first."""
        self._check_kind(kind)
        case = self._case(workspace_id, case_id)
        rows = self.db.conn.execute(
            "SELECT c.* FROM cases c WHERE c.workspace_id = ? AND c.carrier_id = ?"
            " AND c.organization_ref IS ? AND c.id <> ? AND EXISTS ("
            " SELECT 1 FROM mapping_versions m WHERE m.case_id = c.id"
            " AND m.workspace_id = c.workspace_id AND m.kind = ? AND m.status = 'CONFIRMED')",
            (workspace_id, case["carrier_id"], case["organization_ref"], case_id, kind),
        )
        prior = sorted((dict(row) for row in rows if _is_prior(row, case)),
                       key=lambda row: (instant(row["period_to"]), instant(row["period_from"]),
                                        row["id"]), reverse=True)
        items = []
        for source in prior:
            profile = self.mappings.get_confirmed(source["id"], kind, workspace_id=workspace_id)
            if profile is not None:
                items.append({**_case_identity(source), "mapping": profile})
        return {"case_id": case_id, "kind": kind, "items": items,
                "selection_required": len(items) > 1}

    def plan_mapping_reuse(self, workspace_id: str, case_id: str, kind: str,
                           source_case_id: str, header: list[str], *,
                           fields: dict | None = None, amount_units: dict | None = None,
                           source_mapping_version_id: str | None = None) -> dict:
        """Compare a selected prior profile to the proposed current structure and semantics."""
        self._check_kind(kind)
        case = self._case(workspace_id, case_id)
        source = self._prior_case(case, source_case_id)
        old = self.mappings.get_confirmed(source_case_id, kind, workspace_id=workspace_id)
        if old is None:
            raise NotFound("confirmed mapping not found for the selected prior case and kind")
        if source_mapping_version_id is not None and old["id"] != source_mapping_version_id:
            raise VersionConflict("prior mapping changed; choose the confirmed mapping again")

        # Validate the header and caller-supplied fields before applying any prior bindings.
        supplied = mapping.mapping_configuration(kind, header, fields)
        overrides = fields or {}
        old_fields = _supported_fields(kind, old["fields"])
        old_units = old["amount_units"]
        replaced_targets = set(overrides.values())
        inherited = {column: target for column, target in old_fields.items()
                     if column in header and column not in overrides and target not in replaced_targets}
        by_target = defaultdict(set)
        for column, target in [*supplied["fields"].items(), *inherited.items()]:
            by_target[target].add(column)
        conflicts = [{"code": "MAPPING_TARGET_CONFLICT", "field": target, "columns": sorted(columns)}
                     for target, columns in sorted(by_target.items()) if len(columns) > 1]
        for conflict in conflicts:
            for column in conflict["columns"]:
                inherited.pop(column, None)
        proposed = {**inherited, **overrides}
        stable = {column: target for column, target in old_fields.items()
                  if proposed.get(column, supplied["fields"].get(column)) == target}
        stable_targets = set(stable.values())
        basis_changed = any(case[key] != source[key] for key in ("currency", "amount_basis"))
        supplied_units = amount_units if amount_units is not None else {}
        if not isinstance(supplied_units, dict):
            raise InvalidInput("amount_units must map standard monetary fields to units",
                               field_path="amount_units")
        carried_units = {target: unit for target, unit in old_units.items()
                         if not basis_changed and target in stable_targets}
        config = mapping.mapping_configuration(kind, header, proposed, {**carried_units, **supplied_units})

        changes = _mapping_changes({**old, "fields": old_fields}, config)
        changes.extend(conflicts)
        if old["legacy"] and any(column != target for column, target in old["fields"].items()):
            changes.append({"code": "LEGACY_MAPPING_REVIEW",
                            "columns": [column for column, target in old["fields"].items()
                                        if column != target]})
        if basis_changed:
            changes.append({"code": "AMOUNT_BASIS_CHANGED",
                            "previous": {key: source[key] for key in ("amount_basis", "currency")},
                            "current": {key: case[key] for key in ("amount_basis", "currency")}})
        changes.extend({"code": "MISSING_FIELD", "field": name}
                       for name in config["missing_required"])
        changes.extend({"code": "MISSING_AMOUNT_UNIT", "field": name}
                       for name in config["missing_amount_units"])
        current = self.mappings.get_confirmed(case_id, kind, workspace_id=workspace_id)
        already_active = (current is not None and
                          current["configuration_digest"] == config["configuration_digest"])
        if current is not None and not already_active:
            changes.append({"code": "CURRENT_MAPPING_DIFFERS", "mapping_version_id": current["id"]})
        return {**config, "case_id": case_id, "kind": kind, "source_case_id": source_case_id,
                "source_mapping_version_id": old["id"], "stable_fields": stable,
                "current_mapping_version_id": current["id"] if current else None,
                "already_active": already_active, "confirmation_items": changes,
                "exact_reuse": not changes,
                "can_prepare": not (conflicts or config["missing_required"] or config["missing_amount_units"]),
                "contract_coverage": self._contract_coverage(case, source)}

    def contract_coverage(self, workspace_id: str, case_id: str, source_case_id: str) -> dict:
        """Report prior clause validity and confirm which known scopes have gaps now."""
        case = self._case(workspace_id, case_id)
        return self._contract_coverage(case, self._prior_case(case, source_case_id))

    def _contract_coverage(self, case: dict, source: dict) -> dict:
        start, end = instant(case["period_from"]), instant(case["period_to"])
        prior = self._contract_rules(source)
        current = self._contract_rules(case)
        current_scope = (case["currency"], case["amount_basis"])
        clauses = []
        for rule in prior:
            start_rule, end_rule = instant(rule["effective_from"]), instant(rule["effective_to"])
            if end_rule <= start:
                validity = "EXPIRED"
            elif start_rule >= end:
                validity = "NOT_YET_EFFECTIVE"
            elif start_rule <= start and end <= end_rule:
                validity = "COVERS_PERIOD"
            else:
                validity = "PARTIAL_PERIOD"
            clauses.append({**rule, "validity": validity,
                            "same_currency_and_basis": _scope(rule)[-2:] == current_scope})

        expected_scopes = {_scope(rule)[:3] + current_scope for rule in prior + current}
        prior_gaps = _coverage_gaps(prior, expected_scopes, start, end)
        current_gaps = _coverage_gaps(current, expected_scopes, start, end)
        return {"case_id": case["id"], "source_case_id": source["id"],
                "period_from": case["period_from"], "period_to": case["period_to"],
                "prior_clauses": clauses, "prior_coverage_gaps": prior_gaps,
                "current_coverage_gaps": current_gaps,
                "has_prior_contract": bool(prior),
                "has_current_contract": any(_scope(rule)[-2:] == current_scope for rule in current),
                "rates_inherited": False}

    def _contract_rules(self, case: dict) -> list[dict]:
        rows = self.db.conn.execute(
            "SELECT rule_id, version, route_id, vehicle_class, charge_code, currency,"
            " amount_basis, effective_from, effective_to FROM rate_rules"
            " WHERE case_id = ? AND workspace_id = ? AND carrier_id = ?"
            " AND status = 'CONFIRMED' AND confirmed = 1 ORDER BY rule_id, version",
            (case["id"], case["workspace_id"], case["carrier_id"]),
        )
        return [dict(row) for row in rows]

    def _case(self, workspace_id: str, case_id: str) -> dict:
        row = self.db.conn.execute("SELECT * FROM cases WHERE workspace_id = ? AND id = ?",
                                   (workspace_id, case_id)).fetchone()
        if row is None:
            raise NotFound("case not found in workspace")
        return dict(row)

    def _prior_case(self, case: dict, source_case_id: str) -> dict:
        source = self._case(case["workspace_id"], source_case_id)
        if source["organization_ref"] != case["organization_ref"]:
            raise NotFound("prior case not found in organization")
        if source["carrier_id"] != case["carrier_id"] or not _is_prior(source, case):
            raise InvalidInput("source must be an earlier, non-overlapping case for the same carrier",
                               field_path="source_case_id")
        return source

    def _case_snapshot(self, case: dict) -> dict:
        keys = (case["workspace_id"], case["id"])
        conn = self.db.conn
        run = conn.execute(
            "SELECT run_id, status, created_at, case_revision, amount_complete"
            " FROM runs WHERE workspace_id = ? AND case_id = ?"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1", keys,
        ).fetchone()
        job = conn.execute(
            "SELECT id AS job_id, status FROM jobs WHERE workspace_id = ? AND case_id = ?"
            " AND operation = 'start_run' ORDER BY created_at DESC, rowid DESC LIMIT 1", keys,
        ).fetchone()
        pending = conn.execute(
            "SELECT kind, COUNT(*) AS count FROM confirmation_requests WHERE workspace_id = ?"
            " AND case_id = ? AND status = 'PENDING' GROUP BY kind ORDER BY kind", keys,
        ).fetchall()
        todo = [{"code": "PENDING_CONFIRMATION", **dict(row)} for row in pending]
        if not any(row["kind"] == "rule_bundle" for row in pending):
            drafts = conn.execute(
                "SELECT COUNT(*) FROM rate_rules WHERE workspace_id = ? AND case_id = ?"
                " AND status = 'DRAFT'", keys,
            ).fetchone()[0]
            if drafts:
                todo.append({"code": "PREPARE_RATE_RULES", "count": drafts})
        if job and job["status"] in ("QUEUED", "RUNNING", "FAILED"):
            todo.append({"code": f'RUN_{job["status"]}', "job_id": job["job_id"]})
        if run:
            groups = conn.execute(
                "SELECT COUNT(*) FROM results r WHERE r.run_id = ? AND ("
                " r.comparison_status <> 'COMPARABLE' OR r.evidence_status <> 'COMPLETE'"
                " OR r.delta_minor <> 0 OR r.issues <> '[]') AND COALESCE(("
                " SELECT d.decision FROM review_decisions d WHERE d.workspace_id = ?"
                " AND d.case_id = ? AND d.run_id = r.run_id AND d.group_id = r.group_id"
                " AND d.result_digest = r.result_digest AND d.status = 'ACTIVE'"
                " ORDER BY d.confirmed_at DESC, d.rowid DESC LIMIT 1"
                " ), '') IN ('', 'NEEDS_EVIDENCE', 'DISPUTED')", (run["run_id"], *keys),
            ).fetchone()[0]
            if groups:
                todo.append({"code": "REVIEW_OPEN", "count": groups, "run_id": run["run_id"]})
            if not run["amount_complete"]:
                todo.append({"code": "AMOUNT_INCOMPLETE", "run_id": run["run_id"]})
        elif not job and case["status"] not in (CASE_FROZEN, CASE_ARCHIVED):
            present = {row["kind"] for row in conn.execute(
                "SELECT DISTINCT kind FROM assets WHERE workspace_id = ? AND case_id = ?"
                " AND status = 'CONFIRMED'", keys,
            )}
            missing = [kind for kind in ("bill", "trips", "rates") if kind not in present]
            if missing:
                todo.append({"code": "MISSING_INPUTS", "kinds": missing})
            elif not todo:
                todo.append({"code": "START_RECONCILIATION"})
        latest_run = {**dict(run), "amount_complete": bool(run["amount_complete"])} if run else None
        return {**_case_identity(case), "latest_run": latest_run,
                "latest_job": dict(job) if job else None, "todo": todo}

    @staticmethod
    def _check_kind(kind: str) -> None:
        if kind not in ASSET_KINDS:
            raise InvalidInput("unknown asset kind", field_path="kind")


def _case_identity(case: dict) -> dict:
    return {"case_id": case["id"], **{key: case[key] for key in (
        "title", "carrier_id", "organization_ref", "period_from", "period_to", "currency",
        "amount_basis", "status", "case_revision", "frozen_run_id", "updated_at",
    )}}


def _parse_month(value: str) -> tuple[int, int]:
    if not isinstance(value, str) or not _MONTH.fullmatch(value) or value[:4] == "0000":
        raise InvalidInput("use YYYY-MM for the billing month", field_path="period")
    return int(value[:4]), int(value[5:])


def _overlaps_month(case, month: tuple[int, int]) -> bool:
    start, end = instant(case["period_from"]), instant(case["period_to"])
    local_end = end.astimezone(start.tzinfo)
    # Compare the selected month to the end's local month, excluding midnight at its first day.
    end_month = (local_end.year, local_end.month)
    exclusive_end_month = local_end == local_end.replace(day=1, hour=0, minute=0,
                                                         second=0, microsecond=0)
    return ((start.year, start.month) <= month and
            (month < end_month or (month == end_month and not exclusive_end_month)))


def _is_prior(source, case) -> bool:
    return (source["id"] != case["id"] and instant(source["period_from"]) <
            instant(source["period_to"]) <= instant(case["period_from"]))


def _mapping_changes(old: dict, new: dict) -> list[dict]:
    old_header, new_header = old["header"], new["header"]
    old_fields, new_fields = old["fields"], new["fields"]
    old_units, new_units = old["amount_units"], new["amount_units"]
    changes = []
    if old["structure_digest"] != new["structure_digest"]:
        added = [name for name in new_header if name not in old_header]
        removed = [name for name in old_header if name not in new_header]
        changes.extend({"code": "COLUMN_ADDED", "column": name} for name in added)
        changes.extend({"code": "COLUMN_REMOVED", "column": name} for name in removed)
        if not (added or removed):
            changes.append({"code": "HEADER_ORDER_CHANGED"})
    for name in sorted(set(old_fields) | set(new_fields)):
        if old_fields.get(name) != new_fields.get(name):
            changes.append({"code": "FIELD_CHANGED", "column": name,
                            "previous": old_fields.get(name), "current": new_fields.get(name)})
    for name in sorted(set(old_units) | set(new_units)):
        if old_units.get(name) != new_units.get(name):
            changes.append({"code": "AMOUNT_UNIT_CHANGED", "field": name,
                            "previous": old_units.get(name), "current": new_units.get(name)})
    return changes


def _supported_fields(kind: str, fields: dict) -> dict:
    supported = set(mapping.REQUIRED_FIELDS[kind]) | mapping.OPTIONAL_FIELDS[kind]
    return {source: target for source, target in fields.items()
            if target in supported and (source not in supported or source == target)}


def _scope(rule: dict) -> tuple[str, ...]:
    return tuple(rule[key] for key in _RATE_SCOPE)


def _coverage_gaps(rules: list[dict], scopes: set[tuple[str, ...]], start: datetime,
                   end: datetime) -> list[dict]:
    intervals: dict[tuple[str, ...], list[tuple[datetime, datetime]]] = {}
    for rule in rules:
        rule_start = max(start, instant(rule["effective_from"]))
        rule_end = min(end, instant(rule["effective_to"]))
        if rule_start < rule_end:
            intervals.setdefault(_scope(rule), []).append((rule_start, rule_end))
    gaps = []
    for scope in sorted(scopes):
        scope_fields = dict(zip(_RATE_SCOPE, scope, strict=True))
        covered_through = start
        for rule_start, rule_end in sorted(intervals.get(scope, [])):
            if covered_through < rule_start:
                gaps.append({**scope_fields, "from": covered_through.isoformat(),
                             "to": rule_start.isoformat()})
            covered_through = max(covered_through, rule_end)
        if covered_through < end:
            gaps.append({**scope_fields, "from": covered_through.isoformat(), "to": end.isoformat()})
    return gaps
