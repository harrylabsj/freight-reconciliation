"""SQLite 存储层（§16.3）：17 张业务表 + 幂等键 + 管理确认请求。

- WAL 模式，仅限本地盘（不得放网络共享文件系统）。
- run 结果不可更新（应用层不提供 UPDATE results）；decision 绑定 result_digest。
- run_id + bill_line_id 唯一归属由 charge_groups.line_ids 与 bill_lines.consumption_run 共同约束。
"""
from __future__ import annotations

import hashlib
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

ASSET_TABLE = """
CREATE TABLE IF NOT EXISTS {table} (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL,
  case_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  original_name TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  byte_size INTEGER NOT NULL,
  imported_at TEXT NOT NULL,
  parser_version TEXT NOT NULL,
  scope_note TEXT,
  mime_type TEXT,
  selected_sheets TEXT NOT NULL DEFAULT '[]',
  import_configuration TEXT,
  detail_rows INTEGER NOT NULL DEFAULT 0,
  parse_error_rows INTEGER NOT NULL DEFAULT 0,
  declared_total_minor INTEGER,
  parsed_total_minor INTEGER,
  amount_complete INTEGER NOT NULL DEFAULT 1,
  file_path TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'CONFIRMED'
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL,
  title TEXT NOT NULL,
  carrier_id TEXT NOT NULL,
  organization_ref TEXT,
  currency TEXT NOT NULL DEFAULT 'CNY',
  amount_basis TEXT NOT NULL,
  period_from TEXT NOT NULL,
  period_to TEXT NOT NULL,
  history_coverage_from TEXT,
  history_coverage_to TEXT,
  status TEXT NOT NULL DEFAULT 'DRAFT',
  case_revision INTEGER NOT NULL DEFAULT 1,
  frozen_run_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
""" + ASSET_TABLE.format(table="assets") + """
CREATE TABLE IF NOT EXISTS source_rows (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  asset_id TEXT NOT NULL,
  case_id TEXT NOT NULL,
  sheet TEXT,
  sheet_index INTEGER,
  row_number INTEGER NOT NULL,
  kind TEXT NOT NULL,
  payload TEXT NOT NULL,
  normalized_payload TEXT,
  original_cells TEXT,
  parse_status TEXT NOT NULL,
  parse_error TEXT,
  UNIQUE (asset_id, sheet, row_number)
);
CREATE TABLE IF NOT EXISTS mapping_versions (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL,
  case_id TEXT NOT NULL,
  mapping_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  kind TEXT NOT NULL,
  structure_digest TEXT NOT NULL,
  fields TEXT NOT NULL,
  header TEXT,
  amount_units TEXT,
  configuration_digest TEXT,
  confirmed INTEGER NOT NULL DEFAULT 0,
  confirmation_ref TEXT,
  created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'DRAFT'
);
CREATE TABLE IF NOT EXISTS trips (
  case_id TEXT NOT NULL,
  trip_id TEXT NOT NULL,
  carrier_id TEXT NOT NULL,
  route_id TEXT NOT NULL,
  vehicle_class TEXT NOT NULL,
  service_leg_id TEXT NOT NULL,
  departed_at TEXT NOT NULL,
  execution_status TEXT NOT NULL,
  order_ids TEXT NOT NULL DEFAULT '[]',
  asset_id TEXT NOT NULL,
  row_number INTEGER NOT NULL,
  PRIMARY KEY (case_id, trip_id)
);
CREATE TABLE IF NOT EXISTS bill_lines (
  case_id TEXT NOT NULL,
  line_id TEXT NOT NULL,
  carrier_id TEXT NOT NULL,
  trip_ref TEXT,
  service_leg_id TEXT,
  charge_code TEXT NOT NULL,
  occurrence_id TEXT NOT NULL,
  amount_minor INTEGER NOT NULL,
  currency TEXT NOT NULL,
  amount_basis TEXT NOT NULL,
  reversal_of TEXT,
  asset_id TEXT NOT NULL,
  row_number INTEGER NOT NULL,
  consumption_run TEXT,
  consumption_group TEXT,
  PRIMARY KEY (case_id, line_id)
);
CREATE TABLE IF NOT EXISTS evidence_links (
  id TEXT PRIMARY KEY,
  case_id TEXT NOT NULL,
  kind TEXT NOT NULL,           -- POD / WAIT / RECEIPT
  trip_id TEXT NOT NULL,
  occurrence_id TEXT,
  state TEXT NOT NULL,          -- VERIFIED / MISSING / CONFLICT / UNPROVIDED
  content_digest TEXT,
  amount_minor INTEGER,
  currency TEXT,
  amount_basis TEXT,
  elapsed_seconds INTEGER,
  file_ref TEXT,
  reviewer_ref TEXT,
  asset_id TEXT,
  row_number INTEGER,
  source_ref TEXT,
  note TEXT
);
CREATE TABLE IF NOT EXISTS rate_rules (
  id TEXT NOT NULL,
  workspace_id TEXT NOT NULL,
  case_id TEXT NOT NULL,
  rule_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  carrier_id TEXT NOT NULL,
  route_id TEXT NOT NULL,
  vehicle_class TEXT NOT NULL,
  charge_code TEXT NOT NULL,
  currency TEXT NOT NULL,
  amount_basis TEXT NOT NULL,
  effective_from TEXT NOT NULL,
  effective_to TEXT NOT NULL,
  formula TEXT NOT NULL,
  rate_minor INTEGER NOT NULL,
  free_seconds INTEGER NOT NULL DEFAULT 0,
  block_seconds INTEGER NOT NULL DEFAULT 1,
  cap_minor INTEGER,
  confirmed INTEGER NOT NULL DEFAULT 0,
  confirmation_ref TEXT,
  source_refs TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'DRAFT',
  PRIMARY KEY (case_id, rule_id, version)
);
CREATE TABLE IF NOT EXISTS match_assignments (
  case_id TEXT NOT NULL,
  bill_line_id TEXT NOT NULL,
  trip_id TEXT,
  occurrence_id TEXT,
  method TEXT NOT NULL,          -- P1 / P2 / P3 / MANUAL / NONE
  state TEXT NOT NULL,
  decided_by TEXT,
  decided_at TEXT,
  candidates TEXT NOT NULL DEFAULT '[]',
  version INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (case_id, bill_line_id, occurrence_id)
);
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  case_id TEXT NOT NULL,
  workspace_id TEXT NOT NULL,
  case_revision INTEGER NOT NULL,
  rule_bundle_digest TEXT NOT NULL,
  mapping_digest TEXT NOT NULL,
  matching_digest TEXT NOT NULL,
  input_digest TEXT NOT NULL,
  engine_version TEXT NOT NULL,
  source_ids TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  status TEXT NOT NULL,
  bill_line_count INTEGER NOT NULL DEFAULT 0,
  comparable_line_count INTEGER NOT NULL DEFAULT 0,
  unresolved_line_count INTEGER NOT NULL DEFAULT 0,
  out_of_scope_line_count INTEGER NOT NULL DEFAULT 0,
  source_signed_total_minor INTEGER NOT NULL DEFAULT 0,
  comparable_billed_minor INTEGER NOT NULL DEFAULT 0,
  unresolved_billed_minor INTEGER NOT NULL DEFAULT 0,
  out_of_scope_billed_minor INTEGER NOT NULL DEFAULT 0,
  amount_complete INTEGER NOT NULL DEFAULT 1,
  history_coverage_note TEXT,
  supersedes_run_id TEXT,
  summary TEXT
);
CREATE TABLE IF NOT EXISTS run_rule_snapshots (
  run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
  rules TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS charge_groups (
  run_id TEXT NOT NULL,
  group_id TEXT NOT NULL,
  workspace_id TEXT NOT NULL,
  carrier_id TEXT NOT NULL,
  trip_id TEXT,
  service_leg_id TEXT,
  charge_code TEXT NOT NULL,
  occurrence_id TEXT NOT NULL,
  currency TEXT NOT NULL,
  amount_basis TEXT NOT NULL,
  service_time TEXT,
  route_id TEXT,
  vehicle_class TEXT,
  match_state TEXT NOT NULL,
  trip_status TEXT,
  pod_state TEXT NOT NULL,
  billed_minor INTEGER NOT NULL,
  line_ids TEXT NOT NULL,
  event TEXT NOT NULL DEFAULT '{}',
  rules TEXT NOT NULL DEFAULT '[]',
  PRIMARY KEY (run_id, group_id)
);
CREATE TABLE IF NOT EXISTS results (
  run_id TEXT NOT NULL,
  group_id TEXT NOT NULL,
  comparison_status TEXT NOT NULL,
  evidence_status TEXT NOT NULL,
  billed_minor INTEGER NOT NULL,
  expected_minor INTEGER,
  delta_minor INTEGER,
  rule_ref TEXT,
  issues TEXT NOT NULL,
  trace TEXT NOT NULL,
  source_refs TEXT NOT NULL,
  result_digest TEXT NOT NULL,
  PRIMARY KEY (run_id, group_id)
);
CREATE TABLE IF NOT EXISTS issues (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  group_id TEXT NOT NULL,
  code TEXT NOT NULL,
  severity TEXT NOT NULL DEFAULT 'normal',
  message TEXT NOT NULL,
  evidence TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS review_decisions (
  decision_id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL,
  case_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  group_id TEXT NOT NULL,
  result_digest TEXT NOT NULL,
  actor_id TEXT NOT NULL,
  decision TEXT NOT NULL,
  reason TEXT NOT NULL,
  source_refs TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'ACTIVE',
  confirmed_at TEXT NOT NULL,
  confirmation_ref TEXT NOT NULL,
  attachments TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  case_id TEXT NOT NULL,
  workspace_id TEXT NOT NULL,
  operation TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'QUEUED',
  idempotency_key TEXT,
  request_digest TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}',
  result TEXT,
  error TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT
);
CREATE TABLE IF NOT EXISTS exports (
  export_id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL,
  case_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  input_digest TEXT NOT NULL,
  projection TEXT NOT NULL,
  purpose TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'PREPARED',
  actor_id TEXT NOT NULL,
  confirmation_ref TEXT,
  unresolved_group_count INTEGER NOT NULL DEFAULT 0,
  coverage_note TEXT,
  artifacts TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL,
  actor_id TEXT NOT NULL,
  event TEXT NOT NULL,
  trace_id TEXT,
  case_id TEXT,
  run_id TEXT,
  detail TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
  workspace_id TEXT NOT NULL,
  operation TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  request_digest TEXT NOT NULL,
  response_ref TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (workspace_id, operation, idempotency_key)
);
CREATE TABLE IF NOT EXISTS confirmation_requests (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,            -- mapping / rule_bundle / match / review / freeze / export
  workspace_id TEXT NOT NULL,
  case_id TEXT NOT NULL,
  object_digest TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'PENDING',
  actor_id TEXT,
  nonce TEXT NOT NULL,
  confirmed_at TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assets_case ON assets(case_id);
CREATE INDEX IF NOT EXISTS idx_assets_source ON assets(case_id, kind, sha256);
CREATE INDEX IF NOT EXISTS idx_source_rows_asset ON source_rows(asset_id);
CREATE INDEX IF NOT EXISTS idx_bill_lines_case ON bill_lines(case_id);
CREATE INDEX IF NOT EXISTS idx_groups_run ON charge_groups(run_id);
CREATE INDEX IF NOT EXISTS idx_results_run ON results(run_id);
CREATE INDEX IF NOT EXISTS idx_issues_run ON issues(run_id);
CREATE INDEX IF NOT EXISTS idx_decisions_case ON review_decisions(case_id);
CREATE INDEX IF NOT EXISTS idx_jobs_case ON jobs(case_id);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.migrate()

    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    @contextmanager
    def write(self):
        with self.conn as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def try_case_run_lock(self, case_id: str, timeout: float = 0) -> sqlite3.Connection | None:
        # A separate SQLite lock is held from submission to completion without
        # holding the workspace write lock. The OS releases it on process exit.
        lock_dir = Path(self.path).parent / "run-locks"
        lock_dir.mkdir(exist_ok=True)
        key = hashlib.sha256(case_id.encode()).hexdigest()
        conn = sqlite3.connect(lock_dir / f"{key}.db", timeout=timeout, check_same_thread=False)
        try:
            conn.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            conn.close()
            if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                return None
            raise
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            del self._local.conn

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def migrate(self) -> None:
        """Add missing structures without rewriting historical rows."""
        self.conn.executescript(SCHEMA)
        additions = {
            "cases": {"organization_ref": "TEXT"},
            "assets": {"import_configuration": "TEXT"},
            "source_rows": {"sheet_index": "INTEGER", "normalized_payload": "TEXT",
                            "original_cells": "TEXT"},
            "mapping_versions": {"header": "TEXT", "amount_units": "TEXT",
                                 "configuration_digest": "TEXT"},
            "evidence_links": {"source_ref": "TEXT"},
        }
        if not self._legacy_asset_uniqueness(self.conn) and all(
                columns.keys() <= set(self._table_columns(self.conn, table))
                for table, columns in additions.items()):
            return
        with self.write() as conn:
            if self._legacy_asset_uniqueness(conn):
                self._migrate_asset_selections(conn)
            for table, columns in additions.items():
                current = self._table_columns(conn, table)
                for column, type_name in columns.items():
                    if column not in current:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {type_name}")

    @staticmethod
    def _table_columns(conn, table: str) -> list[str]:
        return [row["name"] for row in conn.execute(f"PRAGMA table_info({table})")]

    @staticmethod
    def _legacy_asset_uniqueness(conn) -> bool:
        for index in conn.execute("PRAGMA index_list(assets)"):
            if index["origin"] == "u":
                columns = [row["name"] for row in conn.execute(
                    "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index["name"],))]
                if columns == ["case_id", "kind", "sha256"]:
                    return True
        return False

    def _migrate_asset_selections(self, conn) -> None:
        """Allow non-overlapping sheets to use the same original file hash."""
        objects = [row["sql"] for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name='assets'"
            " AND type IN ('index', 'trigger') AND sql IS NOT NULL")]
        conn.execute(ASSET_TABLE.format(table="assets_sheet_selection"))
        new_columns = self._table_columns(conn, "assets_sheet_selection")
        shared = ", ".join(name for name in self._table_columns(conn, "assets") if name in new_columns)
        conn.execute(f"INSERT INTO assets_sheet_selection ({shared}) SELECT {shared} FROM assets")
        conn.execute("DROP TABLE assets")
        conn.execute("ALTER TABLE assets_sheet_selection RENAME TO assets")
        for statement in objects:
            conn.execute(statement)
