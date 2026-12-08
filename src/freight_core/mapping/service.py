"""Prepare, confirm, and reuse source column mappings."""
from __future__ import annotations

import datetime
import json
from collections import Counter
from contextlib import nullcontext

from ..domain import OBJECT_CONFIRMED, OBJECT_DRAFT, OBJECT_SUPERSEDED
from ..errors import InvalidInput, NotFound, VersionConflict
from ..money import canonical_hash

REQUIRED_FIELDS = {
    "trips": ["trip_id", "carrier_id", "route_id", "vehicle_class", "service_leg_id",
              "departed_at", "execution_status"],
    "history_trips": ["trip_id", "carrier_id", "route_id", "vehicle_class",
                      "service_leg_id", "departed_at", "execution_status"],
    "bill": ["line_id", "carrier_id", "trip_ref", "service_leg_id", "charge_code",
             "occurrence_id", "amount_minor", "currency", "amount_basis"],
    "rates": ["rule_id", "version", "carrier_id", "route_id", "vehicle_class",
              "charge_code", "currency", "amount_basis", "effective_from",
              "effective_to", "formula", "rate_minor"],
    "waiting": ["occurrence_id", "trip_id", "verified_status"],
    "receipts": ["receipt_id", "trip_id", "occurrence_id", "amount_minor", "currency",
                 "amount_basis", "verified_status"],
    "pod": ["evidence_id", "trip_id", "evidence_type", "verified_status"],
}
OPTIONAL_FIELDS = {
    "trips": {"order_ids", "weight", "weight_unit"},
    "history_trips": {"order_ids", "weight", "weight_unit"},
    "bill": {"amount_unit", "reversal_of", "weight", "weight_unit", "evidence_ref"},
    "rates": {"free_seconds", "block_seconds", "cap_minor", "source_ref", "source_refs"},
    "waiting": {"arrived_at", "departed_at", "elapsed_seconds", "evidence_ref", "event_id"},
    "receipts": {"amount_unit", "evidence_ref"},
    "pod": {"occurrence_id", "asset_filename", "page_or_row", "reviewer_ref"},
}
AMOUNT_FIELDS = {"bill": {"amount_minor"}, "rates": {"rate_minor", "cap_minor"},
                 "receipts": {"amount_minor"}}
AMOUNT_UNITS = {"yuan", "minor"}


def structure_digest(kind: str, header: list[str]) -> str:
    return canonical_hash({"kind": kind, "header": list(header)})


def _conflicting_names(names: list[str]) -> list[str]:
    duplicates = Counter(name.strip() for name in names)
    return sorted(name or "(blank)" for name, count in duplicates.items() if count > 1)


def mapping_configuration(kind: str, header: list[str], fields: dict | None = None,
                          amount_units: dict | None = None) -> dict:
    """Return the effective profile and the fields/units awaiting confirmation."""
    if kind not in REQUIRED_FIELDS:
        raise InvalidInput(f"unknown asset kind {kind}")
    if not isinstance(header, list) or any(not isinstance(name, str) for name in header):
        raise InvalidInput("header must be a list of column names", field_path="header")
    if duplicates := _conflicting_names(header):
        raise InvalidInput(f"duplicate source columns: {', '.join(duplicates)}", field_path="header")
    if "__parse_error__" in header:
        raise InvalidInput("reserved source column __parse_error__", field_path="header")

    supported = set(REQUIRED_FIELDS[kind]) | OPTIONAL_FIELDS[kind]
    effective_fields = {name: name for name in header if name in supported}
    if fields is not None and not isinstance(fields, dict):
        raise InvalidInput("fields must map source columns to standard fields", field_path="fields")
    for source, target in (fields or {}).items():
        if not isinstance(source, str) or not source.strip() or source not in header:
            raise InvalidInput(f"source column {source!r} is not in the header", field_path="fields")
        if not isinstance(target, str) or target not in supported:
            raise InvalidInput(f"unsupported {kind} field {target!r}", field_path="fields")
        if source in supported and source != target:
            raise InvalidInput(f"standard column {source!r} cannot map to {target!r}", field_path="fields")
        effective_fields[source] = target
    if duplicates := _conflicting_names(list(effective_fields.values())):
        raise InvalidInput(f"multiple source columns map to {', '.join(duplicates)}",
                           field_path="fields")

    targets = set(effective_fields.values())
    money_fields = targets & AMOUNT_FIELDS.get(kind, set())
    units = {name: "minor" for name in money_fields if effective_fields.get(name) == name}
    if amount_units is not None and not isinstance(amount_units, dict):
        raise InvalidInput("amount_units must map standard amount fields to yuan or minor",
                           field_path="amount_units")
    for field, unit in (amount_units or {}).items():
        if field not in money_fields or not isinstance(unit, str) or unit not in AMOUNT_UNITS:
            raise InvalidInput(f"invalid amount unit {unit!r} for {field!r}", field_path="amount_units")
        units[field] = unit

    missing = [name for name in REQUIRED_FIELDS[kind] if name not in targets]
    if kind == "waiting" and not ({"arrived_at", "departed_at"} <= targets or
                                  "elapsed_seconds" in targets):
        missing.append("arrived_at+departed_at 或 elapsed_seconds（二选一）")
    structure = structure_digest(kind, header)
    config_digest = canonical_hash({"structure_digest": structure, "fields": effective_fields,
                                    "amount_units": units})
    return {"header": header, "fields": effective_fields, "amount_units": units,
            "missing_required": missing, "missing_amount_units": sorted(money_fields - units.keys()),
            "structure_digest": structure, "configuration_digest": config_digest}


def map_row(row: dict, fields: dict) -> dict:
    return {target: row.get(source) for source, target in fields.items()}


def require_complete_mapping(configuration: dict) -> None:
    if configuration["missing_required"]:
        raise InvalidInput("missing required fields: " + ", ".join(configuration["missing_required"]),
                           field_path="fields")
    if configuration["missing_amount_units"]:
        raise InvalidInput("confirm the unit for " + ", ".join(configuration["missing_amount_units"]),
                           field_path="amount_units")


class MappingService:
    def __init__(self, db):
        self.db = db

    def evaluate_structure(self, case_id: str, kind: str, header: list[str]) -> dict:
        """Check one sheet against the confirmed profile for this case and kind."""
        confirmed = self.get_confirmed(case_id, kind)
        current = mapping_configuration(kind, header)
        reusable = False
        if confirmed and current["structure_digest"] == confirmed["structure_digest"]:
            if confirmed["legacy"]:
                # v0.4.3 skipped custom mappings. Require a new confirmation before
                # interpreting one, even if its header also has standard columns.
                if all(source == target for source, target in confirmed["fields"].items()):
                    reusable = True
            else:
                current = mapping_configuration(kind, header, confirmed["fields"],
                                                confirmed["amount_units"])
                reusable = current["configuration_digest"] == confirmed["configuration_digest"]
        return {**current, "kind": kind, "mapping": confirmed,
                "reusable_confirmed": (reusable and not current["missing_required"]
                                       and not current["missing_amount_units"])}

    def prepare(self, workspace_id: str, case_id: str, kind: str, header: list[str],
                fields: dict | None = None, expected_revision: int | None = None, *,
                amount_units: dict | None = None) -> dict:
        """Save a draft for human confirmation, with any required fields still missing."""
        config = mapping_configuration(kind, header, fields, amount_units)
        with nullcontext() if self.db.conn.in_transaction else self.db.write():
            case = self.db.conn.execute(
                "SELECT case_revision FROM cases WHERE id=? AND workspace_id=?",
                (case_id, workspace_id)).fetchone()
            if case is None:
                raise NotFound("case not found in this workspace")
            if expected_revision is not None and case["case_revision"] != expected_revision:
                raise VersionConflict("case revision mismatch")
            version = self.db.conn.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM mapping_versions WHERE case_id=? AND kind=?",
                (case_id, kind)).fetchone()[0]
            mapping_id = f"MAP-{case_id}-{kind}"
            mid = f"{mapping_id}#v{version}"
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            self.db.conn.execute(
                "INSERT INTO mapping_versions (id, workspace_id, case_id, mapping_id, version,"
                " kind, structure_digest, fields, confirmed, confirmation_ref, created_at, status,"
                " header, amount_units, configuration_digest) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (mid, workspace_id, case_id, mapping_id, version, kind, config["structure_digest"],
                 json.dumps(config["fields"], ensure_ascii=False), 0, None, now, OBJECT_DRAFT,
                 json.dumps(header, ensure_ascii=False), json.dumps(config["amount_units"]),
                 config["configuration_digest"]))
        return {**config, "schema_version": "0.1.0", "mapping_id": mapping_id, "version": version,
                "workspace_id": workspace_id, "id": mid, "confirmed": False, "confirmation_ref": None}

    def confirm(self, mapping_version_id: str, actor_id: str,
                confirmation_ref: str) -> dict:
        """Activate a complete profile through the administrative confirmation path."""
        with nullcontext() if self.db.conn.in_transaction else self.db.write():
            row = self.db.conn.execute(
                "SELECT * FROM mapping_versions WHERE id=?", (mapping_version_id,)).fetchone()
            if row is None:
                raise NotFound("mapping version not found")
            out = {"mapping_id": row["mapping_id"], "version": row["version"]}
            if row["confirmed"]:
                return {**out, "confirmation_ref": row["confirmation_ref"]}
            config = self._configuration(row)
            if config["legacy"]:
                raise InvalidInput("prepare a new mapping to confirm its source columns and units",
                                   field_path="mapping")
            current = mapping_configuration(row["kind"], config["header"],
                                            config["fields"], config["amount_units"])
            if current["configuration_digest"] != config["configuration_digest"]:
                raise VersionConflict("mapping configuration changed; prepare it again")
            require_complete_mapping(current)
            if self.db.conn.execute(
                "SELECT 1 FROM mapping_versions WHERE case_id=? AND kind=? AND version>?"
                " AND status=?", (row["case_id"], row["kind"], row["version"],
                                 OBJECT_CONFIRMED)).fetchone():
                raise VersionConflict("a newer mapping is already confirmed")
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            self.db.conn.execute(
                "UPDATE mapping_versions SET status=? WHERE case_id=? AND kind=? AND status=?",
                (OBJECT_SUPERSEDED, row["case_id"], row["kind"], OBJECT_CONFIRMED))
            self.db.conn.execute(
                "UPDATE mapping_versions SET status=?, confirmed=1, confirmation_ref=? WHERE id=?",
                (OBJECT_CONFIRMED, confirmation_ref, mapping_version_id))
            self.db.conn.execute(
                "INSERT INTO audit_events (at, actor_id, event, case_id, detail) VALUES (?,?,?,?,?)",
                (now, actor_id, "mapping_confirmed", row["case_id"], json.dumps({
                    "mapping": mapping_version_id, "configuration_digest": config["configuration_digest"],
                })))
        return {**out, "confirmation_ref": confirmation_ref}

    @staticmethod
    def _configuration(row) -> dict:
        fields = json.loads(row["fields"])
        legacy = row["header"] is None
        units = (json.loads(row["amount_units"]) if not legacy else
                 {name: "minor" for name in AMOUNT_FIELDS.get(row["kind"], ())
                  if fields.get(name) == name})
        return {"mapping_id": row["mapping_id"], "version": row["version"], "id": row["id"],
                "structure_digest": row["structure_digest"], "fields": fields,
                "header": list(fields) if legacy else json.loads(row["header"]),
                "amount_units": units, "configuration_digest": row["configuration_digest"],
                "confirmation_ref": row["confirmation_ref"], "legacy": legacy}

    def get_confirmed(self, case_id: str, kind: str, *, workspace_id: str | None = None) -> dict | None:
        query = "SELECT * FROM mapping_versions WHERE case_id=? AND kind=? AND status=?"
        params = [case_id, kind, OBJECT_CONFIRMED]
        if workspace_id is not None:
            query += " AND workspace_id=?"
            params.append(workspace_id)
        row = self.db.conn.execute(query + " ORDER BY version DESC LIMIT 1", params).fetchone()
        return self._configuration(row) if row is not None else None
