"""IngestService（§5/§6）：资产登记 → 安全解析 → 归一化入库 → 控制总数。

- 同一案件内相同 kind + sha256 + 工作表范围重复导入返回原 asset（技术幂等，§10.1）。
- 三分区：可比明细 / 不可比待匹配 / 明确不属本案件；解析失败行保留原行并登记。
- 守恒等式：source_detail_signed_total = comparable + unresolved + out_of_scope
  （本表存储 parsed_total；三分区最终在运行层结算，导入层先给出全量有符号合计）。
"""
from __future__ import annotations

import datetime
import json
import uuid
from collections.abc import Callable
from pathlib import Path

from ..domain import (ASSET_KINDS, MAX_BILL_LINES_PER_CASE, MAX_FILES_PER_CASE,
                      OBJECT_CONFIRMED)
from ..errors import IdempotencyConflict, InvalidInput, LimitExceeded, NotFound, VersionConflict
from ..mapping.service import AMOUNT_UNITS, map_row, mapping_configuration
from ..money import bounded_int, canonical_hash
from ..storage.files import FileStore
from . import records
from .reader import ParsedFile, read_any

PARSER_VERSION = "ingest-0.2.0"


def input_digest(assets) -> str:
    return canonical_hash(sorted(
        ({"id": a["id"], "sha256": a["sha256"], "kind": a["kind"]} for a in assets),
        key=lambda asset: asset["id"],
    ))


def assets_amount_complete(assets) -> bool:
    return all(a["amount_complete"] and (a["declared_total_minor"] is None
                                         or a["declared_total_minor"] == a["parsed_total_minor"])
               for a in assets)


def bill_totals_match(conn, case_id: str, assets, summary: dict) -> bool:
    """Compare source controls, the normalized ledger, and the run's included/excluded rows."""
    bills = {a["id"]: a for a in assets if a["kind"] == "bill"}
    if not bills:
        return False
    ledger = {r["asset_id"]: r for r in conn.execute(
        "SELECT asset_id, COUNT(*) AS n, SUM(amount_minor) AS total,"
        " SUM(ABS(amount_minor)) AS absolute_total FROM bill_lines WHERE case_id=? GROUP BY asset_id",
        (case_id,),
    )}
    source_counts = dict(conn.execute(
        "SELECT asset_id, COUNT(*) FROM source_rows WHERE case_id=? AND kind='bill'"
        " AND parse_status='OK' GROUP BY asset_id", (case_id,),
    ).fetchall())
    for asset_id, asset in bills.items():
        row = ledger.get(asset_id)
        count, total = (row["n"], row["total"]) if row else (0, 0)
        if count != source_counts.get(asset_id, 0) or count != asset["detail_rows"]:
            return False
        if total != asset["parsed_total_minor"]:
            return False
    count = sum(row["n"] for row in ledger.values())
    return (
        ledger.keys() <= bills.keys()
        and source_counts.keys() <= bills.keys()
        and count > 0
        and count == summary["bill_line_count"]
        and sum(row["total"] for row in ledger.values()) == summary["source_signed_total_minor"]
        and sum(row["absolute_total"] for row in ledger.values()) == summary["abs_total_billed_minor"]
    )


class IngestService:
    def __init__(self, db, file_store: FileStore, mappings):
        self.db = db
        self.files = file_store
        self.mappings = mappings

    # ---- 内部工具 ----
    def _case(self, case_id: str) -> dict:
        row = self.db.conn.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
        if row is None:
            raise NotFound("case not found")
        return dict(row)

    def _audit(self, actor_id: str, event: str, case_id: str | None,
               run_id: str | None = None, detail: dict | None = None) -> None:
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self.db.conn.execute(
            "INSERT INTO audit_events (at, actor_id, event, case_id, run_id, detail)"
            " VALUES (?,?,?,?,?,?)",
            (now, actor_id, event, case_id, run_id,
             json.dumps(detail or {}, ensure_ascii=False)))

    def _import_configuration(self, case_id: str, kind: str, parsed: ParsedFile,
                              header_row: int) -> dict:
        if not parsed.sheets:
            raise InvalidInput("no source worksheets are available", field_path="sheet_name")
        first, *remaining = parsed.sheets
        config = self.mappings.evaluate_structure(case_id, kind, first.header)
        if not config["reusable_confirmed"]:
            raise InvalidInput(
                f"mapping not confirmed for worksheet {first.name!r}; prepare and confirm its columns and units",
                field_path="mapping", recovery_action="prepare and confirm a mapping profile")
        for sheet in remaining:
            if sheet.header != first.header:
                raise InvalidInput(
                    f"worksheet {sheet.name!r} has a different header",
                    field_path="sheet_name", recovery_action="select a single worksheet explicitly")
        return {
            "mapping_version_id": config["mapping"]["id"],
            "confirmation_ref": config["mapping"]["confirmation_ref"],
            "configuration_digest": config["configuration_digest"],
            "header": config["header"],
            "fields": config["fields"],
            "amount_units": config["amount_units"],
            "header_row": header_row,
            "sheets": [{"sheet": sheet.name, "sheet_index": sheet.sheet_index}
                       for sheet in parsed.sheets],
        }

    @staticmethod
    def _asset_matches_configuration(asset, header_row: int, config: dict | None = None) -> bool:
        if asset["import_configuration"]:
            old = json.loads(asset["import_configuration"])
            return (old["header_row"] == header_row
                    and (config is None or old["configuration_digest"] == config["configuration_digest"]))
        return header_row == 1 and (
            config is None or config["configuration_digest"] ==
            mapping_configuration(asset["kind"], config["header"])["configuration_digest"])

    def _existing_selection(self, case_id: str, kind: str, parsed: ParsedFile):
        requested_sheets = {sheet.name for sheet in parsed.sheets}
        existing = None
        for row in self.db.conn.execute(
                "SELECT * FROM assets WHERE case_id=? AND kind=? AND sha256=?",
                (case_id, kind, parsed.sha256)):
            existing_sheets = set(json.loads(row["selected_sheets"]))
            if parsed.container == "csv" or existing_sheets == requested_sheets:
                existing = row
            elif not existing_sheets or existing_sheets & requested_sheets:
                raise IdempotencyConflict(
                    "the selected worksheets overlap an already registered source",
                    recovery_action="select an unregistered worksheet or repeat the original selection")
        return existing

    def register_asset(self, workspace_id: str, case_id: str, kind: str,
                       upload_path: str, actor_id: str, *,
                       declared_total_minor: int | None = None,
                       scope_note: str | None = None,
                       amount_unit: str | None = None, expected_revision: int | None = None,
                       idempotency_key: str | None = None, sheet_name: str | None = None,
                       header_row: int = 1, on_selected: Callable[[str], None] | None = None,
                       on_imported: Callable[..., None] | None = None) -> dict:
        """Register the original source and normalize each row with its confirmed profile."""
        if kind not in ASSET_KINDS:
            raise InvalidInput(f"unknown asset kind: {kind}")
        case = self._case(case_id)
        if case["workspace_id"] != workspace_id:
            raise NotFound("case not found in this workspace")
        if not Path(upload_path).exists():
            raise InvalidInput("upload file does not exist")
        if declared_total_minor is not None:
            bounded_int(declared_total_minor)
        if amount_unit is not None and (not isinstance(amount_unit, str) or amount_unit not in AMOUNT_UNITS):
            raise InvalidInput("amount_unit must be yuan or minor", field_path="amount_unit")

        parsed: ParsedFile = read_any(upload_path, sheet_name=sheet_name, header_row=header_row)
        if on_selected is not None:
            on_selected(parsed.sha256)
        request_digest = canonical_hash({
            "case": case_id, "kind": kind, "sha256": parsed.sha256,
            "sheets": [sheet.sheet_index for sheet in parsed.sheets], "header_row": header_row,
            "declared_total_minor": declared_total_minor, "scope_note": scope_note,
            "amount_unit": amount_unit,
        })
        asset_id = f"AST-{uuid.uuid4().hex[:12]}"
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        detail_rows = parsed_total = parse_error_rows = 0

        with self.db.write():
            existing = self._existing_selection(case_id, kind, parsed)
            if existing is not None:
                if declared_total_minor is not None and declared_total_minor != existing["declared_total_minor"]:
                    raise IdempotencyConflict("the same source was registered with a different declared total")
                if scope_note is not None and scope_note != existing["scope_note"]:
                    raise IdempotencyConflict("the same source was registered with a different scope note")
                if not self._asset_matches_configuration(existing, header_row):
                    raise IdempotencyConflict(
                        "the same worksheets were registered with a different header row")
            if idempotency_key:
                prior = self.db.conn.execute(
                    "SELECT request_digest, response_ref FROM idempotency_keys WHERE workspace_id=?"
                    " AND operation='register_asset' AND idempotency_key=?",
                    (workspace_id, idempotency_key),
                ).fetchone()
                if prior:
                    same_asset = existing and json.loads(prior["response_ref"])["asset_id"] == existing["id"]
                    legacy_digest = canonical_hash({"case": case_id, "kind": kind})
                    legacy_retry = (same_asset and not existing["import_configuration"]
                                    and prior["request_digest"] == legacy_digest
                                    and amount_unit in (None, "minor"))
                    if not same_asset or not (request_digest == prior["request_digest"] or legacy_retry):
                        raise IdempotencyConflict("this import key already identifies a different source or selection")
                    return self._registered_asset_projection(existing, reimported=True)
            try:
                config = self._import_configuration(case_id, kind, parsed, header_row)
            except InvalidInput as exc:
                if existing is not None:
                    raise IdempotencyConflict("the same source was registered with a different mapping") from exc
                raise
            if amount_unit is not None and set(config["amount_units"].values()) != {amount_unit}:
                raise InvalidInput("amount_unit conflicts with the approved column units",
                                   field_path="amount_unit")
            if existing is not None:
                if not self._asset_matches_configuration(existing, header_row, config):
                    raise IdempotencyConflict("the same source was registered with a different mapping or amount unit")
                asset_id = existing["id"]
            if idempotency_key:
                self.db.conn.execute(
                    "INSERT INTO idempotency_keys VALUES (?, 'register_asset', ?, ?, ?, ?)",
                    (workspace_id, idempotency_key, request_digest,
                     json.dumps({"asset_id": asset_id}), now),
                )
            if existing is not None:
                return self._registered_asset_projection(existing, reimported=True)
            if expected_revision is not None and self._case(case_id)["case_revision"] != expected_revision:
                raise VersionConflict("case revision mismatch")
            n_files = self.db.conn.execute(
                "SELECT COUNT(*) FROM assets WHERE case_id=?", (case_id,)).fetchone()[0]
            if n_files >= MAX_FILES_PER_CASE:
                raise LimitExceeded(f"at most {MAX_FILES_PER_CASE} files per case")

            rel_path, stored_sha = self.files.ingest_file(upload_path)
            if stored_sha != parsed.sha256:
                raise InvalidInput("source file changed during import; select a stable copy")
            parser_fn, _ = records.ROW_PARSERS[kind]
            source_fields = {target: source for source, target in config["fields"].items()}
            prior_bill_count = 0
            if kind == "bill":
                prior_bill_count = self.db.conn.execute(
                    "SELECT COUNT(*) FROM bill_lines WHERE case_id=?", (case_id,)).fetchone()[0]

            for sheet in parsed.sheets:
                for row, row_number in zip(sheet.rows, sheet.row_numbers, strict=True):
                    error = row.get("__parse_error__")
                    original_cells = sheet.source_cells.get(row_number)
                    if not error and original_cells and any(
                            column > len(sheet.header) and value.strip()
                            for column, value in original_cells.items()):
                        error = f"additional values beyond the source header at row {row_number}"
                    normalized = None
                    if error is None:
                        mapped = map_row(row, config["fields"])
                        try:
                            rec = parser_fn(mapped, row_number, unit=config["amount_units"])
                        except InvalidInput as exc:
                            error = str(exc)
                            source_field = source_fields.get(exc.field_path)
                            if source_field and source_field != exc.field_path:
                                error = f"{error} (source column {source_field!r})"
                        else:
                            rec["source_ref"] = f"{asset_id}#S{sheet.sheet_index}!R{row_number}"
                            normalized = {**mapped, **rec}
                            if kind == "bill":
                                parsed_total += rec["amount_minor"]
                            if self._store_record(case_id, workspace_id, asset_id, kind, rec) is False:
                                error = f"duplicate bill line ID {rec['line_id']} at row {row_number}"
                    self._store_source_row(asset_id, case_id, sheet, row_number, kind, row,
                                           normalized, original_cells, error)
                    if error is not None:
                        parse_error_rows += 1
                    else:
                        detail_rows += 1
                        if kind == "bill" and prior_bill_count + detail_rows > MAX_BILL_LINES_PER_CASE:
                            raise LimitExceeded("bill lines per case exceed cap")

            amount_complete = parse_error_rows == 0 and declared_total_minor in (None, parsed_total)
            self.db.conn.execute(
                "INSERT INTO assets (id, workspace_id, case_id, kind, original_name,"
                " sha256, byte_size, imported_at, parser_version, scope_note, mime_type,"
                " selected_sheets, import_configuration, detail_rows, parse_error_rows,"
                " declared_total_minor, parsed_total_minor, amount_complete, file_path, status)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (asset_id, workspace_id, case_id, kind, Path(upload_path).name,
                 parsed.sha256, parsed.byte_size, now, PARSER_VERSION, scope_note,
                 f"application/{parsed.container}",
                 json.dumps([s.name for s in parsed.sheets], ensure_ascii=False),
                 json.dumps(config, ensure_ascii=False), detail_rows, parse_error_rows,
                 declared_total_minor, parsed_total, amount_complete, rel_path, OBJECT_CONFIRMED))
            if parsed.warnings:
                self._audit(actor_id, "import_warnings", case_id,
                            detail={"asset_id": asset_id, "warnings": parsed.warnings})
            self._audit(actor_id, "import_completed", case_id,
                        detail={"asset_id": asset_id, "kind": kind,
                                "detail_rows": detail_rows,
                                "parse_error_rows": parse_error_rows,
                                "configuration_digest": config["configuration_digest"]})
            self.db.conn.execute("UPDATE cases SET case_revision=case_revision+1, updated_at=? WHERE id=?",
                                 (now, case_id))
            if kind == "bill" and on_imported is not None:
                on_imported(asset_id, conn=self.db.conn)
        asset = self.db.conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
        return self._registered_asset_projection(asset)

    def _store_source_row(self, asset_id, case_id, sheet, row_number, kind, row, normalized,
                          original_cells, error) -> None:
        self.db.conn.execute(
            "INSERT INTO source_rows (asset_id, case_id, sheet, sheet_index, row_number, kind,"
            " payload, normalized_payload, original_cells, parse_status, parse_error)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (asset_id, case_id, sheet.name, sheet.sheet_index, row_number, kind,
             json.dumps(row, ensure_ascii=False),
             json.dumps(normalized, ensure_ascii=False) if normalized is not None else None,
             json.dumps(original_cells, ensure_ascii=False) if original_cells is not None else None,
             "OK" if error is None else "FAILED", error))

    def _store_record(self, case_id, workspace_id, asset_id, kind, rec) -> bool | None:
        c = self.db.conn
        if kind == "trips":
            c.execute("INSERT OR REPLACE INTO trips (case_id, trip_id, carrier_id, route_id,"
                      " vehicle_class, service_leg_id, departed_at, execution_status,"
                      " order_ids, asset_id, row_number) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (case_id, rec["trip_id"], rec["carrier_id"], rec["route_id"],
                       rec["vehicle_class"], rec["service_leg_id"], rec["departed_at"],
                       rec["execution_status"], json.dumps(rec["order_ids"]), asset_id,
                       rec["row_number"]))
        elif kind == "bill":
            return c.execute(
                "INSERT INTO bill_lines (case_id, line_id, carrier_id,"
                " trip_ref, service_leg_id, charge_code, occurrence_id, amount_minor,"
                " currency, amount_basis, reversal_of, asset_id, row_number)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT (case_id, line_id) DO NOTHING",
                (case_id, rec["line_id"], rec["carrier_id"], rec["trip_ref"],
                 rec["service_leg_id"], rec["charge_code"], rec["occurrence_id"],
                 rec["amount_minor"], rec["currency"], rec["amount_basis"],
                 rec["reversal_of"], asset_id, rec["row_number"]),
            ).rowcount == 1
        elif kind == "rates":
            existing = c.execute(
                "SELECT status FROM rate_rules WHERE case_id=? AND rule_id=? AND version=?",
                (case_id, rec["rule_id"], rec["version"]),
            ).fetchone()
            if existing and existing["status"] == OBJECT_CONFIRMED:
                raise InvalidInput("confirmed rate rule cannot be replaced; import a new version")
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            c.execute("INSERT OR REPLACE INTO rate_rules (id, workspace_id, case_id, rule_id,"
                      " version, carrier_id, route_id, vehicle_class, charge_code, currency,"
                      " amount_basis, effective_from, effective_to, formula, rate_minor,"
                      " free_seconds, block_seconds, cap_minor, confirmed, confirmation_ref,"
                      " source_refs, created_at, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
                      "?,?,?,?,?,?,?,?,?)",
                      (f"{case_id}-{rec['rule_id']}-v{rec['version']}", workspace_id, case_id,
                       rec["rule_id"], rec["version"], rec["carrier_id"], rec["route_id"],
                       rec["vehicle_class"], rec["charge_code"], rec["currency"],
                       rec["amount_basis"], rec["effective_from"], rec["effective_to"],
                       rec["formula"], rec["rate_minor"], rec["free_seconds"],
                       rec["block_seconds"], rec["cap_minor"], 0, None,
                       json.dumps([*rec["source_refs"], rec["source_ref"]]), now, "DRAFT"))
        elif kind == "waiting":
            c.execute("INSERT OR REPLACE INTO evidence_links (id, case_id, kind, trip_id,"
                      " occurrence_id, state, content_digest, amount_minor, currency,"
                      " amount_basis, elapsed_seconds, file_ref, reviewer_ref, asset_id,"
                      " row_number, source_ref) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (f"WAIT-{case_id}-{rec['trip_id']}-{rec['occurrence_id']}", case_id,
                       "WAIT", rec["trip_id"], rec["occurrence_id"],
                       "CONFLICT" if rec["time_inverted"] else
                       ("VERIFIED" if rec["time_evidence_verified"] else "MISSING"),
                       None, None, None, None, rec["elapsed_seconds"], rec["file_ref"],
                       None, asset_id, rec["row_number"], rec["source_ref"]))
        elif kind == "receipts":
            verified = rec["verified_status"] == "VERIFIED"
            digest = canonical_hash({"receipt_id": rec["receipt_id"],
                                     "amount_minor": rec["amount_minor"],
                                     "file_ref": rec["file_ref"]})
            c.execute("INSERT OR REPLACE INTO evidence_links (id, case_id, kind, trip_id,"
                      " occurrence_id, state, content_digest, amount_minor, currency,"
                      " amount_basis, elapsed_seconds, file_ref, reviewer_ref, asset_id,"
                      " row_number, source_ref) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (f"RCP-{case_id}-{rec['receipt_id']}", case_id, "RECEIPT",
                       rec["trip_id"], rec["occurrence_id"],
                       "VERIFIED" if verified else "MISSING", digest, rec["amount_minor"],
                       rec["currency"], rec["amount_basis"], None, rec["file_ref"], None,
                       asset_id, rec["row_number"], rec["source_ref"]))
        elif kind == "pod":
            state = rec["verified_status"] if rec["verified_status"] in (
                "VERIFIED", "MISSING", "CONFLICT") else "MISSING"
            c.execute("INSERT OR REPLACE INTO evidence_links (id, case_id, kind, trip_id,"
                      " occurrence_id, state, content_digest, amount_minor, currency,"
                      " amount_basis, elapsed_seconds, file_ref, reviewer_ref, asset_id,"
                      " row_number, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (f"POD-{case_id}-{rec['evidence_id']}", case_id, "POD",
                       rec["trip_id"], rec["occurrence_id"], state, None, None, None, None,
                       None, rec["file_ref"], rec["reviewer_ref"], asset_id,
                       rec["row_number"], None))
        elif kind == "history_trips":
            c.execute("INSERT OR REPLACE INTO trips (case_id, trip_id, carrier_id, route_id,"
                      " vehicle_class, service_leg_id, departed_at, execution_status,"
                      " order_ids, asset_id, row_number) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (f"{case_id}::history", rec["trip_id"], rec["carrier_id"],
                       rec["route_id"], rec["vehicle_class"], rec["service_leg_id"],
                       rec["departed_at"], rec["execution_status"],
                       json.dumps(rec["order_ids"]), asset_id, rec["row_number"]))

    # ---- 查询 ----
    def _registered_asset_projection(self, row, *, reimported: bool = False) -> dict:
        out = self._asset_projection(row, reimported)
        out["parse_errors"] = [dict(error) for error in self.db.conn.execute(
            'SELECT sheet, sheet_index, row_number AS row, parse_error AS error FROM source_rows'
            " WHERE asset_id=? AND parse_status='FAILED' ORDER BY id LIMIT 100", (row["id"],))]
        out["structure_reused"] = True
        out["source_total_mismatch"] = row["declared_total_minor"] not in (None, row["parsed_total_minor"])
        return out

    def _asset_projection(self, row, reimported: bool = False) -> dict:
        return {
            "schema_version": "0.1.0", "asset_id": row["id"],
            "workspace_id": row["workspace_id"], "case_id": row["case_id"],
            "kind": row["kind"], "original_name": row["original_name"],
            "sha256": row["sha256"], "byte_size": row["byte_size"],
            "imported_at": row["imported_at"], "parser_version": row["parser_version"],
            "scope_note": row["scope_note"], "mime_type": row["mime_type"],
            "selected_sheets": json.loads(row["selected_sheets"]),
            "import_configuration": json.loads(row["import_configuration"] or "null"),
            "detail_rows": row["detail_rows"], "parse_error_rows": row["parse_error_rows"],
            "declared_total_minor": row["declared_total_minor"],
            "parsed_total_minor": row["parsed_total_minor"],
            "amount_complete": bool(row["amount_complete"]),
            "file_path": row["file_path"], "reimported": reimported,
        }

    def get_asset(self, asset_id: str) -> dict:
        row = self.db.conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
        if row is None:
            raise NotFound("asset not found")
        return self._asset_projection(dict(row))

    def inspect_asset(self, asset_id: str, offset: int = 0, limit: int = 20) -> dict:
        asset = self.get_asset(asset_id)
        rows = self.db.conn.execute(
            "SELECT sheet, sheet_index, row_number, parse_status, parse_error, payload, original_cells"
            " FROM source_rows"
            " WHERE asset_id=? ORDER BY id LIMIT ? OFFSET ?",
            (asset_id, limit, offset)).fetchall()
        sample = []
        for r in rows:
            item = {"sheet": r["sheet"], "sheet_index": r["sheet_index"], "row_number": r["row_number"],
                    "parse_status": r["parse_status"]}
            if r["parse_error"]:
                item["parse_error"] = r["parse_error"]
            payload = json.loads(r["payload"])
            # 脱敏样例：只回列名与截断值（§17.1 freight_inspect_asset）
            item["sample"] = {k: (v[:8] + "…" if isinstance(v, str) and len(v) > 12 else v)
                              for k, v in list(payload.items())[:12]}
            if r["original_cells"] is not None:
                cells = json.loads(r["original_cells"])
                item["original_cells_sample"] = {
                    col: (value[:8] + "…" if len(value) > 12 else value)
                    for col, value in list(cells.items())[:12]
                }
            sample.append(item)
        asset["rows_sample"] = sample
        asset["warnings"] = []
        return asset
