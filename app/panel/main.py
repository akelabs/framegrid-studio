"""FrameGrid Studio - FastAPI Backend Application.

Core responsibilities & boundaries:
- Binds strictly to 127.0.0.1; all non-GET/HEAD write requests enforce three guards:
  Host allowlist, Origin check, and custom header X-Colab-Panel: 1.
- All Colab CLI invocations carry an isolated `--config <data_dir>/colab_sessions.json`;
  external colab_sessions.json files are scanned read-only (name + endpoint only) and never unassigned.
- Session termination requires two consecutive missing polls (`verified_gone` / `verified_zero`).
- Post-stop balance reconciliation is managed by persistent PowerManager jobs isolated from
  post-start usage polling.
- Adaptive background polling: 5s interval when SSE clients, active sessions, or power transitions
  are present; 60s when idle, with immediate wakeup on new SSE subscriber.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import shutil
from datetime import datetime, timedelta

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .colab_adapter import ColabAdapter, ColabError, MockColab, RealColab, SessionInfo
from .config import (
    DEFAULT_VERSION,
    detect_cloud_sync_dir,
    load_panel_config,
    resolve_host_alias,
    resolve_media_bin,
    scan_external_sessions,
    verify_write_request,
)
from .db import DB, TZ, import_seed_if_changed, now_iso, parse_iso
from .drive import DriveManager, create_drive_router
from .power import PowerActionError, PowerManager
from .qc import create_qc_router
from .studio import StudioManager, create_studio_router
from .tasks import TaskError, TaskManager

VERSION = DEFAULT_VERSION
log = logging.getLogger("panel")

PANEL_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(PANEL_DIR)
PROJECT_DIR = os.path.dirname(APP_DIR)
DEFAULT_DATA_DIR = os.path.join(PROJECT_DIR, "data")
DEFAULT_STATIC_DIR = os.path.join(PANEL_DIR, "static")
DEFAULT_SEED_PATH = os.path.join(PANEL_DIR, "seed_ledger.json")

# Reference burn rates (marked as estimates; overrideable via data/panel_config.json rates/rate_sources).
DEFAULT_RATES = {"G4": 10.05, "CPU": 0.08}
DEFAULT_RATE_SOURCES = {
    "G4": "Est: default G4 burn-rate reference (10.05 CCU/hr, unverified)",
    "CPU": "Est: sampled CPU colab usage rate reference (0.08 CCU/hr)",
}
MONTHLY_QUOTA_CCU = 2500
MONTHLY_QUOTA_SOURCE = "Monthly compute-unit reference budget (2,500 CCU)"
USAGE_STALE_SEC = 900
POST_STOP_USAGE_WAIT_SEC = 180
POST_START_USAGE_WAIT_SEC = 30
IDLE_POLL_INTERVAL_SEC = 60.0


def ffmpeg_available(cfg: dict | None = None) -> bool:
    return bool(resolve_media_bin("ffmpeg", cfg=cfg))


_LOOPBACK_READ_HOST_RE = re.compile(r"^(127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?$")
_IPV6_LOOPBACK_HOST_RE = re.compile(r"^\[::1\](?::([0-9]{1,5}))?$")


def _verify_read_host(host_header: str | None, cfg: dict | None = None) -> tuple[bool, str | None, str | None]:
    """Validate Host header for GET/HEAD requests (allow loopback 127.0.0.1/localhost/[::1] or configured allowed_hosts)."""
    host_norm = (host_header or "").strip().lower()
    if host_norm:
        m = _LOOPBACK_READ_HOST_RE.match(host_norm)
        if m:
            port_str = m.group(2)
            if port_str is None or (1 <= int(port_str) <= 65535):
                return True, None, None
        extra_raw = (cfg or {}).get("allowed_hosts") or []
        if isinstance(extra_raw, list):
            allowed = {h.strip().lower() for h in extra_raw if isinstance(h, str) and h.strip()}
            if host_norm in allowed:
                return True, None, None
    return (
        False,
        "invalid_host",
        f"Read request blocked: invalid Host header (received {host_header!r}; only loopback or configured allowlist is permitted)",
    )


def _sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


_NATURAL_TOKEN_RE = re.compile(r"(\d+)")


def _natural_id_key(entry_id: object) -> list[tuple[int, int | str, str]]:
    """Split ledger id into text/numeric tokens for natural sorting consistent with frontend localeCompare."""
    s = str(entry_id or "")
    parts = _NATURAL_TOKEN_RE.split(s)
    key: list[tuple[int, int | str, str]] = []
    for part in parts:
        if not part:
            continue
        if part.isdigit():
            key.append((0, int(part), ""))
        else:
            key.append((1, part.lower(), part))
    return key


def _parse_bool_param(val, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    return default


class Panel:
    """Runtime workbench state: adapter, SQLite store, power coordinator, SSE subscribers, and adaptive poller."""

    def __init__(
        self,
        *,
        mode: str,
        mode_reason: str,
        adapter: ColabAdapter,
        db: DB,
        data_dir: str,
        cfg: dict,
        seed_path: str,
        probe: dict | None,
        rates: dict,
        rate_sources: dict,
        poll_interval: float,
        idle_poll_interval: float,
        post_stop_usage_wait: float,
        usage_stale_sec: float,
        startup_usage: bool,
        colab_config: str,
        post_start_usage_wait: float = POST_START_USAGE_WAIT_SEC,
        auto_seed_demo: bool = False,
    ):
        self.mode = mode
        self.mode_reason = mode_reason
        self.adapter = adapter
        self.db = db
        self.data_dir = data_dir
        self.cfg = dict(cfg or {})
        self._cfg_path = os.path.join(data_dir, "panel_config.json")
        self._cfg_mtime: float | None = (
            os.path.getmtime(self._cfg_path) if os.path.isfile(self._cfg_path) else None
        )
        self.seed_path = seed_path
        self.probe = probe
        self.rates = rates
        self.rate_sources = rate_sources
        self.poll_interval = float(poll_interval)
        self.idle_poll_interval = float(idle_poll_interval)
        self.post_stop_usage_wait = float(post_stop_usage_wait)
        self.post_start_usage_wait = float(post_start_usage_wait)
        self.usage_stale_sec = float(usage_stale_sec)
        self.startup_usage = startup_usage
        self.colab_config = colab_config
        self.auto_seed_demo = bool(auto_seed_demo)

        self.subs: set[asyncio.Queue] = set()
        self.poll_lock = asyncio.Lock()
        self.usage_lock = asyncio.Lock()
        self._poll_wake_event = asyncio.Event()
        self.last_poll_at: str | None = None
        self.current: list[dict] = []
        self.sessions_error: str | None = None
        self._last_error_logged: str | None = None
        self._tasks: list[asyncio.Task] = []
        # Dedicated 30s post-start usage check (isolated from post-stop checks)
        self._post_start_usage_task: asyncio.Task | None = None
        # Independent delayed post-stop usage checks for passively ended sessions
        self._passive_gone_usage_tasks: set[asyncio.Task] = set()
        self.source_label = "mock" if adapter.kind == "mock" else "colab sessions"
        self._loop: asyncio.AbstractEventLoop | None = None

        self.power = PowerManager(self)
        self.tasks = TaskManager(
            db=self.db,
            power=self.power,
            panel_config=self.cfg,
            data_dir=self.data_dir,
            repo_root=PROJECT_DIR,
            colab_adapter=self.adapter,
            runner_mode=self.mode,
            post_stop_wait_sec=self.post_stop_usage_wait,
            on_change=self._notify_tasks_changed,
        )
        self.drive = DriveManager(
            db=self.db,
            tasks=self.tasks,
            data_dir=self.data_dir,
            project_dir=PROJECT_DIR,
            panel_config=self.cfg,
            cfg_getter=lambda: self.cfg,
            on_change=self._notify_tasks_changed,
        )
        self.studio = StudioManager(
            db=self.db,
            tasks=self.tasks,
            drive=self.drive,
            power=self.power,
            colab_adapter=self.adapter,
            data_dir=self.data_dir,
            project_dir=PROJECT_DIR,
            runner_mode=self.mode,
            cfg_getter=lambda: self.cfg,
            on_change=self._notify_tasks_changed,
        )

    def _notify_tasks_changed(self):
        loop = self._loop
        if loop is not None and loop.is_running():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self.broadcast)

    @property
    def host_alias(self) -> str:
        self.refresh_config_if_changed()
        return resolve_host_alias(self.cfg)

    def refresh_config_if_changed(self) -> dict:
        """Hot-reload data/panel_config.json if created or modified on disk."""
        mtime = os.path.getmtime(self._cfg_path) if os.path.isfile(self._cfg_path) else None
        if mtime != self._cfg_mtime:
            self._cfg_mtime = mtime
            self.cfg = load_panel_config(self.data_dir)
            if isinstance(self.cfg.get("rates"), dict):
                self.rates.update(self.cfg["rates"])
            if isinstance(self.cfg.get("rate_sources"), dict):
                self.rate_sources.update(self.cfg["rate_sources"])
            if hasattr(self, "tasks") and self.tasks is not None:
                self.tasks.panel_config = dict(self.cfg)
            if hasattr(self, "drive") and self.drive is not None:
                self.drive.panel_config = dict(self.cfg)
        return self.cfg

    def current_poll_interval(self) -> float:
        """Adaptive polling: active interval (default 5s) when subscribers, sessions, or power transitions exist; else idle (60s)."""
        if self.subs or self.current or self.power.has_active_transition():
            return self.poll_interval
        return self.idle_poll_interval

    def wake_poll(self):
        """Immediately wake the background poll loop (e.g., on new SSE subscriber or power transition)."""
        self._poll_wake_event.set()

    # ------------------------------------------------------------ Burn Rate
    def compute_rate(self, sessions: list[dict]) -> tuple[float, str, bool]:
        if not sessions:
            return 0.0, "No active machine", False
        latest = self.db.latest_usage()
        last_change = parse_iso(self.db.last_event_ts(("session_appeared", "session_gone")))
        if (
            latest
            and latest["source"] == "colab usage"
            and latest["reported_rate_ccu_per_hour"] is not None
            and last_change is not None
            and parse_iso(latest["measured_at"]) >= last_change
        ):
            return (
                float(latest["reported_rate_ccu_per_hour"]),
                f"colab usage measured rate ({latest['measured_at']})",
                False,
            )
        total = 0.0
        parts = []
        for s in sessions:
            acc = s["accelerator"]
            r = self.rates.get(acc)
            if r is None:
                parts.append(f"{acc}: unconfigured rate (counted as 0, unverified)")
                continue
            total += float(r)
            parts.append(f"{acc}={r} ({self.rate_sources.get(acc, 'source unspecified')})")
        return round(total, 4), "Est: " + "; ".join(dict.fromkeys(parts)), True

    # ------------------------------------------------------------ Payload Builders
    def _enrich_session_row(
        self,
        s: dict,
        *,
        ext_map: dict[str, str],
        managed_map: dict[str, dict],
        known_orphans: set[str],
        now_dt: datetime,
    ) -> dict:
        name = s.get("name")
        ep = s.get("endpoint")
        raw_orphan = bool(s.get("orphan"))
        ext_name = ext_map.get(ep) if ep else None

        if ext_name is not None:
            owner = "external"
        elif not raw_orphan and name:
            owner = "panel"
        elif raw_orphan and ep and ep in known_orphans:
            owner = "panel_orphan"
        else:
            owner = "unknown"

        ms = managed_map.get(name) if (owner == "panel" and name) else None
        max_minutes = float(ms["max_minutes"]) if ms and ms.get("max_minutes") is not None else None
        started_at = (ms["started_at"] if ms else None) or s.get("first_seen")
        auto_stop_at = ms["deadline_at"] if ms else None
        remaining_seconds = None
        if auto_stop_at:
            dl_dt = parse_iso(auto_stop_at)
            if dl_dt:
                remaining_seconds = max(0, int(math.ceil((dl_dt - now_dt).total_seconds())))

        return {
            "name": name,
            "accelerator": s["accelerator"],
            "shape": s.get("shape"),
            "endpoint": ep,
            "orphan": raw_orphan,
            "unknown_to_panel": owner != "panel",
            "first_seen": s["first_seen"],
            "owner": owner,
            "panel_managed": owner == "panel",
            "panel_orphan": owner == "panel_orphan",
            "external": owner == "external",
            "external_name": ext_name,
            "can_stop": bool(owner == "panel" and name),
            "can_unassign_orphan": bool(owner == "panel_orphan" and ep),
            "max_minutes": max_minutes,
            "started_at": started_at if owner == "panel" else None,
            "auto_stop_at": auto_stop_at,
            "remaining_seconds": remaining_seconds,
            "watchdog": bool(ms["watchdog"]) if ms is not None else None,
            "bootstrap_comfy": bool(ms["bootstrap_comfy"]) if ms is not None else None,
            "bootstrap_mode": (
                (ms.get("bootstrap_mode") or ("video" if ms.get("bootstrap_comfy") else "none"))
                if ms is not None
                else None
            ),
            "recovered": bool(ms["recovered"]) if ms is not None else False,
            "recovered_at": ms.get("recovered_at") if ms is not None else None,
            "missing_streak": int(s.get("missing_streak") or 0),
        }

    def sessions_payload(self) -> dict:
        if self.sessions_error is not None:
            return {
                "measured_at": self.last_poll_at,
                "sessions": None,
                "running": None,
                "rate_ccu_per_hour": None,
                "error": self.sessions_error,
                "source": self.source_label,
            }

        self.refresh_config_if_changed()
        ext_map = scan_external_sessions(
            self.cfg.get("external_session_configs"),
            own_config_path=self.colab_config,
        )
        managed_map = {m["session_name"]: m for m in self.db.active_managed_sessions()}
        known_orphans = self.db.active_known_orphan_endpoints()
        now_dt = datetime.now(TZ)

        sess = [
            self._enrich_session_row(
                s,
                ext_map=ext_map,
                managed_map=managed_map,
                known_orphans=known_orphans,
                now_dt=now_dt,
            )
            for s in self.current
        ]
        rate, rate_source, est = self.compute_rate(sess)

        panel_orphans = [s for s in sess if s["owner"] == "panel_orphan"]
        external_list = [s for s in sess if s["owner"] == "external"]
        unknown_list = [s for s in sess if s["owner"] == "unknown"]
        non_panel_count = len(panel_orphans) + len(unknown_list)

        hint_parts = []
        if panel_orphans:
            hint_parts.append(
                f"Detected {len(panel_orphans)} unnamed orphan instance(s) created during panel startup; "
                "use 'Unassign This Only' to reclaim safely."
            )
        if external_list:
            ext_names = ", ".join(s["external_name"] or "?" for s in external_list)
            hint_parts.append(
                f"Detected {len(external_list)} external project session(s) ({ext_names}); read-only display, never unassigned."
            )
        if unknown_list:
            hint_parts.append(
                f"Found {len(unknown_list)} unrecognized instance(s) ([?]: active on account, absent from panel registry). "
                "Possibly owned by another project or workstation; displayed for manual review only, never unassigned."
            )

        running = bool(sess)
        running_basis = "colab sessions non-empty" if sess else "colab sessions empty"
        if not sess:
            latest = self.db.latest_usage()
            last_change = parse_iso(self.db.last_event_ts(("session_appeared", "session_gone")))
            if (
                latest
                and latest["source"] == "colab usage"
                and (latest["assignments"] or 0) > 0
                and (last_change is None or parse_iso(latest["measured_at"]) >= last_change)
                and (now_dt - parse_iso(latest["measured_at"])).total_seconds() <= self.usage_stale_sec
            ):
                running = True
                running_basis = (
                    f"colab usage Active assignments={latest['assignments']} ({latest['measured_at']}), while sessions list is empty"
                )
                if latest["reported_rate_ccu_per_hour"] is not None:
                    rate = float(latest["reported_rate_ccu_per_hour"])
                    rate_source, est = f"colab usage measured rate ({latest['measured_at']})", False

        return {
            "measured_at": self.last_poll_at,
            "sessions": sess,
            "running": running,
            "running_basis": running_basis,
            "rate_ccu_per_hour": rate,
            "rate_source": rate_source,
            "rate_is_estimate": est,
            "orphan_count": non_panel_count,
            "orphan_hint": " ".join(hint_parts) if hint_parts else None,
            "error": None,
            "source": self.source_label,
        }

    def usage_payload(self) -> dict:
        latest = self.db.latest_usage()
        sp = self.sessions_payload()
        rate = sp.get("rate_ccu_per_hour")
        base = {
            "balance_ccu": None,
            "rate_ccu_per_hour": rate,
            "rate_source": sp.get("rate_source") or ("Session state unknown: " + (sp.get("error") or "")),
            "rate_is_estimate": sp.get("rate_is_estimate", True) if rate is not None else True,
            "reported_rate_ccu_per_hour": None,
            "assignments": None,
            "measured_at": None,
            "source": "mock" if self.adapter.kind == "mock" else "colab usage",
            "stale": True,
        }
        if not latest:
            return base
        measured = parse_iso(latest["measured_at"])
        age = (datetime.now(TZ) - measured).total_seconds() if measured else None
        last_change = parse_iso(self.db.last_event_ts(("session_appeared", "session_gone")))
        stale = (
            age is None
            or age > self.usage_stale_sec
            or (last_change is not None and measured is not None and last_change > measured)
        )
        base.update(
            balance_ccu=latest["balance_ccu"],
            reported_rate_ccu_per_hour=latest["reported_rate_ccu_per_hour"],
            assignments=latest["assignments"],
            measured_at=latest["measured_at"],
            source=latest["source"],
            stale=bool(stale),
        )
        return base

    def status_payload(self) -> dict:
        tasks_summary = self.tasks.tasks_summary_payload()
        drive_summary = self.drive.sse_summary_payload()
        studio_summary = self.studio.sse_summary_payload()
        return {
            "sessions": self.sessions_payload(),
            "usage": self.usage_payload(),
            "power": self.power.state_payload(),
            "tasks_summary": tasks_summary,
            "active_task_run": tasks_summary.get("active_run"),
            "drive": drive_summary,
            "drive_jobs": drive_summary.get("jobs") or [],
            "studio": studio_summary,
        }

    def broadcast(self):
        if not self.subs:
            return
        payload = self.status_payload()
        for q in list(self.subs):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(payload)

    # ------------------------------------------------------------ Polling (two-miss verified_zero)
    @staticmethod
    def _key(name, endpoint) -> str:
        return f"ep:{endpoint}" if endpoint else f"name:{name}"

    async def poll_once(self) -> dict:
        async with self.poll_lock:
            try:
                listing: list[SessionInfo] = await asyncio.to_thread(self.adapter.sessions)
            except ColabError as exc:
                self.sessions_error = exc.message
                self.last_poll_at = now_iso()
                if self._last_error_logged != exc.message:
                    self._last_error_logged = exc.message
                    self.db.add_event("colab_error", f"colab sessions failed: {exc.message}")
                    log.warning("colab sessions failed: %s", exc.message)
                self.broadcast()
                return self.sessions_payload()

            ts = now_iso()
            self.last_poll_at = ts
            if self.sessions_error is not None:
                self.db.add_event("colab_recovered", "colab sessions recovered")
            self.sessions_error = None
            self._last_error_logged = None

            self.refresh_config_if_changed()
            ext_map = scan_external_sessions(
                self.cfg.get("external_session_configs"),
                own_config_path=self.colab_config,
            )

            open_rows_list = self.db.open_sessions()
            by_key = {self._key(r["name"], r["endpoint"]): r for r in open_rows_list}
            by_name = {r["name"]: r for r in open_rows_list if r.get("name")}

            matched_row_ids: set[int] = set()
            gone_rows: list[dict] = []
            appeared_any = False

            for s in listing:
                k = self._key(s.name, s.endpoint)
                r = by_key.get(k)
                if r is None and s.name and s.name in by_name:
                    r = by_name[s.name]
                if r is not None:
                    matched_row_ids.add(r["id"])
                    self.db.touch_session(r["id"], ts, s.name, s.accelerator, s.orphan, s.shape, s.endpoint)
                else:
                    new_id = self.db.insert_session(
                        s.name, s.accelerator, s.endpoint, s.orphan, self.source_label, ts, s.shape
                    )
                    matched_row_ids.add(new_id)
                    appeared_any = True
                    ext_name = ext_map.get(s.endpoint) if s.endpoint else None
                    if s.name:
                        label = f"[{s.name}]"
                    elif ext_name:
                        label = f"[external:{ext_name}]"
                    elif self.db.is_panel_known_orphan(s.endpoint):
                        label = "[? panel orphan]"
                    else:
                        label = "[?] unrecognized"
                    self.db.add_event(
                        "session_appeared",
                        f"Session appeared: {label} {s.accelerator} {s.endpoint or ''}".strip(),
                        {"name": s.name, "accelerator": s.accelerator, "endpoint": s.endpoint, "orphan": s.orphan},
                        ts=ts,
                    )
                    if s.orphan and not ext_name:
                        if self.db.is_panel_known_orphan(s.endpoint):
                            self.db.add_event(
                                "panel_orphan_detected",
                                f"Detected panel-created orphan [?] {s.accelerator} {s.endpoint or ''} (eligible for single-endpoint unassign)".strip(),
                                {"endpoint": s.endpoint, "panel_orphan": True},
                                ts=ts,
                            )
                        else:
                            self.db.add_event(
                                "orphan_detected",
                                f"Detected unrecognized instance [?] {s.accelerator} {s.endpoint or ''} "
                                "(possibly external): alert only, not unassigned".strip(),
                                {"endpoint": s.endpoint, "panel_orphan": False},
                                ts=ts,
                            )

            # Require two consecutive missing polls before marking verified_zero
            for r in open_rows_list:
                if r["id"] in matched_row_ids:
                    continue
                streak = self.db.increment_missing_streak(r["id"])
                if streak >= 2:
                    gone_rows.append(r)
                    self.db.end_session(r["id"], ts, verified_gone=True, verified_zero=True)
                    label = f"[{r['name']}]" if r["name"] else "[?] unrecognized"
                    self.db.add_event(
                        "session_gone",
                        f"Session ended: {label} {r['accelerator']} {r['endpoint'] or ''} "
                        "(absent for two consecutive polls, verified_zero)".strip(),
                        {
                            "name": r["name"],
                            "endpoint": r["endpoint"],
                            "verified_gone": True,
                            "verified_zero": True,
                        },
                        ts=ts,
                    )

            self.current = self.db.open_sessions()

            if gone_rows:
                self._handle_passive_gone_sessions(gone_rows, ts)
            if appeared_any and self.post_start_usage_wait > 0:
                self._schedule_post_start_usage(
                    self.post_start_usage_wait,
                    f"{int(self.post_start_usage_wait)}s after session appeared",
                )

            self.broadcast()
            return self.sessions_payload()

    def _handle_passive_gone_sessions(self, gone_rows: list[dict], verified_zero_at: str):
        """Handle sessions that disappeared without a manual stop action (e.g., watchdog auto-shutdown):
        - If managed by this panel without an active shutdown job, enqueue a persistent post_stop_checks job;
        - Otherwise schedule an independent delayed post-stop usage refresh.
        """
        pending_checks = self.db.pending_post_stop_checks()
        running_stops = self.db.running_shutdown_jobs()
        covered_names = {c["session_name"] for c in pending_checks if c.get("session_name")} | {
            j["session_name"] for j in running_stops if j.get("session_name")
        }
        covered_eps = {c["endpoint"] for c in pending_checks if c.get("endpoint")} | {
            j["endpoint"] for j in running_stops if j.get("endpoint")
        }

        need_plain_usage_refresh = False
        for r in gone_rows:
            r_name = r.get("name")
            r_ep = r.get("endpoint")
            if (r_name and r_name in covered_names) or (r_ep and r_ep in covered_eps):
                continue

            ms = self.db.get_managed_session(r_name) if r_name else None
            if ms and ms.get("status") == "running":
                self.power._cancel_auto_stop(r_name)
                self.power._cancel_heartbeat(r_name)
                self.db.update_managed_session_fields(r_name, status="stopped")
                wait_sec = float(self.post_stop_usage_wait)
                due_iso = (datetime.now(TZ) + timedelta(seconds=wait_sec)).isoformat(timespec="milliseconds")
                chk_id = self.db.create_post_stop_check(
                    shutdown_job_id=None,
                    session_name=r_name,
                    endpoint=r_ep or ms.get("endpoint"),
                    accelerator=ms.get("accelerator") or r.get("accelerator") or "G4",
                    started_at=ms.get("started_at"),
                    stopped_at=verified_zero_at,
                    verified_zero_at=verified_zero_at,
                    due_at=due_iso,
                    wait_sec=wait_sec,
                    baseline_balance_ccu=ms.get("pre_balance_ccu"),
                )
                self.power._spawn_post_stop_check_task(chk_id)
            else:
                need_plain_usage_refresh = True

        if need_plain_usage_refresh:
            self._schedule_independent_post_stop_usage(self.post_stop_usage_wait)

    async def _poll_loop(self):
        loop = asyncio.get_running_loop()
        while True:
            t0 = loop.time()
            self._poll_wake_event.clear()
            try:
                await self.poll_once()
            except Exception:
                log.exception("Poll loop exception")
            target_interval = self.current_poll_interval()
            sleep_sec = max(0.2, target_interval - (loop.time() - t0))
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._poll_wake_event.wait(), timeout=sleep_sec)

    # ------------------------------------------------------------ Usage Refresh & Delayed Checks
    async def refresh_usage(self, reason: str) -> dict:
        async with self.usage_lock:
            try:
                u = await asyncio.to_thread(self.adapter.usage)
            except ColabError as exc:
                self.db.add_event("usage_error", f"Usage refresh failed ({reason}): {exc.message}")
                raise
            self.db.add_usage(u.balance_ccu, u.reported_rate_ccu_per_hour, u.assignments, u.source)
            if u.source == "mock":
                text = f"Usage check ({reason}): mock simulated balance {u.balance_ccu} (not real billing data)"
            else:
                rate = "" if u.reported_rate_ccu_per_hour is None else f", usage rate {u.reported_rate_ccu_per_hour}/hr"
                text = f"Usage check ({reason}): measured {u.balance_ccu} CCU{rate} (colab usage)"
            self.db.add_event("usage_measured", text)
        self.broadcast()
        return self.usage_payload()

    def _schedule_independent_post_stop_usage(self, wait: float):
        """Independent delayed usage check after passive session exit (never cancelled by post-start checks)."""
        async def _job():
            await asyncio.sleep(max(0.0, wait))
            with contextlib.suppress(ColabError):
                await self.refresh_usage(f"{int(wait)}s after session exit")

        t = asyncio.create_task(_job())
        self._passive_gone_usage_tasks.add(t)
        t.add_done_callback(self._passive_gone_usage_tasks.discard)

    def _schedule_post_start_usage(self, wait: float, reason: str):
        """Post-start usage check 30s after a session appears (isolated from post-stop checks)."""
        if self._post_start_usage_task and not self._post_start_usage_task.done():
            self._post_start_usage_task.cancel()

        async def _job():
            await asyncio.sleep(wait)
            with contextlib.suppress(ColabError):
                await self.refresh_usage(reason)

        self._post_start_usage_task = asyncio.create_task(_job())

    # ------------------------------------------------------------ Lifecycle
    async def start(self):
        self._loop = asyncio.get_running_loop()
        self.db.ensure_open()
        import_seed_if_changed(self.db, self.seed_path)
        if self.probe is None:
            self.probe = await self._probe()
        self.db.add_event("panel_start", f"Workbench started: {self.mode} mode ({self.mode_reason})")
        self.current = self.db.open_sessions()
        if self.startup_usage:
            async def _startup_usage():
                with contextlib.suppress(ColabError):
                    await self.refresh_usage("startup")
            self._tasks.append(asyncio.create_task(_startup_usage()))
        # Recover unfinished managed sessions and pending post-stop billing checks
        await self.power.recover_on_startup()
        # Recover interrupted running/starting production tasks and run records
        await asyncio.to_thread(self.tasks.recover_on_startup)
        # Recover interrupted Drive sync jobs and check cloud-sync directory risk
        await asyncio.to_thread(self.drive.recover_on_startup)
        # Recover interrupted Studio image batches
        await asyncio.to_thread(self.studio.recover_on_startup)
        # Auto-seed interactive mock showcase data on fresh demo launch
        if self.mode == "mock" and self.auto_seed_demo:
            await asyncio.to_thread(self.studio.seed_demo_showcase_if_empty)
        self._tasks.append(asyncio.create_task(self._poll_loop()))

    async def _probe(self) -> dict:
        exe = getattr(self.adapter, "exe", None)
        if self.adapter.kind == "mock":
            return {
                "available": False,
                "version": None,
                "exe": None,
                "blocked": False,
                "error": "Mock mode: colab CLI probe skipped",
            }
        try:
            v = await asyncio.to_thread(self.adapter.version)
            return {"available": True, "version": v, "exe": exe, "blocked": False, "error": None}
        except ColabError as exc:
            return {
                "available": False,
                "version": None,
                "exe": exe,
                "blocked": exc.blocked,
                "error": exc.message,
            }

    async def stop(self):
        await asyncio.to_thread(self.studio.shutdown)
        await asyncio.to_thread(self.tasks.shutdown)
        await self.power.shutdown_manager()
        self._loop = None
        if self._post_start_usage_task and not self._post_start_usage_task.done():
            self._post_start_usage_task.cancel()
        for pt in list(self._passive_gone_usage_tasks):
            if not pt.done():
                pt.cancel()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks + ([self._post_start_usage_task] if self._post_start_usage_task else []) + list(self._passive_gone_usage_tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        for q in list(self.subs):
            with contextlib.suppress(Exception):
                q.put_nowait(None)

    def env_payload(self) -> dict:
        colab = dict(self.probe or {})
        blocked = getattr(self.adapter, "blocked_error", None)
        if blocked:
            colab.update(available=False, blocked=True, error=blocked)
        colab.setdefault("available", False)
        colab.setdefault("version", None)
        colab.setdefault("error", None)
        return {
            "host": self.host_alias,
            "colab": colab,
            "scripts_rev": "r2/r3/r4",
            "ffmpeg": ffmpeg_available(self.cfg),
            "mode": self.mode,
            "mode_reason": self.mode_reason,
            "colab_config": self.colab_config,
            "poll_interval_sec": self.current_poll_interval(),
            "data_dir_sync_warning": detect_cloud_sync_dir(self.data_dir),
        }


async def _read_optional_json(request: Request) -> dict:
    try:
        raw = await request.body()
        if not raw or not raw.strip():
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise HTTPException(422, "JSON request body must be an object")
        return data
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(422, f"Invalid JSON request body: {exc}")


def create_app(
    mode: str = "mock",
    mode_reason: str = "",
    adapter: ColabAdapter | None = None,
    colab_probe: dict | None = None,
    data_dir: str | None = None,
    db_path: str | None = None,
    seed_path: str | None = None,
    static_dir: str | None = None,
    poll_interval: float | None = None,
    idle_poll_interval: float | None = None,
    post_stop_usage_wait: float | None = None,
    startup_usage: bool = True,
    port: int | None = None,
    auto_seed_demo: bool = False,
) -> FastAPI:
    data_dir = data_dir or DEFAULT_DATA_DIR
    os.makedirs(data_dir, exist_ok=True)
    cfg = load_panel_config(data_dir)
    colab_config = os.path.join(data_dir, "colab_sessions.json")
    if adapter is None:
        adapter = MockColab() if mode == "mock" else RealColab(None, colab_config, cfg=cfg)
    if db_path is None:
        db_path = os.path.join(data_dir, "panel_mock.db" if mode == "mock" else "panel.db")

    rates = dict(DEFAULT_RATES)
    rates.update(cfg.get("rates") or {})
    rate_sources = dict(DEFAULT_RATE_SOURCES)
    rate_sources.update(cfg.get("rate_sources") or {})
    db = DB(db_path)
    static_dir = static_dir or DEFAULT_STATIC_DIR

    eff_active_poll = (
        float(poll_interval)
        if poll_interval is not None
        else float(cfg.get("poll_interval_active_sec", 5.0))
    )
    eff_idle_poll = (
        float(idle_poll_interval)
        if idle_poll_interval is not None
        else float(cfg.get("poll_interval_idle_sec", IDLE_POLL_INTERVAL_SEC))
    )

    panel = Panel(
        mode=mode,
        mode_reason=mode_reason or f"{mode} mode",
        adapter=adapter,
        db=db,
        data_dir=data_dir,
        cfg=cfg,
        seed_path=seed_path or DEFAULT_SEED_PATH,
        probe=colab_probe,
        rates=rates,
        rate_sources=rate_sources,
        poll_interval=eff_active_poll,
        idle_poll_interval=eff_idle_poll,
        post_stop_usage_wait=(
            float(post_stop_usage_wait)
            if post_stop_usage_wait is not None
            else float(cfg.get("post_stop_usage_wait_sec", POST_STOP_USAGE_WAIT_SEC))
        ),
        usage_stale_sec=float(cfg.get("usage_stale_sec", USAGE_STALE_SEC)),
        post_start_usage_wait=float(cfg.get("post_start_usage_wait_sec", POST_START_USAGE_WAIT_SEC)),
        startup_usage=startup_usage,
        colab_config=colab_config,
        auto_seed_demo=bool(auto_seed_demo or os.environ.get("FRAMEGRID_DEMO_SEED") == "1"),
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        await panel.start()
        try:
            yield
        finally:
            await panel.stop()
            db.close()

    app = FastAPI(title="FrameGrid Studio", version=VERSION, lifespan=lifespan)
    app.state.panel = panel

    # ------------------------------------------------------------ Read Host Allowlist + Write 3-Layer Security Middleware
    @app.middleware("http")
    async def write_request_guard(request: Request, call_next):
        latest_cfg = panel.refresh_config_if_changed()
        method_up = request.method.upper()
        host_hdr = request.headers.get("host")
        if method_up in ("GET", "HEAD"):
            ok, reason, err_msg = _verify_read_host(host_hdr, cfg=latest_cfg)
            if not ok:
                return JSONResponse({"error": err_msg, "reason": reason}, status_code=403)
        else:
            cfg_for_write = latest_cfg
            host_norm = (host_hdr or "").strip().lower()
            m_v6 = _IPV6_LOOPBACK_HOST_RE.match(host_norm)
            if m_v6:
                v6_port_str = m_v6.group(1)
                server_scope = request.scope.get("server")
                eff_port = port
                if eff_port is None and server_scope and len(server_scope) >= 2:
                    srv_host = str(server_scope[0] or "").strip().lower()
                    srv_port = server_scope[1]
                    if srv_host not in ("", "testserver") and isinstance(srv_port, int) and srv_port > 0:
                        eff_port = srv_port
                if v6_port_str is None or (1 <= int(v6_port_str) <= 65535 and (eff_port is None or int(v6_port_str) == eff_port)):
                    cfg_for_write = dict(latest_cfg)
                    cfg_for_write["allowed_hosts"] = list(latest_cfg.get("allowed_hosts") or []) + [host_norm]
                    cfg_for_write["allowed_origins"] = list(latest_cfg.get("allowed_origins") or []) + [f"http://{host_norm}"]
            ok, reason, err_msg = verify_write_request(
                method=request.method,
                host_header=host_hdr,
                origin_header=request.headers.get("origin"),
                panel_header=request.headers.get("x-colab-panel"),
                server_scope=request.scope.get("server"),
                configured_port=port,
                cfg=cfg_for_write,
            )
            if not ok:
                return JSONResponse({"error": err_msg, "reason": reason}, status_code=403)
        return await call_next(request)

    # ------------------------------------------------------------ Core Observation & Power API
    @app.get("/api/health")
    async def health():
        return {"ok": True, "mode": panel.mode, "version": VERSION, "mode_reason": panel.mode_reason}

    @app.get("/api/env")
    async def env():
        return panel.env_payload()

    @app.get("/api/usage")
    async def usage():
        return panel.usage_payload()

    @app.get("/api/usage/history")
    async def usage_history(limit: int = Query(100, ge=1, le=1000)):
        return {"snapshots": panel.db.usage_history(limit)}

    @app.post("/api/usage/refresh")
    async def usage_refresh():
        try:
            return await panel.refresh_usage("manual usage refresh")
        except ColabError as exc:
            return JSONResponse({"error": exc.message, "blocked": exc.blocked}, status_code=502)

    @app.get("/api/sessions")
    async def sessions():
        p = panel.sessions_payload()
        if p.get("error"):
            return JSONResponse(p, status_code=502)
        return p

    @app.get("/api/sessions/history")
    async def sessions_history(limit: int = Query(100, ge=1, le=1000)):
        rows = panel.db.session_history(limit)
        for r in rows:
            r["orphan"] = bool(r["orphan"])
            r["verified_gone"] = bool(r["verified_gone"])
            r["verified_zero"] = bool(r.get("verified_zero", r["verified_gone"]))
            r["missing_streak"] = int(r.get("missing_streak") or 0)
        return {"sessions": rows}

    # ------------------------------------------------------------ Power Control & Orphan Unassign Routes
    @app.get("/api/power/state")
    async def power_state():
        return panel.power.state_payload()

    @app.post("/api/power/preflight")
    async def power_preflight(request: Request):
        body = await _read_optional_json(request)
        acc = str(body.get("accelerator") or request.query_params.get("accelerator") or "G4")
        try:
            return await panel.power.preflight(accelerator=acc)
        except ColabError as exc:
            return JSONResponse({"error": exc.message, "blocked": exc.blocked}, status_code=502)

    @app.post("/api/power/on")
    async def power_on(request: Request):
        body = await _read_optional_json(request)
        try:
            job = await panel.power.start_power_on(body)
            return {"power_on": job}
        except PowerActionError as exc:
            return JSONResponse({"error": exc.message}, status_code=exc.status_code)
        except ColabError as exc:
            return JSONResponse({"error": exc.message, "blocked": exc.blocked}, status_code=502)

    @app.post("/api/sessions/{session_name}/stop")
    async def session_stop(session_name: str, request: Request):
        body = await _read_optional_json(request)
        try:
            shutdown = await panel.power.stop_session(
                session_name,
                trigger="manual",
                wait=bool(body.get("wait", False)),
                usage_wait_sec=body.get("usage_wait_sec"),
                verify_interval_sec=body.get("verify_interval_sec"),
            )
            return {"shutdown": shutdown}
        except PowerActionError as exc:
            return JSONResponse({"error": exc.message}, status_code=exc.status_code)
        except ColabError as exc:
            return JSONResponse({"error": exc.message, "blocked": exc.blocked}, status_code=502)

    @app.post("/api/power/stop")
    async def power_stop_alias(request: Request):
        body = await _read_optional_json(request)
        sname = str(body.get("session_name") or "").strip()
        if not sname:
            return JSONResponse({"error": "Missing session_name"}, status_code=422)
        try:
            shutdown = await panel.power.stop_session(
                sname,
                trigger="manual",
                wait=bool(body.get("wait", False)),
                usage_wait_sec=body.get("usage_wait_sec"),
                verify_interval_sec=body.get("verify_interval_sec"),
            )
            return {"shutdown": shutdown}
        except PowerActionError as exc:
            return JSONResponse({"error": exc.message}, status_code=exc.status_code)
        except ColabError as exc:
            return JSONResponse({"error": exc.message, "blocked": exc.blocked}, status_code=502)

    @app.post("/api/sessions/orphan/unassign")
    async def orphan_unassign(request: Request):
        body = await _read_optional_json(request)
        ep = str(body.get("endpoint") or "").strip()
        if not ep:
            return JSONResponse({"error": "Missing endpoint"}, status_code=422)
        try:
            shutdown = await panel.power.unassign_orphan(
                ep,
                wait=bool(body.get("wait", False)),
                usage_wait_sec=body.get("usage_wait_sec"),
                verify_interval_sec=body.get("verify_interval_sec"),
            )
            return {"unassigned_endpoint": ep, "shutdown": shutdown}
        except PowerActionError as exc:
            return JSONResponse({"error": exc.message}, status_code=exc.status_code)
        except ColabError as exc:
            return JSONResponse({"error": exc.message, "blocked": exc.blocked}, status_code=502)

    # ------------------------------------------------------------ Compute Ledger & Timeline
    def _ledger_payload(
        status: dict,
        *,
        page: int | None = None,
        page_size: int | None = None,
        month_override: str | None = None,
    ) -> dict:
        rows = panel.db.ledger_entries()
        entries = []
        for r in rows:
            entries.append(
                {
                    "id": r["id"],
                    "date": r["date"],
                    "project": r["project"],
                    "machine": r["machine"],
                    "session": r["session"],
                    "ccu": r["ccu"],
                    "ccu_is_estimate": None if r["ccu_is_estimate"] is None else bool(r["ccu_is_estimate"]),
                    "usable_clips": r["usable_clips"],
                    "reruns": r["reruns"],
                    "unit_ccu_per_clip": r["unit_ccu_per_clip"],
                    "note": r["note"],
                    "source": r["source"],
                    "count_in_total": True if r.get("count_in_total") is None else bool(r["count_in_total"]),
                    "executor": r.get("executor"),
                }
            )
        try:
            extra = json.loads(panel.db.get_meta("seed_extra") or "{}")
        except ValueError:
            extra = {}
        month = (month_override or "").strip() or datetime.now(TZ).strftime("%Y-%m")
        month_rows = [
            e
            for e in entries
            if (e["date"] or "").startswith(month)
            and e["ccu"] is not None
            and e["count_in_total"]
            and e["ccu_is_estimate"] is False
        ]
        total = round(sum(e["ccu"] for e in month_rows), 4) if month_rows else None
        excluded = [
            e["id"]
            for e in entries
            if (e["date"] or "").startswith(month) and e["ccu"] is not None and e not in month_rows
        ]
        quota = extra.get("monthly_quota_ccu", MONTHLY_QUOTA_CCU)

        if page is None and page_size is None:
            out_entries = entries
            pagination = None
        else:
            eff_page = page if page is not None else 1
            eff_page_size = page_size if page_size is not None else 20
            sorted_entries = sorted(
                entries,
                key=lambda e: (str(e.get("date") or ""), _natural_id_key(e.get("id"))),
                reverse=True,
            )
            counted_rows = 0
            measured_sum = 0.0
            est_rows = 0
            other_rows = 0
            for e in entries:
                ccu_val = e["ccu"]
                is_est = e["ccu_is_estimate"]
                count_in = e["count_in_total"]
                if ccu_val is not None and is_est is False and count_in is not False:
                    counted_rows += 1
                    measured_sum += float(ccu_val)
                elif is_est is True and ccu_val is not None:
                    est_rows += 1
                else:
                    other_rows += 1
            total_entries = len(sorted_entries)
            total_pages = max(1, math.ceil(total_entries / eff_page_size))
            start_idx = (eff_page - 1) * eff_page_size
            out_entries = sorted_entries[start_idx : start_idx + eff_page_size]
            pagination = {
                "page": eff_page,
                "page_size": eff_page_size,
                "total_entries": total_entries,
                "total_pages": total_pages,
                "counted_rows": counted_rows,
                "measured_sum_ccu": round(measured_sum, 4),
                "est_rows": est_rows,
                "other_rows": other_rows,
            }

        return {
            "entries": out_entries,
            "pagination": pagination,
            "month": month,
            "month_total_ccu": total,
            "month_total_basis": f"Calendar month {month}; counts only entries with count_in_total=true and ccu_is_estimate=false",
            "month_total_excluded_ids": excluded,
            "monthly_quota_ccu": quota,
            "monthly_quota_source": extra.get("monthly_quota_source") or MONTHLY_QUOTA_SOURCE,
            "notes": extra.get("notes"),
            "balance_readings": extra.get("balance_readings") or [],
            "seed": {k: status.get(k) for k in ("exists", "imported", "count", "imported_at", "error")}
            | {"generated_at": extra.get("generated_at")},
        }

    @app.get("/api/ledger")
    async def ledger(
        page: int | None = Query(None, ge=1),
        page_size: int | None = Query(None, ge=1, le=200),
        month: str | None = Query(None),
    ):
        status = import_seed_if_changed(panel.db, panel.seed_path)
        return _ledger_payload(status, page=page, page_size=page_size, month_override=month)

    @app.post("/api/ledger/reseed")
    async def ledger_reseed():
        status = import_seed_if_changed(panel.db, panel.seed_path, force=True)
        if not status["exists"]:
            return JSONResponse({"error": f"Seed ledger not found: {panel.seed_path}", **_ledger_payload(status)}, status_code=404)
        if status.get("error"):
            return JSONResponse({"error": status["error"], **_ledger_payload(status)}, status_code=422)
        return _ledger_payload(status)

    @app.get("/api/timeline")
    async def timeline(limit: int = Query(50, ge=1, le=500)):
        return {"events": panel.db.events(limit)}

    @app.get("/api/stream")
    async def stream(request: Request):
        was_empty = len(panel.subs) == 0
        q: asyncio.Queue = asyncio.Queue(maxsize=20)
        panel.subs.add(q)
        if was_empty:
            # Wake poller immediately when first SSE subscriber connects
            panel.wake_poll()

        async def gen():
            try:
                yield _sse("status", panel.status_payload())
                while True:
                    try:
                        payload = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        payload = panel.status_payload()
                    if payload is None or await request.is_disconnected():
                        break
                    yield _sse("status", payload)
            finally:
                panel.subs.discard(q)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ------------------------------------------------------------ Mock-Only Simulation API
    if isinstance(adapter, MockColab):
        mock: MockColab = adapter

        @app.post("/api/mock/session")
        async def mock_add(request: Request):
            params: dict = dict(request.query_params)
            with contextlib.suppress(Exception):
                body = await request.json()
                if isinstance(body, dict):
                    params.update(body)
            orphan = _parse_bool_param(params.get("orphan"), default=False)
            panel_orphan = _parse_bool_param(params.get("panel_orphan"), default=False)
            try:
                info = mock.add(
                    str(params.get("accelerator", "CPU")),
                    params.get("name") or None,
                    bool(orphan or panel_orphan),
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc))
            except KeyError as exc:
                raise HTTPException(409, str(exc.args[0]))
            if panel_orphan and info.endpoint:
                panel.db.register_known_orphan(info.endpoint, power_job_id="mock-manual", accelerator=info.accelerator)
            payload = await panel.poll_once()
            return {"added": vars(info), "sessions": payload}

        @app.delete("/api/mock/session/{name}")
        async def mock_delete(name: str, verify_twice: bool = Query(True)):
            if not mock.remove(name):
                raise HTTPException(404, f"Mock session not found: {name}")
            payload = await panel.poll_once()
            if verify_twice:
                payload = await panel.poll_once()
            return {"removed": name, "sessions": payload}

        @app.post("/api/mock/behavior")
        async def mock_behavior(request: Request):
            body = await _read_optional_json(request)
            try:
                state = mock.configure_behavior(
                    new_behavior=body.get("new_behavior"),
                    ccu_burn=body.get("ccu_burn"),
                    bootstrap_polls=body.get("bootstrap_polls"),
                    balance_ccu=body.get("balance_ccu"),
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc))
            return {"mock_behavior": state}

    # ------------------------------------------------------------ Production Tasks API
    def _task_err_response(exc: TaskError) -> JSONResponse:
        return JSONResponse(
            {"error": exc.message, "reason": exc.code, "detail": exc.detail},
            status_code=exc.status_code,
        )

    @app.get("/api/tasks")
    async def tasks_list(status: str | None = Query(None)):
        try:
            return await asyncio.to_thread(panel.tasks.list_tasks, status)
        except TaskError as exc:
            return _task_err_response(exc)

    @app.get("/api/tasks/templates")
    async def tasks_templates():
        try:
            return await asyncio.to_thread(panel.tasks.list_templates)
        except TaskError as exc:
            return _task_err_response(exc)

    @app.post("/api/tasks")
    async def tasks_create(request: Request):
        body = await _read_optional_json(request)
        try:
            res = await asyncio.to_thread(panel.tasks.create_task, body)
            panel.broadcast()
            return res
        except TaskError as exc:
            return _task_err_response(exc)

    @app.post("/api/tasks/reorder")
    async def tasks_reorder(request: Request):
        body = await _read_optional_json(request)
        ordered_ids = body.get("ordered_ids")
        try:
            res = await asyncio.to_thread(panel.tasks.reorder_tasks, ordered_ids)
            panel.broadcast()
            return res
        except TaskError as exc:
            return _task_err_response(exc)

    @app.post("/api/tasks/estimate-preview")
    async def tasks_estimate_preview(request: Request):
        body = await _read_optional_json(request)
        try:
            return await asyncio.to_thread(panel.tasks.estimate_preview, body)
        except TaskError as exc:
            return _task_err_response(exc)

    @app.get("/api/tasks/{task_id}")
    async def tasks_detail(task_id: str):
        try:
            return await asyncio.to_thread(panel.tasks.get_task_detail, task_id)
        except TaskError as exc:
            return _task_err_response(exc)

    @app.put("/api/tasks/{task_id}/config")
    async def tasks_update_config(task_id: str, request: Request):
        body = await _read_optional_json(request)
        try:
            res = await asyncio.to_thread(panel.tasks.update_task_config, task_id, body)
            panel.broadcast()
            return res
        except TaskError as exc:
            return _task_err_response(exc)

    @app.delete("/api/tasks/{task_id}")
    async def tasks_delete(task_id: str):
        try:
            res = await asyncio.to_thread(panel.tasks.delete_task, task_id)
            panel.broadcast()
            return res
        except TaskError as exc:
            return _task_err_response(exc)

    @app.post("/api/tasks/{task_id}/self-check")
    async def tasks_self_check(task_id: str):
        try:
            res = await asyncio.to_thread(panel.tasks.run_self_check, task_id)
            panel.broadcast()
            return res
        except TaskError as exc:
            return _task_err_response(exc)

    @app.post("/api/tasks/{task_id}/approve")
    async def tasks_approve(task_id: str, request: Request):
        body = await _read_optional_json(request)
        try:
            res = await asyncio.to_thread(panel.tasks.approve_task, task_id, body)
            panel.broadcast()
            return res
        except TaskError as exc:
            return _task_err_response(exc)

    @app.post("/api/tasks/{task_id}/revoke-approval")
    async def tasks_revoke_approval(task_id: str, request: Request):
        body = await _read_optional_json(request)
        reason = str(body.get("reason") or "manual_revoked")
        try:
            res = await asyncio.to_thread(panel.tasks.revoke_approval, task_id, reason)
            panel.broadcast()
            return res
        except TaskError as exc:
            return _task_err_response(exc)

    @app.post("/api/tasks/{task_id}/run")
    async def tasks_run(task_id: str, request: Request):
        body = await _read_optional_json(request)
        wait_flag = bool(body.get("wait", False))
        try:
            res = await asyncio.to_thread(panel.tasks.start_run, task_id, wait=wait_flag)
            panel.broadcast()
            panel.wake_poll()
            return res
        except TaskError as exc:
            return _task_err_response(exc)

    @app.post("/api/tasks/{task_id}/pause-after-shot")
    async def tasks_pause_after_shot(task_id: str):
        try:
            res = await asyncio.to_thread(panel.tasks.pause_after_shot, task_id)
            panel.broadcast()
            return res
        except TaskError as exc:
            return _task_err_response(exc)

    @app.post("/api/tasks/{task_id}/abort")
    async def tasks_abort(task_id: str):
        try:
            res = await asyncio.to_thread(panel.tasks.abort_run, task_id)
            panel.broadcast()
            panel.wake_poll()
            return res
        except TaskError as exc:
            return _task_err_response(exc)

    @app.post("/api/tasks/{task_id}/resume-remaining")
    async def tasks_resume_remaining(task_id: str):
        try:
            res = await asyncio.to_thread(panel.tasks.prepare_resume_remaining_shots, task_id)
            panel.broadcast()
            return res
        except TaskError as exc:
            return _task_err_response(exc)

    # ------------------------------------------------------------ QC Review & Final Delivery API
    app.include_router(create_qc_router(panel.db, panel.tasks, panel.power, lambda: panel.cfg, drive=panel.drive))

    # ------------------------------------------------------------ Media Assets, Precheck & Cloud Drive API
    app.include_router(create_drive_router(panel.drive))

    # ------------------------------------------------------------ Studio Image Gen, Prompt Compiler & 2D Node Canvas API
    app.include_router(create_studio_router(panel.studio))

    # ------------------------------------------------------------ Frontend Pages & Static Assets
    def _page(fname: str):
        path = os.path.join(static_dir, fname)
        if os.path.isfile(path):
            return FileResponse(path, media_type="text/html; charset=utf-8")
        return HTMLResponse(f"<p>Frontend page {fname} is not available in static directory.</p>", status_code=503)

    @app.get("/", include_in_schema=False)
    async def page_overview():
        return _page("overview.html")

    @app.get("/ledger", include_in_schema=False)
    async def page_ledger():
        return _page("ledger.html")

    @app.get("/tasks", include_in_schema=False)
    async def page_tasks():
        return _page("tasks.html")

    @app.get("/tasks/{task_id}/edit", include_in_schema=False)
    async def page_task_edit(task_id: str):
        return _page("task_edit.html")

    @app.get("/tasks/{task_id}", include_in_schema=False)
    async def page_task_run(task_id: str):
        return _page("task_run.html")

    @app.get("/review", include_in_schema=False)
    async def page_review():
        return _page("review.html")

    @app.get("/assets", include_in_schema=False)
    async def page_assets():
        return _page("assets.html")

    @app.get("/canvas", include_in_schema=False)
    async def page_canvas():
        return _page("canvas.html")

    @app.get("/canvas/{canvas_id}", include_in_schema=False)
    async def page_canvas_detail(canvas_id: str):
        return _page("canvas.html")

    @app.get("/m", include_in_schema=False)
    async def page_phone_home():
        return _page("phone_home.html")

    @app.get("/m/power", include_in_schema=False)
    async def page_phone_power():
        return _page("phone_home.html")

    @app.get("/m/approve", include_in_schema=False)
    async def page_phone_approve_index():
        return _page("phone_approve.html")

    @app.get("/m/tasks/{task_id}/approve", include_in_schema=False)
    async def page_phone_task_approve(task_id: str):
        return _page("phone_approve.html")

    @app.get("/m/review", include_in_schema=False)
    async def page_phone_review_index():
        return _page("phone_review.html")

    @app.get("/m/tasks/{task_id}/review", include_in_schema=False)
    async def page_phone_task_review(task_id: str):
        return _page("phone_review.html")

    app.mount("/static", StaticFiles(directory=static_dir, check_dir=False), name="static")
    return app
