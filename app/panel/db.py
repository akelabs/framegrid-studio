"""SQLite persistence layer: sessions, usage_snapshots, ledger, events, meta,
power jobs, production tasks, QC reviews, media assets, and 2D node canvases.

- Single connection guarded by a re-entrant thread lock (safe across async FastAPI
  routes, background polling, independent timers, and subprocess worker threads).
- Timestamps use ISO 8601 with explicit timezone offset (second precision).
- Ledger distinguishes origin='seed' (seed file import) from origin='panel'
  (measured panel stop entries); re-importing seed rows never overwrites panel rows.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    accelerator TEXT,
    endpoint TEXT,
    orphan INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    ended_at TEXT,
    verified_gone INTEGER NOT NULL DEFAULT 0,
    verified_zero INTEGER NOT NULL DEFAULT 0,
    missing_streak INTEGER NOT NULL DEFAULT 0,
    source TEXT,
    shape TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_open ON sessions(ended_at);

CREATE TABLE IF NOT EXISTS usage_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    measured_at TEXT NOT NULL,
    balance_ccu REAL,
    reported_rate_ccu_per_hour REAL,
    assignments INTEGER,
    source TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger (
    id TEXT PRIMARY KEY,
    date TEXT,
    project TEXT,
    machine TEXT,
    session TEXT,
    ccu REAL,
    ccu_is_estimate INTEGER,
    usable_clips INTEGER,
    reruns INTEGER,
    unit_ccu_per_clip REAL,
    note TEXT,
    source TEXT,
    origin TEXT NOT NULL DEFAULT 'seed',
    raw TEXT,
    seq INTEGER,
    count_in_total INTEGER,
    executor TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    data TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS managed_sessions (
    session_name TEXT PRIMARY KEY,
    accelerator TEXT NOT NULL,
    endpoint TEXT,
    max_minutes REAL NOT NULL,
    watchdog INTEGER NOT NULL DEFAULT 1,
    bootstrap_comfy INTEGER NOT NULL DEFAULT 0,
    bootstrap_mode TEXT NOT NULL DEFAULT 'none',
    run_approved_tasks INTEGER NOT NULL DEFAULT 0,
    pre_balance_ccu REAL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    deadline_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'opening',
    recovered INTEGER NOT NULL DEFAULT 0,
    recovered_at TEXT,
    power_job_id TEXT,
    had_external_overlap INTEGER NOT NULL DEFAULT 0,
    overlap_group_id TEXT,
    sessions_config_path TEXT,
    project_title TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS panel_known_orphans (
    endpoint TEXT PRIMARY KEY,
    power_job_id TEXT,
    accelerator TEXT,
    pre_balance_ccu REAL,
    first_seen TEXT NOT NULL,
    unassigned_at TEXT
);

CREATE TABLE IF NOT EXISTS power_jobs (
    job_id TEXT PRIMARY KEY,
    session_name TEXT NOT NULL,
    status TEXT NOT NULL,
    phase TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    data TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shutdown_jobs (
    job_id TEXT PRIMARY KEY,
    session_name TEXT,
    endpoint TEXT,
    overall_status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    data TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS post_stop_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shutdown_job_id TEXT,
    session_name TEXT,
    endpoint TEXT,
    accelerator TEXT,
    project TEXT,
    started_at TEXT,
    stopped_at TEXT,
    verified_zero_at TEXT NOT NULL,
    due_at TEXT NOT NULL,
    wait_sec REAL NOT NULL,
    baseline_balance_ccu REAL,
    settled_balance_ccu REAL,
    delta_ccu REAL,
    ccu_is_estimate INTEGER,
    ledger_id TEXT,
    overlap_group_id TEXT,
    external_overlap INTEGER NOT NULL DEFAULT 0,
    force_estimate INTEGER NOT NULL DEFAULT 0,
    lag_pending INTEGER NOT NULL DEFAULT 0,
    lag_recheck_due_at TEXT,
    lag_settled_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    created_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    project_id TEXT,
    source_type TEXT NOT NULL,
    source_path TEXT,
    config_path TEXT NOT NULL,
    assets_dir TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    queue_order INTEGER NOT NULL DEFAULT 0,
    profile TEXT NOT NULL DEFAULT 'speed',
    shots_selection TEXT NOT NULL DEFAULT 'ALL',
    max_minutes REAL NOT NULL DEFAULT 90,
    config_sha256 TEXT,
    self_check_json TEXT,
    self_check_passed INTEGER NOT NULL DEFAULT 0,
    self_check_at TEXT,
    approval_json TEXT,
    last_run_id TEXT,
    completed_shots_json TEXT,
    drive_folder_id TEXT DEFAULT '',
    drive_folder_name TEXT DEFAULT '',
    drive_folder_year TEXT DEFAULT '',
    drive_folder_confirmed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status_order ON tasks(status, queue_order, created_at);

CREATE TABLE IF NOT EXISTS media_assets (
    asset_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    role_key TEXT DEFAULT '',
    filename TEXT NOT NULL DEFAULT '',
    local_path TEXT DEFAULT '',
    file_bytes INTEGER DEFAULT 0,
    local_sha256 TEXT DEFAULT '',
    local_md5 TEXT DEFAULT '',
    mime_type TEXT DEFAULT '',
    media_meta_json TEXT,
    spec_ok INTEGER,
    spec_level TEXT DEFAULT '',
    spec_issues_json TEXT,
    drive_folder_id TEXT DEFAULT '',
    drive_subfolder_path TEXT DEFAULT '',
    drive_file_id TEXT DEFAULT '',
    drive_web_url TEXT DEFAULT '',
    remote_sha256 TEXT DEFAULT '',
    remote_md5 TEXT DEFAULT '',
    remote_size INTEGER,
    checksum_algo TEXT DEFAULT '',
    sync_status TEXT NOT NULL DEFAULT 'local_only',
    short_alias TEXT DEFAULT '',
    asset_usage_role TEXT DEFAULT '',
    version_group_id TEXT DEFAULT '',
    version_num INTEGER NOT NULL DEFAULT 1,
    is_starred INTEGER NOT NULL DEFAULT 0,
    parent_asset_ids_json TEXT,
    gen_meta_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    verified_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_media_assets_task ON media_assets(task_id, category);

CREATE TABLE IF NOT EXISTS drive_sync_jobs (
    job_id TEXT PRIMARY KEY,
    batch_group_id TEXT DEFAULT '',
    asset_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL DEFAULT 'upload',
    status TEXT NOT NULL DEFAULT 'queued',
    local_path TEXT DEFAULT '',
    target_folder_id TEXT DEFAULT '',
    target_subfolder_path TEXT DEFAULT '',
    target_filename TEXT DEFAULT '',
    total_bytes INTEGER DEFAULT 0,
    uploaded_bytes INTEGER DEFAULT 0,
    chunk_size INTEGER DEFAULT 8388608,
    resumable_session_uri TEXT,
    local_sha256 TEXT DEFAULT '',
    local_md5 TEXT DEFAULT '',
    drive_file_id TEXT DEFAULT '',
    remote_sha256 TEXT DEFAULT '',
    remote_md5 TEXT DEFAULT '',
    remote_size INTEGER,
    checksum_algo TEXT DEFAULT '',
    error_message TEXT DEFAULT '',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_drive_sync_jobs_task ON drive_sync_jobs(task_id, status);

CREATE TABLE IF NOT EXISTS task_runs (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    phase TEXT,
    session_name TEXT,
    sessions_config_path TEXT,
    ccu_cap REAL,
    max_minutes REAL,
    pre_balance_ccu REAL,
    est_used_ccu REAL,
    actual_ccu REAL,
    actual_ccu_is_estimate INTEGER NOT NULL DEFAULT 0,
    is_takeover INTEGER NOT NULL DEFAULT 0,
    shot_reroll_id TEXT,
    shots_requested_json TEXT,
    completed_shots_json TEXT,
    current_shot_id TEXT,
    qc_summary_json TEXT,
    pause_after_shot INTEGER NOT NULL DEFAULT 0,
    abort_requested INTEGER NOT NULL DEFAULT 0,
    output_dir TEXT,
    summary_path TEXT,
    preview_mp4_path TEXT,
    final_mp4_path TEXT,
    log_path TEXT,
    log_tail_json TEXT,
    error TEXT,
    post_stop_check_id INTEGER,
    data_json TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_runs_task ON task_runs(task_id, started_at);

CREATE TABLE IF NOT EXISTS shot_reviews (
    task_id TEXT NOT NULL,
    shot_id TEXT NOT NULL,
    selected_shot_run_id TEXT,
    lip_sync INTEGER DEFAULT 0,
    tone_emotion INTEGER DEFAULT 0,
    motion_feel INTEGER DEFAULT 0,
    finalized INTEGER DEFAULT 0,
    finalized_at TEXT,
    pruned_run_ids_json TEXT,
    updated_at TEXT,
    PRIMARY KEY (task_id, shot_id)
);

CREATE TABLE IF NOT EXISTS shot_rerolls (
    reroll_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    shot_id TEXT NOT NULL,
    reason_type TEXT,
    defect_class TEXT,
    fix_note TEXT,
    old_seed INTEGER,
    new_seed INTEGER,
    run_id TEXT,
    status TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_shot_rerolls_task_shot ON shot_rerolls(task_id, shot_id, created_at);

CREATE TABLE IF NOT EXISTS task_deliveries (
    delivery_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    preview_mp4_path TEXT,
    preview_sha256 TEXT,
    final_9x16_mp4_path TEXT,
    final_9x16_sha256 TEXT,
    contact_sheet_path TEXT,
    bt709_verified INTEGER DEFAULT 0,
    ffprobe_summary_json TEXT,
    shot_ids_json TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_task_deliveries_task ON task_deliveries(task_id, created_at);

CREATE TABLE IF NOT EXISTS subjects (
    subject_id TEXT PRIMARY KEY,
    short_name TEXT NOT NULL UNIQUE,
    subject_type TEXT NOT NULL DEFAULT 'person',
    anchor_asset_ids_json TEXT,
    default_voice_asset_id TEXT DEFAULT '',
    identity_desc_en TEXT DEFAULT '',
    retention_rule_en TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS image_batches (
    batch_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL DEFAULT 'studio_workspace',
    canvas_id TEXT DEFAULT '',
    canvas_node_id TEXT DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    encoder_profile TEXT NOT NULL DEFAULT 'shared_heretic_nvfp4',
    status TEXT NOT NULL DEFAULT 'pending_approval',
    phase TEXT DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'mock',
    session_name TEXT DEFAULT '',
    sessions_config_path TEXT DEFAULT '',
    is_takeover INTEGER NOT NULL DEFAULT 0,
    max_minutes REAL NOT NULL DEFAULT 30,
    ccu_cap REAL,
    pre_balance_ccu REAL,
    est_minutes REAL DEFAULT 0,
    est_ccu REAL DEFAULT 0,
    actual_ccu REAL,
    actual_ccu_is_estimate INTEGER NOT NULL DEFAULT 1,
    items_json TEXT NOT NULL DEFAULT '[]',
    outputs_json TEXT NOT NULL DEFAULT '[]',
    approval_json TEXT,
    vram_peak_mib REAL,
    post_stop_check_id INTEGER,
    error TEXT DEFAULT '',
    log_path TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_image_batches_task ON image_batches(task_id, created_at);

CREATE TABLE IF NOT EXISTS canvases (
    canvas_id TEXT PRIMARY KEY,
    task_id TEXT DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    viewport_json TEXT NOT NULL DEFAULT '{}',
    nodes_json TEXT NOT NULL DEFAULT '[]',
    edges_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_canvases_task ON canvases(task_id, updated_at);
"""


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


class DB:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        with self._lock:
            self.conn.executescript(SCHEMA)
            # Idempotently migrate legacy schema columns
            lcols = {r[1] for r in self.conn.execute("PRAGMA table_info(ledger)").fetchall()}
            if "count_in_total" not in lcols:
                self.conn.execute("ALTER TABLE ledger ADD COLUMN count_in_total INTEGER")
            if "executor" not in lcols:
                self.conn.execute("ALTER TABLE ledger ADD COLUMN executor TEXT")

            scols = {r[1] for r in self.conn.execute("PRAGMA table_info(sessions)").fetchall()}
            if "shape" not in scols:
                self.conn.execute("ALTER TABLE sessions ADD COLUMN shape TEXT")
            if "verified_zero" not in scols:
                self.conn.execute("ALTER TABLE sessions ADD COLUMN verified_zero INTEGER NOT NULL DEFAULT 0")
                self.conn.execute("UPDATE sessions SET verified_zero = verified_gone")
            if "missing_streak" not in scols:
                self.conn.execute("ALTER TABLE sessions ADD COLUMN missing_streak INTEGER NOT NULL DEFAULT 0")

            mcols = {r[1] for r in self.conn.execute("PRAGMA table_info(managed_sessions)").fetchall()}
            if "ended_at" not in mcols:
                self.conn.execute("ALTER TABLE managed_sessions ADD COLUMN ended_at TEXT")
            if "had_external_overlap" not in mcols:
                self.conn.execute(
                    "ALTER TABLE managed_sessions ADD COLUMN had_external_overlap INTEGER NOT NULL DEFAULT 0"
                )
            if "overlap_group_id" not in mcols:
                self.conn.execute("ALTER TABLE managed_sessions ADD COLUMN overlap_group_id TEXT")
            if "sessions_config_path" not in mcols:
                self.conn.execute("ALTER TABLE managed_sessions ADD COLUMN sessions_config_path TEXT")
            if "project_title" not in mcols:
                self.conn.execute("ALTER TABLE managed_sessions ADD COLUMN project_title TEXT")
            if "bootstrap_mode" not in mcols:
                self.conn.execute("ALTER TABLE managed_sessions ADD COLUMN bootstrap_mode TEXT NOT NULL DEFAULT 'none'")
                self.conn.execute("UPDATE managed_sessions SET bootstrap_mode='video' WHERE bootstrap_comfy=1")

            ocols = {r[1] for r in self.conn.execute("PRAGMA table_info(panel_known_orphans)").fetchall()}
            if "pre_balance_ccu" not in ocols:
                self.conn.execute("ALTER TABLE panel_known_orphans ADD COLUMN pre_balance_ccu REAL")

            pcols = {r[1] for r in self.conn.execute("PRAGMA table_info(post_stop_checks)").fetchall()}
            if "project" not in pcols:
                self.conn.execute("ALTER TABLE post_stop_checks ADD COLUMN project TEXT")
            if "overlap_group_id" not in pcols:
                self.conn.execute("ALTER TABLE post_stop_checks ADD COLUMN overlap_group_id TEXT")
            if "external_overlap" not in pcols:
                self.conn.execute("ALTER TABLE post_stop_checks ADD COLUMN external_overlap INTEGER NOT NULL DEFAULT 0")
            if "force_estimate" not in pcols:
                self.conn.execute("ALTER TABLE post_stop_checks ADD COLUMN force_estimate INTEGER NOT NULL DEFAULT 0")
            if "lag_pending" not in pcols:
                self.conn.execute("ALTER TABLE post_stop_checks ADD COLUMN lag_pending INTEGER NOT NULL DEFAULT 0")
            if "lag_recheck_due_at" not in pcols:
                self.conn.execute("ALTER TABLE post_stop_checks ADD COLUMN lag_recheck_due_at TEXT")
            if "lag_settled_at" not in pcols:
                self.conn.execute("ALTER TABLE post_stop_checks ADD COLUMN lag_settled_at TEXT")

            trcols = {r[1] for r in self.conn.execute("PRAGMA table_info(task_runs)").fetchall()}
            if "actual_ccu_is_estimate" not in trcols:
                self.conn.execute(
                    "ALTER TABLE task_runs ADD COLUMN actual_ccu_is_estimate INTEGER NOT NULL DEFAULT 0"
                )
            if "is_takeover" not in trcols:
                self.conn.execute("ALTER TABLE task_runs ADD COLUMN is_takeover INTEGER NOT NULL DEFAULT 0")
            if "shot_reroll_id" not in trcols:
                self.conn.execute("ALTER TABLE task_runs ADD COLUMN shot_reroll_id TEXT")

            tcols = {r[1] for r in self.conn.execute("PRAGMA table_info(tasks)").fetchall()}
            if "drive_folder_id" not in tcols:
                self.conn.execute("ALTER TABLE tasks ADD COLUMN drive_folder_id TEXT DEFAULT ''")
            if "drive_folder_name" not in tcols:
                self.conn.execute("ALTER TABLE tasks ADD COLUMN drive_folder_name TEXT DEFAULT ''")
            if "drive_folder_year" not in tcols:
                self.conn.execute("ALTER TABLE tasks ADD COLUMN drive_folder_year TEXT DEFAULT ''")
            if "drive_folder_confirmed" not in tcols:
                self.conn.execute(
                    "ALTER TABLE tasks ADD COLUMN drive_folder_confirmed INTEGER NOT NULL DEFAULT 0"
                )

            macols = {r[1] for r in self.conn.execute("PRAGMA table_info(media_assets)").fetchall()}
            if "short_alias" not in macols:
                self.conn.execute("ALTER TABLE media_assets ADD COLUMN short_alias TEXT DEFAULT ''")
            if "asset_usage_role" not in macols:
                self.conn.execute("ALTER TABLE media_assets ADD COLUMN asset_usage_role TEXT DEFAULT ''")
            if "version_group_id" not in macols:
                self.conn.execute("ALTER TABLE media_assets ADD COLUMN version_group_id TEXT DEFAULT ''")
            if "version_num" not in macols:
                self.conn.execute("ALTER TABLE media_assets ADD COLUMN version_num INTEGER NOT NULL DEFAULT 1")
            if "is_starred" not in macols:
                self.conn.execute("ALTER TABLE media_assets ADD COLUMN is_starred INTEGER NOT NULL DEFAULT 0")
            if "parent_asset_ids_json" not in macols:
                self.conn.execute("ALTER TABLE media_assets ADD COLUMN parent_asset_ids_json TEXT")
            if "gen_meta_json" not in macols:
                self.conn.execute("ALTER TABLE media_assets ADD COLUMN gen_meta_json TEXT")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_assets_vgroup ON media_assets(version_group_id, version_num)"
            )

            self.conn.commit()
        self.reconcile_completed_post_stop_backfills()

    def ensure_open(self):
        with self._lock:
            if self._closed:
                self.conn = sqlite3.connect(self.path, check_same_thread=False)
                self.conn.row_factory = sqlite3.Row
                self._closed = False

    def close(self):
        with self._lock:
            if not self._closed:
                self.conn.close()
                self._closed = True

    # ------------------------------------------------ General
    def _exec(self, sql: str, args=()):
        with self._lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur

    def _all(self, sql: str, args=()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def _one(self, sql: str, args=()) -> dict | None:
        with self._lock:
            r = self.conn.execute(sql, args).fetchone()
            return dict(r) if r else None

    def get_meta(self, key: str) -> str | None:
        r = self._one("SELECT value FROM meta WHERE key=?", (key,))
        return r["value"] if r else None

    def set_meta(self, key: str, value: str | None):
        self._exec(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    # ------------------------------------------------ Events (Timeline)
    def add_event(self, kind: str, text: str, data: dict | None = None, ts: str | None = None) -> dict:
        ts = ts or now_iso()
        self._exec(
            "INSERT INTO events(ts,kind,text,data) VALUES(?,?,?,?)",
            (ts, kind, text, json.dumps(data, ensure_ascii=False) if data else None),
        )
        return {"ts": ts, "kind": kind, "text": text}

    def events(self, limit: int = 50) -> list[dict]:
        return self._all("SELECT ts, kind, text FROM events ORDER BY id DESC LIMIT ?", (limit,))

    def last_event_ts(self, kinds: tuple[str, ...]) -> str | None:
        q = "SELECT ts FROM events WHERE kind IN (%s) ORDER BY id DESC LIMIT 1" % ",".join("?" * len(kinds))
        r = self._one(q, kinds)
        return r["ts"] if r else None

    # ------------------------------------------------ Observed Sessions (sessions)
    def open_sessions(self) -> list[dict]:
        return self._all("SELECT * FROM sessions WHERE ended_at IS NULL ORDER BY id")

    def insert_session(
        self,
        name: str | None,
        accelerator: str,
        endpoint: str | None,
        orphan: bool,
        source: str,
        ts: str,
        shape: str | None = None,
    ) -> int:
        cur = self._exec(
            """INSERT INTO sessions(name,accelerator,endpoint,orphan,first_seen,last_seen,source,shape,missing_streak,verified_gone,verified_zero)
               VALUES(?,?,?,?,?,?,?,?,0,0,0)""",
            (name, accelerator, endpoint, 1 if orphan else 0, ts, ts, source, shape),
        )
        return cur.lastrowid

    def touch_session(
        self,
        sid: int,
        ts: str,
        name: str | None,
        accelerator: str,
        orphan: bool,
        shape: str | None = None,
        endpoint: str | None = None,
    ):
        self._exec(
            """UPDATE sessions
               SET last_seen=?, name=?, accelerator=?, orphan=?,
                   shape=COALESCE(?, shape), endpoint=COALESCE(?, endpoint), missing_streak=0
               WHERE id=?""",
            (ts, name, accelerator, 1 if orphan else 0, shape, endpoint, sid),
        )

    def increment_missing_streak(self, sid: int) -> int:
        with self._lock:
            self.conn.execute("UPDATE sessions SET missing_streak = missing_streak + 1 WHERE id=?", (sid,))
            self.conn.commit()
            row = self.conn.execute("SELECT missing_streak FROM sessions WHERE id=?", (sid,)).fetchone()
            return int(row[0]) if row else 0

    def end_session(
        self,
        sid: int,
        ts: str,
        verified_gone: bool = True,
        verified_zero: bool | None = None,
    ):
        vz = verified_gone if verified_zero is None else verified_zero
        self._exec(
            "UPDATE sessions SET ended_at=?, verified_gone=?, verified_zero=? WHERE id=?",
            (ts, 1 if verified_gone else 0, 1 if vz else 0, sid),
        )

    def session_history(self, limit: int = 100) -> list[dict]:
        return self._all("SELECT * FROM sessions ORDER BY id DESC LIMIT ?", (limit,))

    # ------------------------------------------------ Managed Sessions (managed_sessions)
    def upsert_managed_session(
        self,
        *,
        session_name: str,
        accelerator: str,
        endpoint: str | None,
        max_minutes: float,
        watchdog: bool,
        bootstrap_comfy: bool,
        run_approved_tasks: bool,
        pre_balance_ccu: float | None,
        started_at: str,
        deadline_at: str,
        status: str,
        recovered: bool = False,
        recovered_at: str | None = None,
        power_job_id: str | None = None,
        ended_at: str | None = None,
        had_external_overlap: bool = False,
        overlap_group_id: str | None = None,
        sessions_config_path: str | None = None,
        project_title: str | None = None,
        bootstrap_mode: str | None = None,
    ):
        ts = now_iso()
        eff_boot_mode = str(bootstrap_mode or ("video" if bootstrap_comfy else "none")).strip().lower()
        if eff_boot_mode not in ("none", "image", "video"):
            eff_boot_mode = "video" if bootstrap_comfy else "none"
        self._exec(
            """INSERT INTO managed_sessions(
                   session_name, accelerator, endpoint, max_minutes, watchdog, bootstrap_comfy,
                   bootstrap_mode, run_approved_tasks, pre_balance_ccu, started_at, deadline_at, status,
                   recovered, recovered_at, power_job_id, ended_at, had_external_overlap,
                   overlap_group_id, sessions_config_path, project_title, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(session_name) DO UPDATE SET
                   accelerator=excluded.accelerator,
                   endpoint=COALESCE(excluded.endpoint, managed_sessions.endpoint),
                   max_minutes=excluded.max_minutes,
                   watchdog=excluded.watchdog,
                   bootstrap_comfy=excluded.bootstrap_comfy,
                   bootstrap_mode=excluded.bootstrap_mode,
                   run_approved_tasks=excluded.run_approved_tasks,
                   pre_balance_ccu=COALESCE(excluded.pre_balance_ccu, managed_sessions.pre_balance_ccu),
                   started_at=excluded.started_at,
                   deadline_at=excluded.deadline_at,
                   status=excluded.status,
                   recovered=excluded.recovered,
                   recovered_at=COALESCE(excluded.recovered_at, managed_sessions.recovered_at),
                   power_job_id=COALESCE(excluded.power_job_id, managed_sessions.power_job_id),
                   ended_at=COALESCE(excluded.ended_at, managed_sessions.ended_at),
                   had_external_overlap=MAX(managed_sessions.had_external_overlap, excluded.had_external_overlap),
                   overlap_group_id=COALESCE(excluded.overlap_group_id, managed_sessions.overlap_group_id),
                   sessions_config_path=COALESCE(excluded.sessions_config_path, managed_sessions.sessions_config_path),
                   project_title=COALESCE(excluded.project_title, managed_sessions.project_title),
                   updated_at=excluded.updated_at
            """,
            (
                session_name,
                accelerator,
                endpoint,
                float(max_minutes),
                1 if watchdog else 0,
                1 if bootstrap_comfy else 0,
                eff_boot_mode,
                1 if run_approved_tasks else 0,
                pre_balance_ccu,
                started_at,
                deadline_at,
                status,
                1 if recovered else 0,
                recovered_at,
                power_job_id,
                ended_at,
                1 if had_external_overlap else 0,
                overlap_group_id,
                sessions_config_path,
                project_title,
                ts,
            ),
        )

    def update_managed_session_fields(self, session_name: str, **fields):
        if not fields:
            return
        if fields.get("status") == "stopped" and "ended_at" not in fields:
            cur = self.get_managed_session(session_name)
            if not cur or not cur.get("ended_at"):
                fields["ended_at"] = now_iso()
        fields["updated_at"] = now_iso()
        cols = []
        vals = []
        for k, v in fields.items():
            cols.append(f"{k}=?")
            if isinstance(v, bool):
                vals.append(1 if v else 0)
            else:
                vals.append(v)
        vals.append(session_name)
        self._exec(f"UPDATE managed_sessions SET {', '.join(cols)} WHERE session_name=?", tuple(vals))

    def get_managed_session(self, session_name: str) -> dict | None:
        return self._one("SELECT * FROM managed_sessions WHERE session_name=?", (session_name,))

    def active_managed_sessions(self) -> list[dict]:
        return self._all(
            "SELECT * FROM managed_sessions WHERE status IN ('opening', 'running', 'stopping') ORDER BY started_at"
        )

    def managed_sessions_by_overlap_group(self, group_id: str) -> list[dict]:
        if not group_id:
            return []
        return self._all(
            "SELECT * FROM managed_sessions WHERE overlap_group_id=? ORDER BY started_at ASC, rowid ASC",
            (group_id,),
        )

    def assign_overlap_group(self, session_names: list[str], group_id: str):
        names = [n for n in session_names if n]
        if not names or not group_id:
            return
        ts = now_iso()
        with self._lock:
            placeholders = ",".join("?" for _ in names)
            self.conn.execute(
                f"UPDATE managed_sessions SET overlap_group_id=?, updated_at=? WHERE session_name IN ({placeholders})",
                (group_id, ts, *names),
            )
            self.conn.commit()

    def mark_active_sessions_external_overlap(self, session_names: list[str] | None = None) -> int:
        ts = now_iso()
        with self._lock:
            if session_names is None:
                cur = self.conn.execute(
                    "UPDATE managed_sessions SET had_external_overlap=1, updated_at=? "
                    "WHERE status IN ('opening', 'running', 'stopping') AND had_external_overlap=0",
                    (ts,),
                )
            else:
                names = [n for n in session_names if n]
                if not names:
                    return 0
                placeholders = ",".join("?" for _ in names)
                cur = self.conn.execute(
                    f"UPDATE managed_sessions SET had_external_overlap=1, updated_at=? "
                    f"WHERE session_name IN ({placeholders}) AND had_external_overlap=0",
                    (ts, *names),
                )
            self.conn.commit()
            return int(cur.rowcount or 0)

    # ------------------------------------------------ Known Late Orphans (panel_known_orphans)
    def register_known_orphan(
        self,
        endpoint: str,
        power_job_id: str | None = None,
        accelerator: str | None = None,
        first_seen: str | None = None,
        pre_balance_ccu: float | None = None,
    ):
        if not endpoint:
            return
        ts = first_seen or now_iso()
        bal = pre_balance_ccu
        if bal is None and power_job_id:
            pj = self.get_power_job(power_job_id)
            if pj is not None:
                bal = pj.get("pre_balance_ccu")
        self._exec(
            """INSERT INTO panel_known_orphans(
                   endpoint, power_job_id, accelerator, pre_balance_ccu, first_seen, unassigned_at
               ) VALUES(?,?,?,?,?,NULL)
               ON CONFLICT(endpoint) DO UPDATE SET
                   power_job_id=COALESCE(excluded.power_job_id, panel_known_orphans.power_job_id),
                   accelerator=COALESCE(excluded.accelerator, panel_known_orphans.accelerator),
                   pre_balance_ccu=COALESCE(excluded.pre_balance_ccu, panel_known_orphans.pre_balance_ccu),
                   unassigned_at=NULL
            """,
            (endpoint, power_job_id, accelerator, bal, ts),
        )

    def get_known_orphan(self, endpoint: str | None) -> dict | None:
        if not endpoint:
            return None
        return self._one("SELECT * FROM panel_known_orphans WHERE endpoint=?", (endpoint,))

    def known_orphans_by_power_job(self, power_job_id: str | None) -> list[dict]:
        if not power_job_id:
            return []
        return self._all("SELECT * FROM panel_known_orphans WHERE power_job_id=?", (power_job_id,))

    def mark_orphan_unassigned(self, endpoint: str, ts: str | None = None):
        self._exec(
            "UPDATE panel_known_orphans SET unassigned_at=? WHERE endpoint=?",
            (ts or now_iso(), endpoint),
        )

    def is_panel_known_orphan(self, endpoint: str | None) -> bool:
        if not endpoint:
            return False
        r = self._one(
            "SELECT endpoint FROM panel_known_orphans WHERE endpoint=? AND unassigned_at IS NULL",
            (endpoint,),
        )
        return r is not None

    def active_known_orphan_endpoints(self) -> set[str]:
        rows = self._all("SELECT endpoint FROM panel_known_orphans WHERE unassigned_at IS NULL")
        return {r["endpoint"] for r in rows if r.get("endpoint")}

    # ------------------------------------------------ Power Jobs & Post-Stop Checks (power_jobs / shutdown_jobs / post_stop_checks)
    def save_power_job(self, job: dict):
        self._exec(
            """INSERT INTO power_jobs(job_id, session_name, status, phase, started_at, finished_at, data)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(job_id) DO UPDATE SET
                   session_name=excluded.session_name,
                   status=excluded.status,
                   phase=excluded.phase,
                   finished_at=excluded.finished_at,
                   data=excluded.data
            """,
            (
                job["job_id"],
                job["session_name"],
                job["status"],
                job["phase"],
                job["started_at"],
                job.get("finished_at"),
                json.dumps(job, ensure_ascii=False),
            ),
        )

    def get_power_job(self, job_id: str | None) -> dict | None:
        if not job_id:
            return None
        r = self._one("SELECT data FROM power_jobs WHERE job_id=?", (job_id,))
        if not r:
            return None
        try:
            return json.loads(r["data"])
        except Exception:
            return None

    def latest_power_job(self) -> dict | None:
        r = self._one("SELECT data FROM power_jobs ORDER BY rowid DESC LIMIT 1")
        if not r:
            return None
        try:
            return json.loads(r["data"])
        except Exception:
            return None

    def running_power_jobs(self) -> list[dict]:
        rows = self._all("SELECT data FROM power_jobs WHERE status='running' ORDER BY rowid ASC")
        out = []
        for r in rows:
            try:
                out.append(json.loads(r["data"]))
            except Exception:
                pass
        return out

    def save_shutdown_job(self, job: dict):
        self._exec(
            """INSERT INTO shutdown_jobs(job_id, session_name, endpoint, overall_status, started_at, completed_at, data)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(job_id) DO UPDATE SET
                   session_name=excluded.session_name,
                   endpoint=excluded.endpoint,
                   overall_status=excluded.overall_status,
                   completed_at=excluded.completed_at,
                   data=excluded.data
            """,
            (
                job["job_id"],
                job.get("session_name"),
                job.get("endpoint"),
                job["overall_status"],
                job["started_at"],
                job.get("completed_at"),
                json.dumps(job, ensure_ascii=False),
            ),
        )

    def get_shutdown_job(self, job_id: str) -> dict | None:
        r = self._one("SELECT data FROM shutdown_jobs WHERE job_id=?", (job_id,))
        if not r:
            return None
        try:
            return json.loads(r["data"])
        except Exception:
            return None

    def latest_shutdown_job(self) -> dict | None:
        r = self._one("SELECT data FROM shutdown_jobs ORDER BY rowid DESC LIMIT 1")
        if not r:
            return None
        try:
            return json.loads(r["data"])
        except Exception:
            return None

    def running_shutdown_jobs(self) -> list[dict]:
        rows = self._all("SELECT data FROM shutdown_jobs WHERE overall_status='running' ORDER BY rowid ASC")
        out = []
        for r in rows:
            try:
                out.append(json.loads(r["data"]))
            except Exception:
                pass
        return out

    def create_post_stop_check(
        self,
        *,
        shutdown_job_id: str | None,
        session_name: str | None,
        endpoint: str | None,
        accelerator: str | None,
        started_at: str | None,
        stopped_at: str | None,
        verified_zero_at: str,
        due_at: str,
        wait_sec: float,
        baseline_balance_ccu: float | None,
        project: str | None = None,
        overlap_group_id: str | None = None,
        external_overlap: bool | None = None,
        force_estimate: bool | None = None,
    ) -> int:
        ms = self.get_managed_session(session_name) if session_name else None
        if ms:
            if external_overlap is None:
                external_overlap = bool(ms.get("had_external_overlap"))
            if overlap_group_id is None:
                overlap_group_id = ms.get("overlap_group_id")
            if project is None:
                project = ms.get("project_title")
            if baseline_balance_ccu is None:
                baseline_balance_ccu = ms.get("pre_balance_ccu")
        ext_flag = bool(external_overlap) if external_overlap is not None else False
        force_est = bool(force_estimate) if force_estimate is not None else bool(ext_flag or baseline_balance_ccu is None)
        cur = self._exec(
            """INSERT INTO post_stop_checks(
                   shutdown_job_id, session_name, endpoint, accelerator, project, started_at, stopped_at,
                   verified_zero_at, due_at, wait_sec, baseline_balance_ccu, overlap_group_id,
                   external_overlap, force_estimate, status, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)""",
            (
                shutdown_job_id,
                session_name,
                endpoint,
                accelerator,
                project,
                started_at,
                stopped_at,
                verified_zero_at,
                due_at,
                float(wait_sec),
                baseline_balance_ccu,
                overlap_group_id,
                1 if ext_flag else 0,
                1 if force_est else 0,
                now_iso(),
            ),
        )
        return cur.lastrowid

    def update_post_stop_check(self, check_id: int, **fields):
        if not fields:
            return
        cols = []
        vals = []
        for k, v in fields.items():
            cols.append(f"{k}=?")
            if isinstance(v, bool):
                vals.append(1 if v else 0)
            else:
                vals.append(v)
        vals.append(check_id)
        self._exec(f"UPDATE post_stop_checks SET {', '.join(cols)} WHERE id=?", tuple(vals))

    def get_post_stop_check(self, check_id: int) -> dict | None:
        return self._one("SELECT * FROM post_stop_checks WHERE id=?", (check_id,))

    def pending_post_stop_checks(self) -> list[dict]:
        return self._all("SELECT * FROM post_stop_checks WHERE status IN ('pending', 'running') ORDER BY id ASC")

    def pending_zero_lag_checks(self) -> list[dict]:
        return self._all(
            "SELECT * FROM post_stop_checks WHERE status='completed' AND COALESCE(lag_pending, 0)=1 ORDER BY id ASC"
        )

    def post_stop_checks_by_overlap_group(self, group_id: str | None) -> list[dict]:
        if not group_id:
            return []
        return self._all("SELECT * FROM post_stop_checks WHERE overlap_group_id=? ORDER BY id ASC", (group_id,))

    def has_post_stop_check_for_session(self, session_name: str | None) -> bool:
        if not session_name:
            return False
        r = self._one("SELECT id FROM post_stop_checks WHERE session_name=? LIMIT 1", (session_name,))
        return r is not None

    def mark_pending_checks_external_overlap(self) -> int:
        with self._lock:
            cur1 = self.conn.execute(
                "UPDATE post_stop_checks SET external_overlap=1, force_estimate=1 "
                "WHERE status IN ('pending', 'running') AND external_overlap=0"
            )
            cur2 = self.conn.execute(
                "UPDATE post_stop_checks SET external_overlap=1 "
                "WHERE status='completed' AND COALESCE(lag_pending, 0)=1 AND external_overlap=0"
            )
            self.conn.commit()
            return int((cur1.rowcount or 0) + (cur2.rowcount or 0))

    def has_ledger_for_session(self, session_name: str | None) -> bool:
        if not session_name:
            return False
        rows = self._all("SELECT session FROM ledger WHERE session IS NOT NULL")
        for r in rows:
            s = (r.get("session") or "").strip()
            if s == session_name:
                return True
            if " + " in s and session_name in [p.strip() for p in s.split("+")]:
                return True
        return False

    # ------------------------------------------------ Production Tasks & Run History (tasks / task_runs)
    _TASK_JSON_COLS = frozenset({"self_check_json", "approval_json", "completed_shots_json"})
    _TASK_UPDATABLE_COLS = frozenset(
        {
            "title",
            "project_id",
            "source_type",
            "source_path",
            "config_path",
            "assets_dir",
            "status",
            "queue_order",
            "profile",
            "shots_selection",
            "max_minutes",
            "config_sha256",
            "self_check_json",
            "self_check_passed",
            "self_check_at",
            "approval_json",
            "last_run_id",
            "completed_shots_json",
            "drive_folder_id",
            "drive_folder_name",
            "drive_folder_year",
            "drive_folder_confirmed",
            "updated_at",
        }
    )
    _TASK_RUN_JSON_COLS = frozenset(
        {"shots_requested_json", "completed_shots_json", "qc_summary_json", "log_tail_json", "data_json"}
    )
    _TASK_RUN_UPDATABLE_COLS = frozenset(
        {
            "task_id",
            "mode",
            "status",
            "phase",
            "session_name",
            "sessions_config_path",
            "ccu_cap",
            "max_minutes",
            "pre_balance_ccu",
            "est_used_ccu",
            "actual_ccu",
            "actual_ccu_is_estimate",
            "is_takeover",
            "shot_reroll_id",
            "shots_requested_json",
            "completed_shots_json",
            "current_shot_id",
            "qc_summary_json",
            "pause_after_shot",
            "abort_requested",
            "output_dir",
            "summary_path",
            "preview_mp4_path",
            "final_mp4_path",
            "log_path",
            "log_tail_json",
            "error",
            "post_stop_check_id",
            "data_json",
            "finished_at",
            "updated_at",
        }
    )

    @staticmethod
    def _encode_json_col(val):
        if val is None or isinstance(val, str):
            return val
        return json.dumps(val, ensure_ascii=False)

    def create_task(self, task: dict) -> dict:
        ts = now_iso()
        task_id = str(task.get("id") or f"T-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}")
        with self._lock:
            qorder = task.get("queue_order")
            if qorder is None:
                row = self.conn.execute("SELECT COALESCE(MAX(queue_order), 0) FROM tasks").fetchone()
                qorder = int(row[0] if row and row[0] is not None else 0) + 1
            self.conn.execute(
                """INSERT INTO tasks(
                       id, title, project_id, source_type, source_path, config_path, assets_dir,
                       status, queue_order, profile, shots_selection, max_minutes, config_sha256,
                       self_check_json, self_check_passed, self_check_at, approval_json,
                       last_run_id, completed_shots_json,
                       drive_folder_id, drive_folder_name, drive_folder_year, drive_folder_confirmed,
                       created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    task_id,
                    str(task.get("title") or "Untitled Task"),
                    task.get("project_id"),
                    str(task.get("source_type") or "config"),
                    task.get("source_path"),
                    str(task.get("config_path") or ""),
                    task.get("assets_dir"),
                    str(task.get("status") or "draft"),
                    int(qorder),
                    str(task.get("profile") or "speed"),
                    str(task.get("shots_selection") or "ALL"),
                    float(task.get("max_minutes") if task.get("max_minutes") is not None else 90.0),
                    task.get("config_sha256"),
                    self._encode_json_col(task.get("self_check_json")),
                    1 if task.get("self_check_passed") else 0,
                    task.get("self_check_at"),
                    self._encode_json_col(task.get("approval_json")),
                    task.get("last_run_id"),
                    self._encode_json_col(task.get("completed_shots_json")),
                    str(task.get("drive_folder_id") or ""),
                    str(task.get("drive_folder_name") or ""),
                    str(task.get("drive_folder_year") or ""),
                    1 if task.get("drive_folder_confirmed") else 0,
                    str(task.get("created_at") or ts),
                    str(task.get("updated_at") or ts),
                ),
            )
            self.conn.commit()
        return self.get_task(task_id) or {}

    def get_task(self, task_id: str | None) -> dict | None:
        if not task_id:
            return None
        return self._one("SELECT * FROM tasks WHERE id=?", (task_id,))

    def list_tasks(
        self,
        status: str | list[str] | tuple[str, ...] | None = None,
        *,
        include_system: bool = False,
    ) -> list[dict]:
        sys_cond = "" if include_system else "id != 'studio_workspace' AND COALESCE(source_type, '') != 'system_workspace'"
        if status is None:
            where_sql = f"WHERE {sys_cond} " if sys_cond else ""
            return self._all(f"SELECT * FROM tasks {where_sql}ORDER BY queue_order ASC, created_at ASC")
        if isinstance(status, (list, tuple, set)):
            statuses = [str(s) for s in status if s is not None]
            if not statuses:
                return []
            placeholders = ",".join("?" for _ in statuses)
            extra = f" AND {sys_cond}" if sys_cond else ""
            return self._all(
                f"SELECT * FROM tasks WHERE status IN ({placeholders}){extra} ORDER BY queue_order ASC, created_at ASC",
                tuple(statuses),
            )
        extra = f" AND {sys_cond}" if sys_cond else ""
        return self._all(
            f"SELECT * FROM tasks WHERE status=?{extra} ORDER BY queue_order ASC, created_at ASC",
            (str(status),),
        )

    def update_task(self, task_id: str, **fields) -> dict | None:
        filtered = {k: v for k, v in fields.items() if k in self._TASK_UPDATABLE_COLS}
        if not filtered:
            return self.get_task(task_id)
        if "updated_at" not in filtered:
            filtered["updated_at"] = now_iso()
        cols = []
        vals = []
        for k, v in filtered.items():
            cols.append(f"{k}=?")
            if k in self._TASK_JSON_COLS:
                vals.append(self._encode_json_col(v))
            elif k == "self_check_passed" or isinstance(v, bool):
                vals.append(1 if v else 0)
            else:
                vals.append(v)
        vals.append(task_id)
        self._exec(f"UPDATE tasks SET {', '.join(cols)} WHERE id=?", tuple(vals))
        return self.get_task(task_id)

    def delete_task(self, task_id: str, delete_runs: bool = True) -> bool:
        if not task_id:
            return False
        with self._lock:
            if delete_runs:
                self.conn.execute("DELETE FROM task_runs WHERE task_id=?", (task_id,))
            self.conn.execute("DELETE FROM shot_reviews WHERE task_id=?", (task_id,))
            self.conn.execute("DELETE FROM shot_rerolls WHERE task_id=?", (task_id,))
            self.conn.execute("DELETE FROM task_deliveries WHERE task_id=?", (task_id,))
            cur = self.conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
            self.conn.commit()
            return bool(cur.rowcount and cur.rowcount > 0)

    def reorder_tasks(self, task_ids: list[str]) -> list[dict]:
        ts = now_iso()
        with self._lock:
            for idx, tid in enumerate(task_ids, start=1):
                self.conn.execute(
                    "UPDATE tasks SET queue_order=?, updated_at=? WHERE id=?",
                    (idx, ts, tid),
                )
            self.conn.commit()
        return self.list_tasks()

    def create_task_run(self, run: dict) -> dict:
        ts = now_iso()
        run_id = str(run.get("id") or f"R-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}")
        with self._lock:
            self.conn.execute(
                """INSERT INTO task_runs(
                       id, task_id, mode, status, phase, session_name, sessions_config_path,
                       ccu_cap, max_minutes, pre_balance_ccu, est_used_ccu, actual_ccu,
                       actual_ccu_is_estimate, is_takeover, shot_reroll_id,
                       shots_requested_json, completed_shots_json, current_shot_id, qc_summary_json,
                       pause_after_shot, abort_requested, output_dir, summary_path,
                       preview_mp4_path, final_mp4_path, log_path, log_tail_json, error,
                       post_stop_check_id, data_json, started_at, finished_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id,
                    str(run.get("task_id") or ""),
                    str(run.get("mode") or "mock"),
                    str(run.get("status") or "queued"),
                    run.get("phase"),
                    run.get("session_name"),
                    run.get("sessions_config_path"),
                    run.get("ccu_cap"),
                    run.get("max_minutes"),
                    run.get("pre_balance_ccu"),
                    run.get("est_used_ccu"),
                    run.get("actual_ccu"),
                    1 if run.get("actual_ccu_is_estimate") else 0,
                    1 if run.get("is_takeover") else 0,
                    run.get("shot_reroll_id"),
                    self._encode_json_col(run.get("shots_requested_json")),
                    self._encode_json_col(run.get("completed_shots_json")),
                    run.get("current_shot_id"),
                    self._encode_json_col(run.get("qc_summary_json")),
                    1 if run.get("pause_after_shot") else 0,
                    1 if run.get("abort_requested") else 0,
                    run.get("output_dir"),
                    run.get("summary_path"),
                    run.get("preview_mp4_path"),
                    run.get("final_mp4_path"),
                    run.get("log_path"),
                    self._encode_json_col(run.get("log_tail_json")),
                    run.get("error"),
                    run.get("post_stop_check_id"),
                    self._encode_json_col(run.get("data_json")),
                    str(run.get("started_at") or ts),
                    run.get("finished_at"),
                    str(run.get("updated_at") or ts),
                ),
            )
            self.conn.commit()
        return self.get_task_run(run_id) or {}

    def get_task_run(self, run_id: str | None) -> dict | None:
        if not run_id:
            return None
        return self._one("SELECT * FROM task_runs WHERE id=?", (run_id,))

    def update_task_run(self, run_id: str, **fields) -> dict | None:
        filtered = {k: v for k, v in fields.items() if k in self._TASK_RUN_UPDATABLE_COLS}
        if not filtered:
            return self.get_task_run(run_id)
        if "updated_at" not in filtered:
            filtered["updated_at"] = now_iso()
        cols = []
        vals = []
        for k, v in filtered.items():
            cols.append(f"{k}=?")
            if k in self._TASK_RUN_JSON_COLS:
                vals.append(self._encode_json_col(v))
            elif k in ("pause_after_shot", "abort_requested", "is_takeover", "actual_ccu_is_estimate") or isinstance(v, bool):
                vals.append(1 if v else 0)
            else:
                vals.append(v)
        vals.append(run_id)
        self._exec(f"UPDATE task_runs SET {', '.join(cols)} WHERE id=?", tuple(vals))
        return self.get_task_run(run_id)

    def list_task_runs(self, task_id: str | None = None, limit: int = 50) -> list[dict]:
        if task_id:
            return self._all(
                "SELECT * FROM task_runs WHERE task_id=? ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (task_id, int(limit)),
            )
        return self._all("SELECT * FROM task_runs ORDER BY started_at DESC, rowid DESC LIMIT ?", (int(limit),))

    def active_task_runs(self) -> list[dict]:
        return self._all(
            "SELECT * FROM task_runs WHERE status IN ('queued', 'starting', 'preparing', 'running', 'pausing', 'stopping') "
            "ORDER BY started_at ASC, rowid ASC"
        )

    # ------------------------------------------------ Usage Snapshots
    def add_usage(self, balance, reported_rate, assignments, source: str, ts: str | None = None) -> dict:
        ts = ts or now_iso()
        self._exec(
            "INSERT INTO usage_snapshots(measured_at,balance_ccu,reported_rate_ccu_per_hour,assignments,source) VALUES(?,?,?,?,?)",
            (ts, balance, reported_rate, assignments, source),
        )
        return self.latest_usage()

    def latest_usage(self) -> dict | None:
        return self._one("SELECT * FROM usage_snapshots ORDER BY id DESC LIMIT 1")

    def usage_history(self, limit: int = 100) -> list[dict]:
        return self._all("SELECT * FROM usage_snapshots ORDER BY id DESC LIMIT ?", (limit,))

    # ------------------------------------------------ Compute Ledger
    def ledger_entries(self) -> list[dict]:
        return self._all("SELECT * FROM ledger ORDER BY seq, id")

    def insert_ledger_entry(
        self,
        *,
        entry_id: str,
        date: str,
        project: str | None,
        machine: str | None,
        session: str | None,
        ccu: float | None,
        ccu_is_estimate: bool,
        usable_clips: int | None = None,
        reruns: int | None = None,
        unit_ccu_per_clip: float | None = None,
        note: str | None = None,
        source: str | None = "panel_auto",
        count_in_total: bool = True,
        executor: str | None = None,
        raw: dict | None = None,
    ) -> dict:
        with self._lock:
            row = self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM ledger").fetchone()
            next_seq = int(row[0] if row and row[0] is not None else 0) + 1
            self.conn.execute(
                """INSERT OR REPLACE INTO ledger(
                       id, date, project, machine, session, ccu, ccu_is_estimate,
                       usable_clips, reruns, unit_ccu_per_clip, note, source, origin,
                       raw, seq, count_in_total, executor
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'panel',?,?,?,?)""",
                (
                    entry_id,
                    date,
                    project,
                    machine,
                    session,
                    ccu,
                    1 if ccu_is_estimate else 0,
                    usable_clips,
                    reruns,
                    unit_ccu_per_clip,
                    note,
                    source,
                    json.dumps(raw or {}, ensure_ascii=False),
                    next_seq,
                    1 if count_in_total else 0,
                    executor,
                ),
            )
            self.conn.commit()
        return self._one("SELECT * FROM ledger WHERE id=?", (entry_id,)) or {}

    def update_ledger_entry(
        self,
        entry_id: str,
        *,
        ccu: float | None = None,
        ccu_is_estimate: bool | None = None,
        count_in_total: bool | None = None,
        source: str | None = None,
        note: str | None = None,
        raw_patch: dict | None = None,
    ) -> dict | None:
        """Update an existing panel ledger row in place (preserving seq, date, and session) for delayed billing reconciliation."""
        if not entry_id:
            return None
        with self._lock:
            cur_row = self.conn.execute("SELECT raw FROM ledger WHERE id=?", (entry_id,)).fetchone()
            if not cur_row:
                return None
            sets: list[str] = []
            vals: list = []
            if ccu is not None:
                sets.append("ccu=?")
                vals.append(round(float(ccu), 4))
            if ccu_is_estimate is not None:
                sets.append("ccu_is_estimate=?")
                vals.append(1 if ccu_is_estimate else 0)
            if count_in_total is not None:
                sets.append("count_in_total=?")
                vals.append(1 if count_in_total else 0)
            if source is not None:
                sets.append("source=?")
                vals.append(source)
            if note is not None:
                sets.append("note=?")
                vals.append(note)
            if raw_patch:
                try:
                    raw_obj = json.loads(cur_row[0]) if cur_row[0] else {}
                    if not isinstance(raw_obj, dict):
                        raw_obj = {}
                except Exception:
                    raw_obj = {}
                raw_obj.update(raw_patch)
                sets.append("raw=?")
                vals.append(json.dumps(raw_obj, ensure_ascii=False))
            if sets:
                vals.append(entry_id)
                self.conn.execute(f"UPDATE ledger SET {', '.join(sets)} WHERE id=?", tuple(vals))
                self.conn.commit()
        return self._one("SELECT * FROM ledger WHERE id=?", (entry_id,))

    def sync_seed_ledger(self, entries: list[dict]) -> dict:
        """Idempotently sync seed ledger rows while preserving panel rows and deduplicating by id or (session, ccu)."""
        with self._lock:
            existing_rows = self.conn.execute("SELECT id, session, ccu, origin FROM ledger").fetchall()
            non_seed_ids: set[str] = set()
            non_seed_session_ccus: list[tuple[str, float | None]] = []
            for r in existing_rows:
                if r[3] != "seed":
                    non_seed_ids.add(str(r[0]))
                    sess = (r[1] or "").strip()
                    if sess:
                        non_seed_session_ccus.append((sess, None if r[2] is None else float(r[2])))

            kept_ids: list[str] = []
            skipped = 0
            for i, e in enumerate(entries):
                eid = str(e["id"])
                sess = (e.get("session") or "").strip()
                ccu = e.get("ccu")
                is_dup = eid in non_seed_ids
                if not is_dup and sess and ccu is not None:
                    e_ccu = float(ccu)
                    for rs, rc in non_seed_session_ccus:
                        if rs == sess and rc is not None and abs(rc - e_ccu) < 1e-6:
                            is_dup = True
                            break
                if is_dup:
                    skipped += 1
                    continue
                kept_ids.append(eid)
                self.conn.execute(
                    """INSERT INTO ledger(
                           id, date, project, machine, session, ccu, ccu_is_estimate, usable_clips,
                           reruns, unit_ccu_per_clip, note, source, origin, raw, seq, count_in_total, executor
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'seed',?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET
                           date=excluded.date,
                           project=excluded.project,
                           machine=excluded.machine,
                           session=excluded.session,
                           ccu=excluded.ccu,
                           ccu_is_estimate=excluded.ccu_is_estimate,
                           usable_clips=excluded.usable_clips,
                           reruns=excluded.reruns,
                           unit_ccu_per_clip=excluded.unit_ccu_per_clip,
                           note=excluded.note,
                           source=excluded.source,
                           origin='seed',
                           raw=excluded.raw,
                           seq=excluded.seq,
                           count_in_total=excluded.count_in_total,
                           executor=excluded.executor
                    """,
                    (
                        eid, e["date"], e["project"], e["machine"], e["session"], e["ccu"],
                        None if e["ccu_is_estimate"] is None else (1 if e["ccu_is_estimate"] else 0),
                        e["usable_clips"], e["reruns"], e["unit_ccu_per_clip"], e["note"], e["source"],
                        json.dumps(e.get("_raw"), ensure_ascii=False), i,
                        1 if e["count_in_total"] else 0, e["executor"],
                    ),
                )
            if kept_ids:
                placeholders = ",".join("?" for _ in kept_ids)
                cur = self.conn.execute(
                    f"DELETE FROM ledger WHERE origin='seed' AND id NOT IN ({placeholders})",
                    tuple(kept_ids),
                )
            else:
                cur = self.conn.execute("DELETE FROM ledger WHERE origin='seed'")
            removed = int(cur.rowcount or 0)
            self.conn.commit()
            return {"imported": len(kept_ids), "skipped_duplicates": skipped, "removed": removed}

    def replace_seed_ledger(self, entries: list[dict]) -> dict:
        return self.sync_seed_ledger(entries)

    # ------------------------------------------------ Backfill Non-Takeover Runs by Session
    def list_task_runs_by_session(self, session_name: str, *, takeover_only: bool | None = None) -> list[dict]:
        if not session_name:
            return []
        if takeover_only is True:
            return self._all(
                "SELECT * FROM task_runs WHERE session_name=? AND COALESCE(is_takeover, 0)=1 ORDER BY started_at ASC, rowid ASC",
                (session_name,),
            )
        if takeover_only is False:
            return self._all(
                "SELECT * FROM task_runs WHERE session_name=? AND COALESCE(is_takeover, 0)=0 ORDER BY started_at ASC, rowid ASC",
                (session_name,),
            )
        return self._all(
            "SELECT * FROM task_runs WHERE session_name=? ORDER BY started_at ASC, rowid ASC",
            (session_name,),
        )

    def backfill_task_runs_by_session(
        self,
        session_name: str,
        *,
        actual_ccu: float | None = None,
        actual_ccu_is_estimate: bool | int = False,
        phase: str | None = "completed",
        ledger_id: str | None = None,
    ) -> int:
        """Backfill actual/estimated CCU and terminal phase onto non-takeover task_runs for a stopped session."""
        if not session_name:
            return 0
        ts = now_iso()
        est_int = 1 if actual_ccu_is_estimate else 0
        updated = 0
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, status, phase, actual_ccu, data_json FROM task_runs "
                "WHERE session_name=? AND COALESCE(is_takeover, 0)=0",
                (session_name,),
            ).fetchall()
            for row in rows:
                run_id = row[0]
                run_status = str(row[1] or "")
                cur_phase = str(row[2] or "")
                new_phase = cur_phase
                if cur_phase not in ("completed", "aborted", "failed", "paused", "interrupted"):
                    if run_status in ("completed", "aborted", "failed", "paused", "interrupted"):
                        new_phase = run_status
                    elif phase:
                        new_phase = str(phase)
                elif phase and run_status == "completed" and cur_phase != "completed":
                    new_phase = str(phase)

                raw_data = row[4]
                data_obj: dict | None = None
                if ledger_id:
                    try:
                        parsed = json.loads(raw_data) if isinstance(raw_data, str) and raw_data.strip() else {}
                        if isinstance(parsed, dict):
                            parsed["ledger_id"] = ledger_id
                            data_obj = parsed
                    except Exception:
                        data_obj = None

                sets = ["phase=?", "updated_at=?"]
                vals: list = [new_phase, ts]
                if actual_ccu is not None:
                    sets.append("actual_ccu=?")
                    vals.append(round(float(actual_ccu), 4))
                    sets.append("actual_ccu_is_estimate=?")
                    vals.append(est_int)
                if data_obj is not None:
                    sets.append("data_json=?")
                    vals.append(json.dumps(data_obj, ensure_ascii=False))
                vals.append(run_id)
                self.conn.execute(f"UPDATE task_runs SET {', '.join(sets)} WHERE id=?", tuple(vals))
                updated += 1
            b_rows = self.conn.execute(
                "SELECT batch_id, status, phase FROM image_batches "
                "WHERE session_name=? AND COALESCE(is_takeover, 0)=0",
                (session_name,),
            ).fetchall()
            for brow in b_rows:
                bid = brow[0]
                b_status = str(brow[1] or "")
                b_phase = str(brow[2] or "")
                next_bp = b_phase
                if b_phase not in ("completed", "aborted", "failed", "interrupted"):
                    next_bp = b_status if b_status in ("completed", "aborted", "failed", "interrupted") else str(phase or "completed")
                b_sets = ["phase=?", "updated_at=?"]
                b_vals: list = [next_bp, ts]
                if actual_ccu is not None:
                    b_sets.append("actual_ccu=?")
                    b_vals.append(round(float(actual_ccu), 4))
                    b_sets.append("actual_ccu_is_estimate=?")
                    b_vals.append(est_int)
                b_vals.append(bid)
                self.conn.execute(f"UPDATE image_batches SET {', '.join(b_sets)} WHERE batch_id=?", tuple(b_vals))
                updated += 1
            if updated:
                self.conn.commit()
        return updated

    def reconcile_completed_post_stop_backfills(self) -> int:
        """Startup migration/recovery fallback: backfill settled post_stop_checks/ledger CCU onto historical task_runs/image_batches."""
        updated = 0
        with self._lock:
            rows = self.conn.execute(
                """SELECT DISTINCT session_name FROM task_runs
                   WHERE COALESCE(is_takeover, 0)=0
                     AND session_name IS NOT NULL AND session_name != ''
                     AND (
                         actual_ccu IS NULL
                         OR phase IN ('', 'stopping', 'starting', 'starting_session', 'bootstrapping', 'generating', 'preparing', 'running', 'queued')
                     )
                   UNION
                   SELECT DISTINCT session_name FROM image_batches
                   WHERE COALESCE(is_takeover, 0)=0
                     AND session_name IS NOT NULL AND session_name != ''
                     AND actual_ccu IS NULL"""
            ).fetchall()
            sess_names = [str(r[0]) for r in rows if r[0]]
            for sname in sess_names:
                chk = self._one(
                    """SELECT delta_ccu, ccu_is_estimate, ledger_id
                       FROM post_stop_checks
                       WHERE session_name=? AND status='completed' AND delta_ccu IS NOT NULL
                       ORDER BY id DESC LIMIT 1""",
                    (sname,),
                )
                if chk is not None:
                    updated += self.backfill_task_runs_by_session(
                        sname,
                        actual_ccu=chk["delta_ccu"],
                        actual_ccu_is_estimate=bool(chk["ccu_is_estimate"]),
                        phase="completed",
                        ledger_id=chk["ledger_id"],
                    )
                    continue
                led = self._one(
                    """SELECT id, ccu, ccu_is_estimate
                       FROM ledger
                       WHERE session=? AND ccu IS NOT NULL
                       ORDER BY rowid DESC LIMIT 1""",
                    (sname,),
                )
                if led is not None:
                    updated += self.backfill_task_runs_by_session(
                        sname,
                        actual_ccu=led["ccu"],
                        actual_ccu_is_estimate=bool(led["ccu_is_estimate"]),
                        phase="completed",
                        ledger_id=led["id"],
                    )
        return updated

    # ------------------------------------------------ Shot Reviews (shot_reviews)
    _SHOT_REVIEW_COLS = frozenset(
        {
            "selected_shot_run_id",
            "lip_sync",
            "tone_emotion",
            "motion_feel",
            "finalized",
            "finalized_at",
            "pruned_run_ids_json",
            "updated_at",
        }
    )

    def upsert_shot_review(self, task_id: str, shot_id: str, **fields) -> dict:
        ts = now_iso()
        existing = self.get_shot_review(task_id, shot_id) or {}
        merged = {
            "selected_shot_run_id": existing.get("selected_shot_run_id"),
            "lip_sync": 1 if existing.get("lip_sync") else 0,
            "tone_emotion": 1 if existing.get("tone_emotion") else 0,
            "motion_feel": 1 if existing.get("motion_feel") else 0,
            "finalized": 1 if existing.get("finalized") else 0,
            "finalized_at": existing.get("finalized_at"),
            "pruned_run_ids_json": existing.get("pruned_run_ids_json"),
            "updated_at": ts,
        }
        for k, v in fields.items():
            if k not in self._SHOT_REVIEW_COLS:
                continue
            if k in ("lip_sync", "tone_emotion", "motion_feel", "finalized"):
                merged[k] = 1 if v else 0
            elif k == "pruned_run_ids_json":
                merged[k] = self._encode_json_col(v)
            else:
                merged[k] = v
        if "updated_at" not in fields:
            merged["updated_at"] = ts
        self._exec(
            """INSERT INTO shot_reviews(
                   task_id, shot_id, selected_shot_run_id, lip_sync, tone_emotion,
                   motion_feel, finalized, finalized_at, pruned_run_ids_json, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(task_id, shot_id) DO UPDATE SET
                   selected_shot_run_id=excluded.selected_shot_run_id,
                   lip_sync=excluded.lip_sync,
                   tone_emotion=excluded.tone_emotion,
                   motion_feel=excluded.motion_feel,
                   finalized=excluded.finalized,
                   finalized_at=excluded.finalized_at,
                   pruned_run_ids_json=excluded.pruned_run_ids_json,
                   updated_at=excluded.updated_at""",
            (
                task_id,
                shot_id,
                merged["selected_shot_run_id"],
                merged["lip_sync"],
                merged["tone_emotion"],
                merged["motion_feel"],
                merged["finalized"],
                merged["finalized_at"],
                merged["pruned_run_ids_json"],
                merged["updated_at"],
            ),
        )
        return self.get_shot_review(task_id, shot_id) or {}

    def get_shot_review(self, task_id: str, shot_id: str) -> dict | None:
        if not task_id or not shot_id:
            return None
        return self._one("SELECT * FROM shot_reviews WHERE task_id=? AND shot_id=?", (task_id, shot_id))

    def list_shot_reviews(self, task_id: str) -> list[dict]:
        if not task_id:
            return []
        return self._all("SELECT * FROM shot_reviews WHERE task_id=? ORDER BY shot_id ASC", (task_id,))

    def delete_shot_reviews(self, task_id: str) -> int:
        if not task_id:
            return 0
        with self._lock:
            cur = self.conn.execute("DELETE FROM shot_reviews WHERE task_id=?", (task_id,))
            self.conn.commit()
            return int(cur.rowcount or 0)

    # ------------------------------------------------ Shot Reruns (shot_rerolls)
    _SHOT_REROLL_COLS = frozenset(
        {
            "task_id",
            "shot_id",
            "reason_type",
            "defect_class",
            "fix_note",
            "old_seed",
            "new_seed",
            "run_id",
            "status",
            "created_at",
        }
    )

    def create_shot_reroll(self, reroll: dict) -> dict:
        ts = now_iso()
        reroll_id = str(
            reroll.get("reroll_id") or f"RR-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        )
        self._exec(
            """INSERT INTO shot_rerolls(
                   reroll_id, task_id, shot_id, reason_type, defect_class,
                   fix_note, old_seed, new_seed, run_id, status, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                reroll_id,
                str(reroll.get("task_id") or ""),
                str(reroll.get("shot_id") or ""),
                reroll.get("reason_type"),
                reroll.get("defect_class"),
                reroll.get("fix_note"),
                reroll.get("old_seed"),
                reroll.get("new_seed"),
                reroll.get("run_id"),
                str(reroll.get("status") or "queued"),
                str(reroll.get("created_at") or ts),
            ),
        )
        return self.get_shot_reroll(reroll_id) or {}

    def get_shot_reroll(self, reroll_id: str | None) -> dict | None:
        if not reroll_id:
            return None
        return self._one("SELECT * FROM shot_rerolls WHERE reroll_id=?", (reroll_id,))

    def update_shot_reroll(self, reroll_id: str, **fields) -> dict | None:
        filtered = {k: v for k, v in fields.items() if k in self._SHOT_REROLL_COLS}
        if not filtered:
            return self.get_shot_reroll(reroll_id)
        cols = [f"{k}=?" for k in filtered]
        vals = list(filtered.values()) + [reroll_id]
        self._exec(f"UPDATE shot_rerolls SET {', '.join(cols)} WHERE reroll_id=?", tuple(vals))
        return self.get_shot_reroll(reroll_id)

    def list_shot_rerolls(self, task_id: str, shot_id: str | None = None) -> list[dict]:
        if not task_id:
            return []
        if shot_id:
            return self._all(
                "SELECT * FROM shot_rerolls WHERE task_id=? AND shot_id=? ORDER BY created_at ASC, rowid ASC",
                (task_id, shot_id),
            )
        return self._all(
            "SELECT * FROM shot_rerolls WHERE task_id=? ORDER BY created_at ASC, rowid ASC",
            (task_id,),
        )

    # ------------------------------------------------ Task Deliveries (task_deliveries)
    _TASK_DELIVERY_COLS = frozenset(
        {
            "task_id",
            "preview_mp4_path",
            "preview_sha256",
            "final_9x16_mp4_path",
            "final_9x16_sha256",
            "contact_sheet_path",
            "bt709_verified",
            "ffprobe_summary_json",
            "shot_ids_json",
            "created_at",
        }
    )

    def create_task_delivery(self, delivery: dict) -> dict:
        ts = now_iso()
        delivery_id = str(
            delivery.get("delivery_id") or f"D-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        )
        self._exec(
            """INSERT INTO task_deliveries(
                   delivery_id, task_id, preview_mp4_path, preview_sha256,
                   final_9x16_mp4_path, final_9x16_sha256, contact_sheet_path,
                   bt709_verified, ffprobe_summary_json, shot_ids_json, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                delivery_id,
                str(delivery.get("task_id") or ""),
                delivery.get("preview_mp4_path"),
                delivery.get("preview_sha256"),
                delivery.get("final_9x16_mp4_path"),
                delivery.get("final_9x16_sha256"),
                delivery.get("contact_sheet_path"),
                1 if delivery.get("bt709_verified") else 0,
                self._encode_json_col(delivery.get("ffprobe_summary_json")),
                self._encode_json_col(delivery.get("shot_ids_json")),
                str(delivery.get("created_at") or ts),
            ),
        )
        return self.get_task_delivery(delivery_id) or {}

    def get_task_delivery(self, delivery_id: str | None) -> dict | None:
        if not delivery_id:
            return None
        return self._one("SELECT * FROM task_deliveries WHERE delivery_id=?", (delivery_id,))

    def latest_task_delivery(self, task_id: str) -> dict | None:
        if not task_id:
            return None
        return self._one(
            "SELECT * FROM task_deliveries WHERE task_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (task_id,),
        )

    def list_task_deliveries(self, task_id: str) -> list[dict]:
        if not task_id:
            return []
        return self._all(
            "SELECT * FROM task_deliveries WHERE task_id=? ORDER BY created_at DESC, rowid DESC",
            (task_id,),
        )

    def update_task_delivery(self, delivery_id: str, **fields) -> dict | None:
        filtered = {k: v for k, v in fields.items() if k in self._TASK_DELIVERY_COLS}
        if not filtered:
            return self.get_task_delivery(delivery_id)
        cols = []
        vals = []
        for k, v in filtered.items():
            cols.append(f"{k}=?")
            if k in ("ffprobe_summary_json", "shot_ids_json"):
                vals.append(self._encode_json_col(v))
            elif k == "bt709_verified" or isinstance(v, bool):
                vals.append(1 if v else 0)
            else:
                vals.append(v)
        vals.append(delivery_id)
        self._exec(f"UPDATE task_deliveries SET {', '.join(cols)} WHERE delivery_id=?", tuple(vals))
        return self.get_task_delivery(delivery_id)

    # ------------------------------------------------ Media Assets & Cloud Drive Sync Jobs (media_assets / drive_sync_jobs)
    _MEDIA_ASSET_JSON_COLS = frozenset(
        {"media_meta_json", "spec_issues_json", "parent_asset_ids_json", "gen_meta_json"}
    )
    _MEDIA_ASSET_UPDATABLE_COLS = frozenset(
        {
            "task_id",
            "category",
            "role_key",
            "filename",
            "local_path",
            "file_bytes",
            "local_sha256",
            "local_md5",
            "mime_type",
            "media_meta_json",
            "spec_ok",
            "spec_level",
            "spec_issues_json",
            "drive_folder_id",
            "drive_subfolder_path",
            "drive_file_id",
            "drive_web_url",
            "remote_sha256",
            "remote_md5",
            "remote_size",
            "checksum_algo",
            "sync_status",
            "short_alias",
            "asset_usage_role",
            "version_group_id",
            "version_num",
            "is_starred",
            "parent_asset_ids_json",
            "gen_meta_json",
            "updated_at",
            "verified_at",
        }
    )
    _DRIVE_SYNC_JOB_UPDATABLE_COLS = frozenset(
        {
            "batch_group_id",
            "asset_id",
            "task_id",
            "direction",
            "status",
            "local_path",
            "target_folder_id",
            "target_subfolder_path",
            "target_filename",
            "total_bytes",
            "uploaded_bytes",
            "chunk_size",
            "resumable_session_uri",
            "local_sha256",
            "local_md5",
            "drive_file_id",
            "remote_sha256",
            "remote_md5",
            "remote_size",
            "checksum_algo",
            "error_message",
            "attempt_count",
            "updated_at",
            "finished_at",
        }
    )

    @staticmethod
    def _sanitize_drive_sync_job(row: dict | None) -> dict | None:
        """Sanitize drive_sync_jobs rows: never expose resumable_session_uri; expose boolean has_resumable_session instead."""
        if row is None:
            return None
        out = dict(row)
        uri = out.pop("resumable_session_uri", None)
        out["has_resumable_session"] = bool(uri and str(uri).strip())
        return out

    def create_media_asset(self, asset: dict) -> dict:
        """Create or idempotently upsert a media_assets row by asset_id."""
        ts = now_iso()
        asset_id = str(
            asset.get("asset_id") or f"MA-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        )
        spec_ok_raw = asset.get("spec_ok")
        spec_ok_val = None if spec_ok_raw is None else (1 if spec_ok_raw else 0)
        with self._lock:
            existing = self._one("SELECT * FROM media_assets WHERE asset_id=?", (asset_id,))
            if existing is not None:
                merged_fields = {k: v for k, v in asset.items() if k in self._MEDIA_ASSET_UPDATABLE_COLS}
                if "updated_at" not in merged_fields:
                    merged_fields["updated_at"] = ts
                return self.update_media_asset(asset_id, **merged_fields) or {}
            self.conn.execute(
                """INSERT INTO media_assets(
                       asset_id, task_id, category, role_key, filename, local_path, file_bytes,
                       local_sha256, local_md5, mime_type, media_meta_json, spec_ok, spec_level,
                       spec_issues_json, drive_folder_id, drive_subfolder_path, drive_file_id,
                       drive_web_url, remote_sha256, remote_md5, remote_size, checksum_algo,
                       sync_status, short_alias, asset_usage_role, version_group_id, version_num,
                       is_starred, parent_asset_ids_json, gen_meta_json, created_at, updated_at, verified_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    asset_id,
                    str(asset.get("task_id") or ""),
                    str(asset.get("category") or ""),
                    str(asset.get("role_key") or ""),
                    str(asset.get("filename") or ""),
                    str(asset.get("local_path") or ""),
                    int(asset.get("file_bytes") or 0),
                    str(asset.get("local_sha256") or ""),
                    str(asset.get("local_md5") or ""),
                    str(asset.get("mime_type") or ""),
                    self._encode_json_col(asset.get("media_meta_json")),
                    spec_ok_val,
                    str(asset.get("spec_level") or ""),
                    self._encode_json_col(asset.get("spec_issues_json")),
                    str(asset.get("drive_folder_id") or ""),
                    str(asset.get("drive_subfolder_path") or ""),
                    str(asset.get("drive_file_id") or ""),
                    str(asset.get("drive_web_url") or ""),
                    str(asset.get("remote_sha256") or ""),
                    str(asset.get("remote_md5") or ""),
                    asset.get("remote_size"),
                    str(asset.get("checksum_algo") or ""),
                    str(asset.get("sync_status") or "local_only"),
                    str(asset.get("short_alias") or ""),
                    str(asset.get("asset_usage_role") or ""),
                    str(asset.get("version_group_id") or ""),
                    int(asset.get("version_num") or 1),
                    1 if asset.get("is_starred") else 0,
                    self._encode_json_col(asset.get("parent_asset_ids_json")),
                    self._encode_json_col(asset.get("gen_meta_json")),
                    str(asset.get("created_at") or ts),
                    str(asset.get("updated_at") or ts),
                    asset.get("verified_at"),
                ),
            )
            self.conn.commit()
        return self.get_media_asset(asset_id) or {}

    upsert_media_asset = create_media_asset

    def get_media_asset(self, asset_id: str | None) -> dict | None:
        if not asset_id:
            return None
        return self._one("SELECT * FROM media_assets WHERE asset_id=?", (asset_id,))

    def find_media_asset(
        self,
        task_id: str,
        *,
        category: str | None = None,
        filename: str | None = None,
        local_path: str | None = None,
        role_key: str | None = None,
    ) -> dict | None:
        clauses = ["task_id=?"]
        args: list = [str(task_id or "")]
        if category is not None:
            clauses.append("category=?")
            args.append(str(category))
        if filename is not None:
            clauses.append("filename=?")
            args.append(str(filename))
        if local_path is not None:
            clauses.append("local_path=?")
            args.append(str(local_path))
        if role_key is not None:
            clauses.append("role_key=?")
            args.append(str(role_key))
        where_sql = " AND ".join(clauses)
        return self._one(
            f"SELECT * FROM media_assets WHERE {where_sql} ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            tuple(args),
        )

    def list_media_assets(
        self,
        task_id: str | None = None,
        category: str | None = None,
        sync_status: str | None = None,
        *,
        version_group_id: str | None = None,
        asset_usage_role: str | None = None,
        starred_only: bool = False,
    ) -> list[dict]:
        clauses = []
        args: list = []
        if task_id is not None:
            clauses.append("task_id=?")
            args.append(str(task_id))
        if category:
            clauses.append("category=?")
            args.append(str(category))
        if sync_status:
            clauses.append("sync_status=?")
            args.append(str(sync_status))
        if version_group_id is not None:
            clauses.append("version_group_id=?")
            args.append(str(version_group_id))
        if asset_usage_role:
            clauses.append("asset_usage_role=?")
            args.append(str(asset_usage_role))
        if starred_only:
            clauses.append("COALESCE(is_starred, 0)=1")
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return self._all(
            f"SELECT * FROM media_assets{where_sql} ORDER BY created_at ASC, rowid ASC",
            tuple(args),
        )

    def next_asset_version_num(self, version_group_id: str | None) -> int:
        if not version_group_id:
            return 1
        with self._lock:
            row = self.conn.execute(
                "SELECT COALESCE(MAX(version_num), 0) FROM media_assets WHERE version_group_id=?",
                (str(version_group_id),),
            ).fetchone()
            return int(row[0] if row and row[0] is not None else 0) + 1

    def star_media_asset(self, asset_id: str, *, starred: bool = True, exclusive_in_group: bool = True) -> dict | None:
        ts = now_iso()
        with self._lock:
            cur = self.get_media_asset(asset_id)
            if not cur:
                return None
            vgroup = str(cur.get("version_group_id") or "").strip()
            if starred and exclusive_in_group and vgroup:
                self.conn.execute(
                    "UPDATE media_assets SET is_starred=0, updated_at=? WHERE version_group_id=? AND asset_id!=?",
                    (ts, vgroup, asset_id),
                )
            self.conn.execute(
                "UPDATE media_assets SET is_starred=?, updated_at=? WHERE asset_id=?",
                (1 if starred else 0, ts, asset_id),
            )
            self.conn.commit()
        return self.get_media_asset(asset_id)

    def update_media_asset(self, asset_id: str, **fields) -> dict | None:
        filtered = {k: v for k, v in fields.items() if k in self._MEDIA_ASSET_UPDATABLE_COLS}
        if not filtered:
            return self.get_media_asset(asset_id)
        if "updated_at" not in filtered:
            filtered["updated_at"] = now_iso()
        cols = []
        vals = []
        for k, v in filtered.items():
            cols.append(f"{k}=?")
            if k in self._MEDIA_ASSET_JSON_COLS:
                vals.append(self._encode_json_col(v))
            elif k == "spec_ok":
                vals.append(None if v is None else (1 if v else 0))
            elif isinstance(v, bool):
                vals.append(1 if v else 0)
            else:
                vals.append(v)
        vals.append(asset_id)
        self._exec(f"UPDATE media_assets SET {', '.join(cols)} WHERE asset_id=?", tuple(vals))
        return self.get_media_asset(asset_id)

    def delete_media_asset(self, asset_id: str) -> bool:
        if not asset_id:
            return False
        cur = self._exec("DELETE FROM media_assets WHERE asset_id=?", (asset_id,))
        return bool(cur.rowcount and cur.rowcount > 0)

    def create_drive_sync_job(self, job: dict) -> dict:
        """Create a drive sync job and return its sanitized public dict (excluding resumable_session_uri)."""
        ts = now_iso()
        job_id = str(
            job.get("job_id") or f"DJ-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        )
        self._exec(
            """INSERT INTO drive_sync_jobs(
                   job_id, batch_group_id, asset_id, task_id, direction, status, local_path,
                   target_folder_id, target_subfolder_path, target_filename, total_bytes,
                   uploaded_bytes, chunk_size, resumable_session_uri, local_sha256, local_md5,
                   drive_file_id, remote_sha256, remote_md5, remote_size, checksum_algo,
                   error_message, attempt_count, created_at, updated_at, finished_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                job_id,
                str(job.get("batch_group_id") or ""),
                str(job.get("asset_id") or ""),
                str(job.get("task_id") or ""),
                str(job.get("direction") or "upload"),
                str(job.get("status") or "queued"),
                str(job.get("local_path") or ""),
                str(job.get("target_folder_id") or ""),
                str(job.get("target_subfolder_path") or ""),
                str(job.get("target_filename") or ""),
                int(job.get("total_bytes") or 0),
                int(job.get("uploaded_bytes") or 0),
                int(job.get("chunk_size") or 8388608),
                job.get("resumable_session_uri"),
                str(job.get("local_sha256") or ""),
                str(job.get("local_md5") or ""),
                str(job.get("drive_file_id") or ""),
                str(job.get("remote_sha256") or ""),
                str(job.get("remote_md5") or ""),
                job.get("remote_size"),
                str(job.get("checksum_algo") or ""),
                str(job.get("error_message") or ""),
                int(job.get("attempt_count") or 0),
                str(job.get("created_at") or ts),
                str(job.get("updated_at") or ts),
                job.get("finished_at"),
            ),
        )
        return self.get_drive_sync_job_public(job_id) or {}

    def get_drive_sync_job_public(self, job_id: str | None) -> dict | None:
        if not job_id:
            return None
        row = self._one("SELECT * FROM drive_sync_jobs WHERE job_id=?", (job_id,))
        return self._sanitize_drive_sync_job(row)

    get_drive_sync_job = get_drive_sync_job_public

    def get_drive_sync_job_secret_uri(self, job_id: str | None) -> str | None:
        """Internal helper: returns resumable_session_uri only; never log or expose in API/SSE responses."""
        if not job_id:
            return None
        row = self._one("SELECT resumable_session_uri FROM drive_sync_jobs WHERE job_id=?", (job_id,))
        if not row:
            return None
        val = row.get("resumable_session_uri")
        return str(val) if val else None

    def list_drive_sync_jobs(
        self,
        task_id: str | None = None,
        status: str | list[str] | tuple[str, ...] | None = None,
        asset_id: str | None = None,
        batch_group_id: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        clauses = []
        args: list = []
        if task_id:
            clauses.append("task_id=?")
            args.append(str(task_id))
        if asset_id:
            clauses.append("asset_id=?")
            args.append(str(asset_id))
        if batch_group_id:
            clauses.append("batch_group_id=?")
            args.append(str(batch_group_id))
        if status is not None:
            if isinstance(status, (list, tuple, set)):
                statuses = [str(s) for s in status if s is not None]
                if not statuses:
                    return []
                placeholders = ",".join("?" for _ in statuses)
                clauses.append(f"status IN ({placeholders})")
                args.extend(statuses)
            else:
                clauses.append("status=?")
                args.append(str(status))
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(int(limit))
        rows = self._all(
            f"SELECT * FROM drive_sync_jobs{where_sql} ORDER BY created_at DESC, rowid DESC LIMIT ?",
            tuple(args),
        )
        return [s for r in rows if (s := self._sanitize_drive_sync_job(r)) is not None]

    def update_drive_sync_job(self, job_id: str, **fields) -> dict | None:
        filtered = {k: v for k, v in fields.items() if k in self._DRIVE_SYNC_JOB_UPDATABLE_COLS}
        if not filtered:
            return self.get_drive_sync_job_public(job_id)
        if "updated_at" not in filtered:
            filtered["updated_at"] = now_iso()
        cols = []
        vals = []
        for k, v in filtered.items():
            cols.append(f"{k}=?")
            if isinstance(v, bool):
                vals.append(1 if v else 0)
            else:
                vals.append(v)
        vals.append(job_id)
        self._exec(f"UPDATE drive_sync_jobs SET {', '.join(cols)} WHERE job_id=?", tuple(vals))
        return self.get_drive_sync_job_public(job_id)

    def recover_drive_jobs_on_startup(self) -> int:
        """Startup recovery: reset interrupted running/verifying sync jobs and uploading/verifying assets back to 'paused'."""
        ts = now_iso()
        with self._lock:
            rows = self.conn.execute(
                "SELECT job_id, asset_id FROM drive_sync_jobs WHERE status IN ('running', 'verifying')"
            ).fetchall()
            job_ids = [str(r[0]) for r in rows if r[0]]
            asset_ids = [str(r[1]) for r in rows if r[1]]
            if job_ids:
                placeholders = ",".join("?" for _ in job_ids)
                self.conn.execute(
                    f"UPDATE drive_sync_jobs SET status='paused', updated_at=? WHERE job_id IN ({placeholders})",
                    (ts, *job_ids),
                )
            if asset_ids:
                aplaceholders = ",".join("?" for _ in asset_ids)
                self.conn.execute(
                    f"UPDATE media_assets SET sync_status='paused', updated_at=? "
                    f"WHERE asset_id IN ({aplaceholders}) AND sync_status IN ('uploading', 'verifying')",
                    (ts, *asset_ids),
                )
            self.conn.execute(
                "UPDATE media_assets SET sync_status='paused', updated_at=? "
                "WHERE sync_status IN ('uploading', 'verifying')",
                (ts,),
            )
            self.conn.commit()
            return len(job_ids)

    # ------------------------------------------------ Subjects, Image Batches & 2D Node Canvases (subjects / image_batches / canvases)
    _SUBJECT_UPDATABLE_COLS = frozenset(
        {
            "short_name",
            "subject_type",
            "anchor_asset_ids_json",
            "default_voice_asset_id",
            "identity_desc_en",
            "retention_rule_en",
            "updated_at",
        }
    )

    def upsert_subject(self, subject: dict) -> dict:
        ts = now_iso()
        short_name = str(subject.get("short_name") or "").strip().lstrip("@")
        if not short_name:
            raise ValueError("short_name cannot be empty")
        with self._lock:
            existing = None
            if subject.get("subject_id"):
                existing = self._one("SELECT * FROM subjects WHERE subject_id=?", (str(subject["subject_id"]),))
            if existing is None:
                existing = self._one("SELECT * FROM subjects WHERE short_name=?", (short_name,))
            subject_id = str(
                (existing["subject_id"] if existing else None)
                or subject.get("subject_id")
                or f"subj_{uuid.uuid4().hex[:10]}"
            )
            anchor_ids = subject.get("anchor_asset_ids_json")
            if anchor_ids is None and "anchor_asset_ids" in subject:
                anchor_ids = subject.get("anchor_asset_ids")
            if existing is not None and anchor_ids is None:
                anchor_ids = existing.get("anchor_asset_ids_json")

            voice_id = (
                str(subject["default_voice_asset_id"] or "")
                if "default_voice_asset_id" in subject
                else str((existing or {}).get("default_voice_asset_id") or "")
            )
            stype = str(subject.get("subject_type") or (existing or {}).get("subject_type") or "person")
            ident = (
                str(subject["identity_desc_en"] or "")
                if "identity_desc_en" in subject
                else str((existing or {}).get("identity_desc_en") or "")
            )
            ret = (
                str(subject["retention_rule_en"] or "")
                if "retention_rule_en" in subject
                else str((existing or {}).get("retention_rule_en") or "")
            )
            created_at = str((existing or {}).get("created_at") or subject.get("created_at") or ts)
            self.conn.execute(
                """INSERT INTO subjects(
                       subject_id, short_name, subject_type, anchor_asset_ids_json,
                       default_voice_asset_id, identity_desc_en, retention_rule_en, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(subject_id) DO UPDATE SET
                       short_name=excluded.short_name,
                       subject_type=excluded.subject_type,
                       anchor_asset_ids_json=excluded.anchor_asset_ids_json,
                       default_voice_asset_id=excluded.default_voice_asset_id,
                       identity_desc_en=excluded.identity_desc_en,
                       retention_rule_en=excluded.retention_rule_en,
                       updated_at=excluded.updated_at""",
                (
                    subject_id,
                    short_name,
                    stype,
                    self._encode_json_col(anchor_ids if anchor_ids is not None else []),
                    voice_id,
                    ident,
                    ret,
                    created_at,
                    ts,
                ),
            )
            self.conn.commit()
        return self.get_subject(subject_id) or {}

    def get_subject(self, subject_id: str | None) -> dict | None:
        if not subject_id:
            return None
        return self._one("SELECT * FROM subjects WHERE subject_id=?", (str(subject_id),))

    def get_subject_by_short_name(self, short_name: str | None) -> dict | None:
        if not short_name:
            return None
        clean = str(short_name).strip().lstrip("@")
        if not clean:
            return None
        return self._one("SELECT * FROM subjects WHERE short_name=?", (clean,))

    def list_subjects(self) -> list[dict]:
        return self._all("SELECT * FROM subjects ORDER BY created_at ASC, rowid ASC")

    def delete_subject(self, subject_id: str) -> bool:
        if not subject_id:
            return False
        cur = self._exec("DELETE FROM subjects WHERE subject_id=?", (str(subject_id),))
        return bool(cur.rowcount and cur.rowcount > 0)

    _IMAGE_BATCH_JSON_COLS = frozenset({"items_json", "outputs_json", "approval_json"})
    _IMAGE_BATCH_UPDATABLE_COLS = frozenset(
        {
            "task_id",
            "canvas_id",
            "canvas_node_id",
            "title",
            "encoder_profile",
            "status",
            "phase",
            "mode",
            "session_name",
            "sessions_config_path",
            "is_takeover",
            "max_minutes",
            "ccu_cap",
            "pre_balance_ccu",
            "est_minutes",
            "est_ccu",
            "actual_ccu",
            "actual_ccu_is_estimate",
            "items_json",
            "outputs_json",
            "approval_json",
            "vram_peak_mib",
            "post_stop_check_id",
            "error",
            "log_path",
            "started_at",
            "finished_at",
            "updated_at",
        }
    )

    def create_image_batch(self, batch: dict) -> dict:
        ts = now_iso()
        batch_id = str(
            batch.get("batch_id") or f"IB-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        )
        with self._lock:
            self.conn.execute(
                """INSERT INTO image_batches(
                       batch_id, task_id, canvas_id, canvas_node_id, title, encoder_profile,
                       status, phase, mode, session_name, sessions_config_path, is_takeover,
                       max_minutes, ccu_cap, pre_balance_ccu, est_minutes, est_ccu,
                       actual_ccu, actual_ccu_is_estimate, items_json, outputs_json,
                       approval_json, vram_peak_mib, post_stop_check_id, error, log_path,
                       created_at, started_at, finished_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    batch_id,
                    str(batch.get("task_id") or "studio_workspace"),
                    str(batch.get("canvas_id") or ""),
                    str(batch.get("canvas_node_id") or ""),
                    str(batch.get("title") or "Image Generation Batch"),
                    str(batch.get("encoder_profile") or "shared_heretic_nvfp4"),
                    str(batch.get("status") or "pending_approval"),
                    str(batch.get("phase") or ""),
                    str(batch.get("mode") or "mock"),
                    str(batch.get("session_name") or ""),
                    str(batch.get("sessions_config_path") or ""),
                    1 if batch.get("is_takeover") else 0,
                    float(batch.get("max_minutes") if batch.get("max_minutes") is not None else 30.0),
                    batch.get("ccu_cap"),
                    batch.get("pre_balance_ccu"),
                    float(batch.get("est_minutes") or 0.0),
                    float(batch.get("est_ccu") or 0.0),
                    batch.get("actual_ccu"),
                    1 if batch.get("actual_ccu_is_estimate", True) else 0,
                    self._encode_json_col(batch.get("items_json") if batch.get("items_json") is not None else []),
                    self._encode_json_col(batch.get("outputs_json") if batch.get("outputs_json") is not None else []),
                    self._encode_json_col(batch.get("approval_json")),
                    batch.get("vram_peak_mib"),
                    batch.get("post_stop_check_id"),
                    str(batch.get("error") or ""),
                    str(batch.get("log_path") or ""),
                    str(batch.get("created_at") or ts),
                    batch.get("started_at"),
                    batch.get("finished_at"),
                    str(batch.get("updated_at") or ts),
                ),
            )
            self.conn.commit()
        return self.get_image_batch(batch_id) or {}

    def get_image_batch(self, batch_id: str | None) -> dict | None:
        if not batch_id:
            return None
        return self._one("SELECT * FROM image_batches WHERE batch_id=?", (str(batch_id),))

    def update_image_batch(self, batch_id: str, **fields) -> dict | None:
        filtered = {k: v for k, v in fields.items() if k in self._IMAGE_BATCH_UPDATABLE_COLS}
        if not filtered:
            return self.get_image_batch(batch_id)
        if "updated_at" not in filtered:
            filtered["updated_at"] = now_iso()
        cols = []
        vals = []
        for k, v in filtered.items():
            cols.append(f"{k}=?")
            if k in self._IMAGE_BATCH_JSON_COLS:
                vals.append(self._encode_json_col(v))
            elif k in ("is_takeover", "actual_ccu_is_estimate") or isinstance(v, bool):
                vals.append(1 if v else 0)
            else:
                vals.append(v)
        vals.append(batch_id)
        self._exec(f"UPDATE image_batches SET {', '.join(cols)} WHERE batch_id=?", tuple(vals))
        return self.get_image_batch(batch_id)

    def list_image_batches(
        self,
        *,
        task_id: str | None = None,
        canvas_id: str | None = None,
        status: str | list[str] | tuple[str, ...] | None = None,
        limit: int = 50,
    ) -> list[dict]:
        clauses = []
        args: list = []
        if task_id is not None:
            clauses.append("task_id=?")
            args.append(str(task_id))
        if canvas_id is not None:
            clauses.append("canvas_id=?")
            args.append(str(canvas_id))
        if status is not None:
            if isinstance(status, (list, tuple, set)):
                sts = [str(s) for s in status if s is not None]
                if not sts:
                    return []
                placeholders = ",".join("?" for _ in sts)
                clauses.append(f"status IN ({placeholders})")
                args.extend(sts)
            else:
                clauses.append("status=?")
                args.append(str(status))
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(int(limit))
        return self._all(
            f"SELECT * FROM image_batches{where_sql} ORDER BY created_at DESC, rowid DESC LIMIT ?",
            tuple(args),
        )

    def active_image_batches(self) -> list[dict]:
        return self._all(
            "SELECT * FROM image_batches WHERE status IN ('starting', 'running', 'stopping') ORDER BY created_at ASC, rowid ASC"
        )

    _CANVAS_JSON_COLS = frozenset({"viewport_json", "nodes_json", "edges_json"})
    _CANVAS_UPDATABLE_COLS = frozenset(
        {"task_id", "title", "viewport_json", "nodes_json", "edges_json", "updated_at"}
    )

    def create_canvas(self, canvas: dict) -> dict:
        ts = now_iso()
        canvas_id = str(
            canvas.get("canvas_id") or f"CV-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        )
        with self._lock:
            self.conn.execute(
                """INSERT INTO canvases(
                       canvas_id, task_id, title, viewport_json, nodes_json, edges_json, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    canvas_id,
                    str(canvas.get("task_id") or ""),
                    str(canvas.get("title") or "Untitled Studio Canvas"),
                    self._encode_json_col(canvas.get("viewport_json") if canvas.get("viewport_json") is not None else {"x": 80, "y": 80, "zoom": 1.0}),
                    self._encode_json_col(canvas.get("nodes_json") if canvas.get("nodes_json") is not None else []),
                    self._encode_json_col(canvas.get("edges_json") if canvas.get("edges_json") is not None else []),
                    str(canvas.get("created_at") or ts),
                    str(canvas.get("updated_at") or ts),
                ),
            )
            self.conn.commit()
        return self.get_canvas(canvas_id) or {}

    def get_canvas(self, canvas_id: str | None) -> dict | None:
        if not canvas_id:
            return None
        return self._one("SELECT * FROM canvases WHERE canvas_id=?", (str(canvas_id),))

    def update_canvas(self, canvas_id: str, **fields) -> dict | None:
        filtered = {k: v for k, v in fields.items() if k in self._CANVAS_UPDATABLE_COLS}
        if not filtered:
            return self.get_canvas(canvas_id)
        if "updated_at" not in filtered:
            filtered["updated_at"] = now_iso()
        cols = []
        vals = []
        for k, v in filtered.items():
            cols.append(f"{k}=?")
            if k in self._CANVAS_JSON_COLS:
                vals.append(self._encode_json_col(v))
            else:
                vals.append(v)
        vals.append(canvas_id)
        self._exec(f"UPDATE canvases SET {', '.join(cols)} WHERE canvas_id=?", tuple(vals))
        return self.get_canvas(canvas_id)

    def list_canvases(self, task_id: str | None = None) -> list[dict]:
        if task_id is not None:
            return self._all(
                "SELECT * FROM canvases WHERE task_id=? ORDER BY updated_at DESC, rowid DESC",
                (str(task_id),),
            )
        return self._all("SELECT * FROM canvases ORDER BY updated_at DESC, rowid DESC")

    def delete_canvas(self, canvas_id: str) -> bool:
        if not canvas_id:
            return False
        cur = self._exec("DELETE FROM canvases WHERE canvas_id=?", (str(canvas_id),))
        return bool(cur.rowcount and cur.rowcount > 0)


# ------------------------------------------------ Seed Ledger Import (tolerant of missing/malformed files)

LEDGER_FIELDS = (
    "id", "date", "project", "machine", "session", "ccu", "ccu_is_estimate",
    "usable_clips", "reruns", "unit_ccu_per_clip", "note", "source", "count_in_total", "executor",
)
IMPORTER_VERSION = "3"


def _num(v, cast):
    if v is None or v == "":
        return None
    try:
        return cast(v)
    except (TypeError, ValueError):
        return None


def _bool(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v).strip().lower()
    if s in ("true", "1", "yes", "y", "est", "estimate", "estimated"):
        return True
    if s in ("false", "0", "no", "n", "measured", "actual"):
        return False
    return None


def normalize_seed(data) -> list[dict]:
    """Accept [ {...} ] or {"entries": [...]} and normalize to the /api/ledger entry schema."""
    if isinstance(data, dict):
        items = data.get("entries")
        if items is None:
            items = data.get("ledger", [])
    else:
        items = data
    if not isinstance(items, list):
        raise ValueError("seed_ledger.json top level must be a list or an object containing an entries list")
    out = []
    seen = set()
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        eid = str(it.get("id") or f"seed-{i + 1}")
        if eid in seen:
            eid = f"{eid}-{i + 1}"
        seen.add(eid)
        out.append(
            {
                "id": eid,
                "date": None if it.get("date") is None else str(it.get("date")),
                "project": it.get("project"),
                "machine": it.get("machine"),
                "session": it.get("session"),
                "ccu": _num(it.get("ccu"), float),
                # Default to estimate when omitted (never misclassify estimates as measured)
                "ccu_is_estimate": True if _bool(it.get("ccu_is_estimate")) is None else _bool(it.get("ccu_is_estimate")),
                "usable_clips": _num(it.get("usable_clips"), int),
                "reruns": _num(it.get("reruns"), int),
                "unit_ccu_per_clip": _num(it.get("unit_ccu_per_clip"), float),
                "note": it.get("note"),
                "source": it.get("source"),
                # Reconciliation rows use count_in_total=false so they are excluded from monthly totals
                "count_in_total": True if _bool(it.get("count_in_total")) is None else _bool(it.get("count_in_total")),
                "executor": it.get("executor"),
                "_raw": it,
            }
        )
    return out


def import_seed_if_changed(db: DB, seed_path: str, force: bool = False) -> dict:
    """Idempotently sync seed ledger rows whenever file content hash changes (or force=True), preserving panel rows."""
    status = {"path": seed_path, "exists": os.path.isfile(seed_path)}
    if not status["exists"]:
        status.update(imported=False, error=None, count=None, imported_at=db.get_meta("seed_imported_at"))
        return status
    try:
        with open(seed_path, "rb") as f:
            raw = f.read()
        sha = hashlib.sha256(raw).hexdigest() + ":" + IMPORTER_VERSION  # Re-import when importer version bumps
        if not force and sha == db.get_meta("seed_sha256"):
            status.update(
                imported=False,
                error=None,
                count=int(db.get_meta("seed_count") or 0),
                imported_at=db.get_meta("seed_imported_at"),
            )
            return status
        data = json.loads(raw.decode("utf-8-sig"))
        entries = normalize_seed(data)
        sync_res = db.sync_seed_ledger(entries)
        # Preserve top-level metadata as-is (balance_readings timestamps may be descriptive strings)
        extra = {}
        if isinstance(data, dict):
            for k in ("generated_at", "monthly_quota_ccu", "monthly_quota_source", "notes", "balance_readings"):
                if k in data:
                    extra[k] = data[k]
        db.set_meta("seed_extra", json.dumps(extra, ensure_ascii=False))
        ts = now_iso()
        imported_count = int(sync_res.get("imported", len(entries)))
        skipped_count = int(sync_res.get("skipped_duplicates", 0))
        db.set_meta("seed_sha256", sha)
        db.set_meta("seed_count", str(imported_count))
        db.set_meta("seed_imported_at", ts)
        db.set_meta("seed_error", None)
        db.add_event(
            "ledger_import",
            f"Synced {imported_count} seed ledger entries (skipped {skipped_count} duplicates, seed_ledger.json)",
        )
        status.update(
            imported=True,
            error=None,
            count=imported_count,
            skipped_duplicates=skipped_count,
            imported_at=ts,
        )
    except Exception as exc:  # Preserve previous rows if seed file is half-written or invalid
        msg = f"{type(exc).__name__}: {exc}"
        if db.get_meta("seed_error") != msg:
            db.set_meta("seed_error", msg)
            db.add_event("ledger_import_error", f"Seed ledger import failed: {msg}")
        status.update(
            imported=False,
            error=msg,
            count=int(db.get_meta("seed_count") or 0),
            imported_at=db.get_meta("seed_imported_at"),
        )
    return status


import_seed_ledger = import_seed_if_changed
