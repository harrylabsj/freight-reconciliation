"""ExportService（§12.1 H、§16.1、§19.2/19.3）：冻结 → 固定投影导出。

- 冻结前置：金额解析完整、源合计无冲突、行归属守恒（否则只能导草稿）。
- 导出绑定一版 run 与 input_digest；不自动发送；对外投影不含其他承运商报价、
  系统路径、完整联系方式（§19.3）。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import uuid
from pathlib import Path

from ..errors import InvalidInput, NotFound, VersionConflict
from ..ingest.service import assets_amount_complete, bill_totals_match, input_digest
from ..money import canonical_hash
from ..reconcile.sources import RunSourceRows
from ..rules.registry import RuleRegistry
from .xlsx import build_markdown, build_workbook


class ExportService:
    def __init__(self, db, file_store):
        self.db = db
        self.files = file_store

    def freeze_run(self, workspace_id: str, case_id: str, run_id: str, actor_id: str,
                   expected_revision: int | None = None) -> dict:
        with self.db.write():
            case, run = self._case_and_run(workspace_id, case_id, run_id)
            if expected_revision is not None and case["case_revision"] != expected_revision:
                raise VersionConflict("case revision changed; re-read before freezing")
            assets = self._current_inputs(case, run)
            frozen = self._bill_amount_complete(case_id, run, assets)
            if frozen and case["status"] == "FROZEN" and case["frozen_run_id"] == run_id:
                return {"run_id": run_id, "frozen": True, "note": None}
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            if frozen:
                self.db.conn.execute(
                    "UPDATE cases SET status='FROZEN', frozen_run_id=?, case_revision=case_revision+1,"
                    " updated_at=? WHERE id=?", (run_id, now, case_id),
                )
            self.db.conn.execute(
                "INSERT INTO audit_events (at, actor_id, event, case_id, run_id, detail)"
                " VALUES (?,?,?,?,?,?)",
                (now, actor_id, "run_frozen" if frozen else "run_draft_only",
                 case_id, run_id, json.dumps({"amount_complete": frozen})),
            )
        return {"run_id": run_id, "frozen": frozen,
                "note": None if frozen else "账单缺行、金额不完整或源合计不平，只能导出草稿。"}

    def _case_and_run(self, workspace_id: str, case_id: str, run_id: str):
        case = self.db.conn.execute(
            "SELECT * FROM cases WHERE id=? AND workspace_id=?", (case_id, workspace_id),
        ).fetchone()
        run = self.db.conn.execute(
            "SELECT * FROM runs WHERE run_id=? AND case_id=? AND workspace_id=?",
            (run_id, case_id, workspace_id),
        ).fetchone()
        if case is None or run is None:
            raise NotFound("run not found in case")
        if run["status"] not in ("SUCCEEDED", "PARTIAL"):
            raise InvalidInput("a finished run is required")
        return dict(case), dict(run)

    def _current_inputs(self, case: dict, run: dict) -> list[dict]:
        case_id = case["id"]
        latest = self.db.conn.execute(
            "SELECT run_id FROM runs WHERE case_id=? ORDER BY rowid DESC LIMIT 1",
            (case_id,),
        ).fetchone()
        assets = [dict(row) for row in self.db.conn.execute(
            "SELECT * FROM assets WHERE case_id=? ORDER BY id", (case_id,),
        )]
        registry = RuleRegistry(self.db)
        rules = registry.load_confirmed(case_id, case["workspace_id"])
        if (case["status"] in ("RUNNING", "ARCHIVED") or latest["run_id"] != run["run_id"]
                or run["input_digest"] != input_digest(assets)
                or run["rule_bundle_digest"] != registry.bundle_digest(rules)):
            raise VersionConflict("case inputs or run changed; reconcile the current case before freezing")
        return assets

    def _bill_amount_complete(self, case_id: str, run: dict, assets: list[dict]) -> bool:
        return bool(run["amount_complete"] and assets_amount_complete(assets)
                    and bill_totals_match(self.db.conn, case_id, assets, json.loads(run["summary"])))

    def _require_frozen(self, case: dict, run: dict) -> None:
        if case["status"] != "FROZEN" or case["frozen_run_id"] != run["run_id"]:
            raise VersionConflict("formal export requires the current frozen run; choose DRAFT for review")
        assets = self._current_inputs(case, run)
        if not self._bill_amount_complete(case["id"], run, assets):
            raise InvalidInput("bill totals are incomplete; choose DRAFT for review")

    def run_sources(self, run: dict) -> tuple[list[dict], list[dict]]:
        source_ids = set(json.loads(run["source_ids"]))
        assets = [dict(r) for r in self.db.conn.execute(
            "SELECT * FROM assets WHERE case_id=? ORDER BY id", (run["case_id"],),
        ) if r["id"] in source_ids]
        registry = RuleRegistry(self.db)
        snapshot = self.db.conn.execute(
            "SELECT rules FROM run_rule_snapshots WHERE run_id=?", (run["run_id"],),
        ).fetchone()
        # For a legacy run use current rules only when its stored digest verifies them.
        rules = (json.loads(snapshot["rules"]) if snapshot is not None else
                 registry.load_confirmed(run["case_id"], run["workspace_id"]))
        if ({a["id"] for a in assets} != source_ids or input_digest(assets) != run["input_digest"]
                or registry.bundle_digest(rules) != run["rule_bundle_digest"]):
            raise VersionConflict(
                "the run's original sources or rules cannot be verified; reconcile again",
                recovery_action="run reconciliation again to create a verifiable export",
            )
        return assets, rules

    def prepare_export(self, workspace_id: str, case_id: str, run_id: str, purpose: str,
                       actor_id: str, projection: str = "carrier", mode: str | None = None) -> dict:
        """Prepare one run's export and bind its review decisions to the confirmation."""
        if projection not in ("carrier", "CARRIER_REDACTED", "internal", "INTERNAL_FULL"):
            raise InvalidInput("unknown export projection")
        if mode not in (None, "DRAFT", "REQUEST_FREEZE"):
            raise InvalidInput("unknown export mode")
        export_id = f"EXP-{uuid.uuid4().hex[:12]}"
        req_id = f"CRF-{uuid.uuid4().hex[:12]}"
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self.db.write():
            case, run = self._case_and_run(workspace_id, case_id, run_id)
            self.run_sources(run)
            if mode is None:
                mode = "REQUEST_FREEZE" if (case["status"] == "FROZEN"
                                             and case["frozen_run_id"] == run_id) else "DRAFT"
            if mode == "REQUEST_FREEZE":
                self._require_frozen(case, run)
            unresolved = self.db.conn.execute(
                "SELECT COUNT(*) FROM results WHERE run_id=? AND comparison_status<>'COMPARABLE'",
                (run_id,),
            ).fetchone()[0]
            decisions = [dict(r) for r in self.db.conn.execute(
                "SELECT decision_id, group_id, decision, reason, actor_id, status, confirmed_at,"
                " result_digest FROM review_decisions WHERE run_id=? AND case_id=? AND workspace_id=?"
                " ORDER BY confirmed_at, decision_id", (run_id, case_id, workspace_id),
            )]
            payload = {"export_id": export_id, "run_id": run_id, "purpose": purpose,
                       "projection": projection, "mode": mode, "input_digest": run["input_digest"],
                       "rule_bundle_digest": run["rule_bundle_digest"],
                       "unresolved_group_count": unresolved, "decisions": decisions}
            coverage = (f"可比行 {run['comparable_line_count']}/{run['bill_line_count']}；"
                        f"{'草稿' if mode == 'DRAFT' else '已冻结'}")
            self.db.conn.execute(
                "INSERT INTO exports (export_id, workspace_id, case_id, run_id,"
                " input_digest, projection, purpose, status, actor_id, confirmation_ref,"
                " unresolved_group_count, coverage_note, artifacts, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (export_id, workspace_id, case_id, run_id, run["input_digest"], projection,
                 purpose, "PREPARED", actor_id, None, unresolved, coverage, "[]", now),
            )
            self.db.conn.execute(
                "INSERT INTO confirmation_requests (id, kind, workspace_id, case_id,"
                " object_digest, payload, status, nonce, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (req_id, "export", workspace_id, case_id, canonical_hash(payload),
                 json.dumps(payload, ensure_ascii=False), "PENDING", uuid.uuid4().hex, now),
            )
        return {"export_id": export_id, "confirmation_id": req_id, "status": "PREPARED",
                "mode": mode, "unresolved_group_count": unresolved}

    def release_export(self, confirmation_id: str, actor_id: str, nonce: str) -> dict:
        """Render from the confirmed inputs and publish the local artifact references atomically."""
        with self.db.write():
            req = self.db.conn.execute(
                "SELECT * FROM confirmation_requests WHERE id=?", (confirmation_id,),
            ).fetchone()
            if req is None:
                raise NotFound("confirmation request not found")
            if req["nonce"] != nonce or req["kind"] != "export":
                raise InvalidInput("confirmation nonce mismatch")
            payload = json.loads(req["payload"])
            export_id, run_id = payload["export_id"], payload["run_id"]
            if req["status"] == "CONFIRMED":
                return {"export_id": export_id, "status": "RELEASED", "idempotent": True}
            if "mode" not in payload or canonical_hash(payload) != req["object_digest"]:
                raise VersionConflict("export confirmation is stale; prepare the export again")
            case, run = self._case_and_run(req["workspace_id"], req["case_id"], run_id)
            if (payload["input_digest"] != run["input_digest"]
                    or payload["rule_bundle_digest"] != run["rule_bundle_digest"]):
                raise VersionConflict("run sources changed; prepare the export again")
            draft = payload["mode"] == "DRAFT"
            if not draft:
                self._require_frozen(case, run)
            assets, rules = self.run_sources(run)
            source_rows = RunSourceRows(self.db.conn, case["id"], [a["id"] for a in assets])
            groups = [dict(r) for r in self.db.conn.execute(
                "SELECT * FROM charge_groups WHERE run_id=? ORDER BY group_id", (run_id,),
            )]
            results = [dict(r) for r in self.db.conn.execute(
                "SELECT * FROM results WHERE run_id=? ORDER BY group_id", (run_id,),
            )]
            run_history = [dict(r) for r in self.db.conn.execute(
                "SELECT run_id, status, created_at, supersedes_run_id, summary FROM runs WHERE case_id=?"
                " AND rowid <= (SELECT rowid FROM runs WHERE run_id=?) ORDER BY rowid",
                (case["id"], run_id),
            )]
            decisions = payload["decisions"]
            carrier_view = payload["projection"] in ("carrier", "CARRIER_REDACTED")
            if carrier_view:
                assets, decisions, run_history = [], [], []
                rules = [r for r in rules if r["carrier_id"] == case["carrier_id"]]
                rules = [{**r, "rate_minor": None, "confirmation_ref": None} for r in rules]
            summary = json.loads(run["summary"])
            data = build_workbook(run, results, groups, decisions,
                                  [self._asset(a) for a in assets], rules, run_history, case,
                                  draft=draft, carrier_view=carrier_view, source_rows=source_rows)
            md = build_markdown(run, summary, case, payload["unresolved_group_count"],
                                draft=draft, carrier_view=carrier_view)
            artifacts = []
            for kind, content in (("xlsx", data), ("md", md.encode("utf-8"))):
                name = f"{export_id}.{kind}"
                path, digest = self.files.write_output(name, content)
                artifacts.append({"name": name, "path": path, "sha256": digest,
                                  "kind": "xlsx" if kind == "xlsx" else "markdown"})
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            self.db.conn.execute(
                "UPDATE exports SET status='RELEASED', confirmation_ref=?, artifacts=? WHERE export_id=?",
                (confirmation_id, json.dumps(artifacts, ensure_ascii=False), export_id),
            )
            self.db.conn.execute(
                "UPDATE confirmation_requests SET status='CONFIRMED', actor_id=?, confirmed_at=? WHERE id=?",
                (actor_id, now, confirmation_id),
            )
            self.db.conn.execute(
                "INSERT INTO audit_events (at, actor_id, event, case_id, run_id, detail)"
                " VALUES (?,?,?,?,?,?)",
                (now, actor_id, "export_released", case["id"], run_id,
                 json.dumps({"export_id": export_id, "mode": payload["mode"]})),
            )
        return {"export_id": export_id, "status": "RELEASED", "artifacts": artifacts,
                "mode": payload["mode"], "note": "导出文件仅保存到本地。"}

    def read_artifact(self, workspace_id: str, export_id: str, name: str) -> bytes:
        relative_path = str(Path("files") / "exports" / name)
        row = self.db.conn.execute(
            "SELECT artifacts FROM exports WHERE export_id=? AND workspace_id=?"
            " AND status IN ('RELEASED','DOWNLOADED')", (export_id, workspace_id),
        ).fetchone()
        if row is None:
            raise NotFound("export artifact not found")
        artifact = next((a for a in json.loads(row["artifacts"])
                         if a["name"] == name and a["path"] == relative_path), None)
        if artifact is None:
            raise NotFound("export artifact not found")
        try:
            content = self.files.resolve(relative_path).read_bytes()
        except OSError as exc:
            raise NotFound("export artifact not found") from exc
        if hashlib.sha256(content).hexdigest() != artifact["sha256"]:
            raise NotFound("export artifact could not be verified")
        return content

    def mark_downloaded(self, export_id: str, actor_id: str) -> dict:
        row = self.db.conn.execute("SELECT status FROM exports WHERE export_id=?",
                                   (export_id,)).fetchone()
        if row is None:
            raise NotFound("export not found")
        if row["status"] != "RELEASED":
            raise InvalidInput("export not released yet")
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self.db.conn:
            self.db.conn.execute("UPDATE exports SET status='DOWNLOADED'"
                                 " WHERE export_id=?", (export_id,))
            self.db.conn.execute(
                "INSERT INTO audit_events (at, actor_id, event, detail) VALUES (?,?,?,?)",
                (now, actor_id, "export_downloaded", json.dumps({"export_id": export_id})))
        return {"export_id": export_id, "status": "DOWNLOADED"}

    def _asset(self, r) -> dict:
        return {"asset_id": r["id"], "kind": r["kind"], "original_name": r["original_name"],
                "sha256": r["sha256"], "byte_size": r["byte_size"],
                "detail_rows": r["detail_rows"], "parse_error_rows": r["parse_error_rows"],
                "amount_complete": bool(r["amount_complete"]),
                "imported_at": r["imported_at"]}
