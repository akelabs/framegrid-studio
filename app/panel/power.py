"""Remote GPU power lifecycle coordinator (PowerManager).

Responsibilities:
1. Power-on preflight and provisioning (power_on):
   - Measure colab usage and colab sessions before booting to record baseline CCU balance and preexisting instances.
   - Support G4 / CPU, session naming, max_minutes cap (default 90 min), remote watchdog, and ComfyUI bootstrap.
   - When booting standalone without bound tasks, set --watchdog-queue-idle-timeout-sec to max_minutes * 60 while
     preserving 15-minute disconnect release (900s) and hard uptime cap ((max_minutes + 15) * 60).
   - On failure or timeout, scan and reclaim newly created residual instances before retrying (up to 3 attempts),
     followed by late-arrival orphan rechecks after final failure.
   - Reuse read-only h3/g4_bootstrap_and_comfy.py for remote watchdog and ComfyUI startup; write temporary remote
     helper scripts under <data_dir>/power_scripts/ without modifying h3/.
2. Three-step shutdown state machine (stop_session) and targeted orphan unassign (unassign_orphan):
   - Step 1: Send colab stop (or single-endpoint unassign for panel-created orphans).
   - Step 2: Confirm target session/endpoint is absent in two consecutive colab sessions polls (verified_zero),
     retrying stop with single-endpoint fallback if still present.
   - Step 3: Launch an independent persistent post_stop_checks timer isolated from 30s active-session polling,
     measure colab usage delta, and write to the ledger and events timeline.
3. Strict orphan authorization:
   - Only allow unassigning unnamed orphans registered in panel_known_orphans during this workbench's power-on;
     preexisting [?] sessions or external configs always return 403.
4. Independent deadline auto-stop and crash/restart recovery (recover_on_startup):
   - Auto-stop timers run independently of polling intervals.
   - On startup, recover running panel sessions, restore remaining auto-stop timers, watchdog heartbeats,
     and pending post-stop reconciliation checks.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import math
import os
import re
import tarfile
import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable

from .colab_adapter import ColabError, RealColab, SessionInfo
from .config import (
    read_session_endpoints_only,
    resolve_bootstrap_config,
    resolve_h3_dir,
    scan_external_sessions,
)
from .db import TZ, now_iso, parse_iso

if TYPE_CHECKING:
    from .main import Panel

log = logging.getLogger("panel.power")

_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
FORMAL_POST_STOP_WAIT_SEC = 180.0
DEFAULT_ZERO_LAG_RECHECK_WAIT_SEC = 900.0
DEFAULT_BOOTSTRAP_BUFFER_MINUTES = 6.0
_UNKNOWN_ACC_VALUES = frozenset({"", "?", "UNKNOWN", "NONE", "N/A"})

DEFAULT_POWER_OPTIONS = {
    "accelerator": "G4",
    "max_minutes": 90,
    "watchdog": True,
    "run_approved_tasks": False,
    "bootstrap_comfy": False,
    "bootstrap_mode": "none",
}
VALID_BOOTSTRAP_MODES = frozenset({"none", "image", "video"})


class PowerActionError(Exception):
    """Power lifecycle validation or authorization error with explicit HTTP status code."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class PowerValidationError(PowerActionError):
    """Pre-allocation validation error (HTTP 422) raised before provisioning any remote runtime."""

    def __init__(self, message: str):
        super().__init__(422, message)


def default_session_name(accelerator: str = "G4") -> str:
    prefix = (accelerator or "g4").strip().lower()
    stamp = datetime.now(TZ).strftime("%m%d-%H%M%S")
    return f"{prefix}-{stamp}"


class PowerManager:
    def __init__(self, panel: "Panel"):
        self.panel = panel
        self.db = panel.db
        self.scripts_dir = os.path.join(panel.data_dir, "power_scripts")
        os.makedirs(self.scripts_dir, exist_ok=True)

        self._power_lock = asyncio.Lock()
        self._ledger_settle_lock = asyncio.Lock()
        self._active_power_task: asyncio.Task | None = None
        self._active_power_job: dict | None = self.db.latest_power_job()

        self._shutdown_tasks: dict[str, asyncio.Task] = {}
        self._shutdown_jobs: dict[str, dict] = {}
        self._usage_check_tasks: dict[int, asyncio.Task] = {}
        self._lag_recheck_tasks: dict[int, asyncio.Task] = {}
        self._auto_stop_tasks: dict[str, asyncio.Task] = {}
        self._heartbeat_tasks: dict[str, asyncio.Task] = {}
        self._bg_tasks: set[asyncio.Task] = set()

        self._approved_tasks_provider: Callable[[], list[dict]] | None = None
        self._run_approved_tasks_callback: Callable[[str], Any] | None = None
        self._idle_skip_notices: dict[str, str] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def _capture_loop(self):
        """Capture the running main event loop so sync/worker threads can schedule async reconciliation tasks."""
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass

    @property
    def mode(self) -> str:
        return self.panel.adapter.kind

    @property
    def cfg(self) -> dict:
        return self.panel.cfg

    def _allow_dev_overrides(self) -> bool:
        return self.mode == "mock" or bool(self.cfg.get("dev_overrides"))

    def _formal_or_override_wait_sec(self, requested: float | None = None) -> float:
        if self._allow_dev_overrides():
            if requested is not None:
                return max(0.0, float(requested))
            return max(0.0, float(self.panel.post_stop_usage_wait))
        return FORMAL_POST_STOP_WAIT_SEC

    def _formal_or_override_verify_sec(self, requested: float | None = None) -> float:
        default_verify = 0.05 if self.mode == "mock" else 2.0
        if self._allow_dev_overrides():
            if requested is not None:
                return max(0.0, float(requested))
            return max(0.0, float(self.cfg.get("stop_verify_interval_sec", default_verify)))
        return default_verify

    def _zero_lag_recheck_wait_sec(self) -> float:
        raw = self.cfg.get("zero_lag_recheck_wait_sec", DEFAULT_ZERO_LAG_RECHECK_WAIT_SEC)
        try:
            return max(1.0, float(raw))
        except (TypeError, ValueError):
            return DEFAULT_ZERO_LAG_RECHECK_WAIT_SEC

    def set_approved_tasks_provider(self, fn: Callable[[], list[dict]] | None):
        """Register provider returning the list of approved tasks."""
        self._approved_tasks_provider = fn

    def set_run_approved_tasks_callback(self, fn: Callable[[str], Any] | None):
        """Register callback invoked with session_name to trigger approved tasks after boot."""
        self._run_approved_tasks_callback = fn

    # ------------------------------------------------------------ State Queries & Helpers
    def _track_task(self, task: asyncio.Task) -> asyncio.Task:
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _managed_task_session_endpoints(self) -> tuple[set[str], set[str]]:
        """Return active managed session names and endpoints from isolated sessions_config_path files to avoid misclassifying task machines as external."""
        names: set[str] = set()
        eps: set[str] = set()
        for m in self.db.active_managed_sessions():
            if m.get("session_name"):
                names.add(str(m["session_name"]))
            if m.get("endpoint"):
                eps.add(str(m["endpoint"]))
            cfg_p = m.get("sessions_config_path")
            if cfg_p and os.path.isfile(cfg_p):
                for s_name, s_ep in read_session_endpoints_only(cfg_p).items():
                    if s_name:
                        names.add(str(s_name))
                    if s_ep:
                        eps.add(str(s_ep))
        if self._active_power_job and self._active_power_job.get("status") == "running":
            if self._active_power_job.get("session_name"):
                names.add(str(self._active_power_job["session_name"]))
        return names, eps

    def _has_live_external_or_unknown(
        self,
        *,
        exclude_names: set[str] | None = None,
        exclude_eps: set[str] | None = None,
    ) -> bool:
        """Check whether any non-panel external or unknown live instance is currently active."""
        managed_names, managed_eps = self._managed_task_session_endpoints()
        if exclude_names:
            managed_names = managed_names | exclude_names
        if exclude_eps:
            managed_eps = managed_eps | exclude_eps
        own_eps = set(read_session_endpoints_only(self.panel.colab_config).values())
        ext_map = self._external_endpoints_set()
        for s in self.panel.current:
            if int(s.get("missing_streak") or 0) > 0:
                continue
            ep = s.get("endpoint")
            name = s.get("name")
            if (name and name in managed_names) or (ep and (ep in managed_eps or ep in own_eps)):
                continue
            owner = s.get("owner")
            if owner in ("external", "unknown"):
                return True
            if owner is None and ep and ep in ext_map:
                return True
        return False

    def observe_live_sessions(
        self,
        *,
        exclude_names: set[str] | None = None,
        exclude_eps: set[str] | None = None,
    ) -> bool:
        """Flag external concurrency overlap if external/unknown live sessions coexist with managed sessions or pending reconciliations."""
        self._capture_loop()
        has_ext = self._has_live_external_or_unknown(
            exclude_names=exclude_names,
            exclude_eps=exclude_eps,
        )
        if not has_ext:
            return False
        active_ms = self.db.active_managed_sessions()
        pending_chks = self.db.pending_post_stop_checks()
        if not active_ms and not pending_chks:
            return False
        changed1 = self.db.mark_active_sessions_external_overlap()
        changed2 = self.db.mark_pending_checks_external_overlap()
        if changed1 or changed2:
            self.db.add_event(
                "external_overlap_detected",
                "Detected external or unknown session coexisting with managed sessions or pending reconciliation; affected ledger entries will be marked estimated and excluded from totals",
                {"affected_sessions": changed1, "affected_checks": changed2},
            )
        return True

    def has_active_sessions(self) -> bool:
        """Return True if any managed session, active power-on job, or unverified panel runtime exists."""
        self.observe_live_sessions()
        if self.db.active_managed_sessions():
            return True
        if self._active_power_task and not self._active_power_task.done():
            return True
        for job in self._shutdown_jobs.values():
            if job.get("overall_status") == "running":
                s2 = job.get("steps", {}).get("step2_verify_zero", {}).get("status")
                if s2 in ("pending", "running"):
                    return True
        for s in self.panel.current:
            if int(s.get("missing_streak") or 0) > 0:
                continue
            if s.get("owner") == "panel":
                return True
        return False

    def _mark_power_job_session_stopped(self, session_name: str | None):
        """Mark the matching ready power-on job as session_stopped=True once the session stops or reaches verified_zero."""
        if not session_name:
            return
        job = self._active_power_job
        if (
            job
            and job.get("session_name") == session_name
            and job.get("status") == "ready"
            and not job.get("session_stopped")
        ):
            job["session_stopped"] = True
            self.db.save_power_job(job)

    def has_active_transition(self) -> bool:
        """Return True during active power-on or Step1/Step2 shutdown verification to drive 5s high-frequency polling."""
        if self._active_power_job and self._active_power_job.get("status") == "running":
            return True
        for job in self._shutdown_jobs.values():
            if job.get("overall_status") == "running":
                s2 = job.get("steps", {}).get("step2_verify_zero", {}).get("status")
                if s2 in ("pending", "running"):
                    return True
        return False

    def approved_tasks_list(self) -> list[dict]:
        if self._approved_tasks_provider is not None:
            try:
                items = self._approved_tasks_provider()
                return list(items) if isinstance(items, list) else []
            except Exception as exc:
                log.warning("Failed to query approved_tasks_provider: %s", exc)
                return []
        return self.db.list_tasks(status="approved")

    def bootstrap_buffer_minutes(self) -> float:
        """Return boot buffer minutes reserved for ComfyUI startup (default 6.0)."""
        raw = self.panel.cfg.get("bootstrap_buffer_minutes")
        if raw is not None:
            with contextlib.suppress(TypeError, ValueError):
                val = float(raw)
                if math.isfinite(val) and val >= 0.0:
                    return val
        return DEFAULT_BOOTSTRAP_BUFFER_MINUTES

    def _first_approved_task_info(self) -> tuple[dict | None, float | None]:
        """Return the first approved task and its max_minutes (default 120 min)."""
        tasks = self.approved_tasks_list()
        if not tasks:
            return None, None
        first = tasks[0] if isinstance(tasks[0], dict) else {}
        raw_max = first.get("max_minutes")
        task_max = 120.0
        if raw_max is not None:
            with contextlib.suppress(TypeError, ValueError):
                val = float(raw_max)
                if math.isfinite(val) and val > 0.0:
                    task_max = val
        return first, task_max

    def defaults_payload(self, accelerator: str = "G4", include_name: bool = False) -> dict:
        acc = (accelerator or "G4").strip().upper()
        if acc not in ("G4", "CPU"):
            acc = "G4"
        d = dict(DEFAULT_POWER_OPTIONS)
        d["accelerator"] = acc
        d["bootstrap_modes"] = [
            {"value": "none", "label": "No warm-up"},
            {"value": "image", "label": "Warm image models (35 GiB)"},
            {"value": "video", "label": "Warm video models (42 GiB)"},
        ]
        d["bootstrap_buffer_minutes"] = self.bootstrap_buffer_minutes()
        if "default_max_minutes" in self.panel.cfg:
            with contextlib.suppress(TypeError, ValueError):
                d["max_minutes"] = float(self.panel.cfg["default_max_minutes"])
        _, first_max = self._first_approved_task_info()
        d["first_approved_max_minutes"] = first_max
        d["min_power_minutes_for_first_approved"] = (
            int(math.ceil(first_max + d["bootstrap_buffer_minutes"]))
            if first_max is not None
            else None
        )
        if include_name:
            d["session_name"] = default_session_name(acc)
        return d

    def _adapter_for_sessions_config(self, sessions_config_path: str | None):
        if (
            not sessions_config_path
            or self.panel.adapter.kind != "real"
            or os.path.normcase(os.path.abspath(sessions_config_path))
            == os.path.normcase(os.path.abspath(self.panel.colab_config))
        ):
            return self.panel.adapter
        return RealColab(
            self.panel.adapter.exe,
            sessions_config_path,
            timeout_sec=getattr(self.panel.adapter, "timeout_sec", 45.0),
            runner=getattr(self.panel.adapter, "_runner", None),
            cfg=getattr(self.panel, "cfg", None),
        )

    @staticmethod
    def _empty_takeover_payload() -> dict:
        return {
            "takeover_active": False,
            "session_name": None,
            "accelerator": None,
            "watchdog": False,
            "keep_alive_until": None,
            "auto_stop_at": None,
            "keep_alive_hhmm": None,
            "remaining_minutes": None,
            "remaining_sec": 0,
            "sessions_config_path": None,
            "notice": None,
            "auto_trigger_skipped": False,
            "idle_notice": "",
        }

    def get_active_takeover_session(self) -> dict | None:
        """Return active managed G4 session info available for task takeover, or None."""
        own_cfg = os.path.normcase(os.path.abspath(self.panel.colab_config))
        own_eps = read_session_endpoints_only(self.panel.colab_config)
        live_names = {
            s.get("name")
            for s in self.panel.current
            if s.get("name") and int(s.get("missing_streak") or 0) < 2
        }
        now_dt = datetime.now(TZ)
        for m in self.db.active_managed_sessions():
            if m.get("status") != "running":
                continue
            acc = str(m.get("accelerator") or "").strip().upper()
            if acc != "G4":
                continue
            scfg = m.get("sessions_config_path")
            if scfg and os.path.normcase(os.path.abspath(scfg)) != own_cfg:
                continue
            name = str(m.get("session_name") or "").strip()
            if not name:
                continue
            if (
                self.panel.sessions_error is None
                and self.panel.current
                and name not in live_names
                and name not in own_eps
            ):
                continue
            deadline_at = m.get("deadline_at")
            deadline_dt = parse_iso(deadline_at)
            rem_sec = max(0.0, (deadline_dt - now_dt).total_seconds()) if deadline_dt else 0.0
            hhmm = deadline_dt.astimezone(TZ).strftime("%H:%M") if deadline_dt else None
            idle_notice = str(self._idle_skip_notices.get(name) or "")
            return {
                "takeover_active": True,
                "session_name": name,
                "accelerator": acc,
                "endpoint": m.get("endpoint") or own_eps.get(name),
                "watchdog": bool(m.get("watchdog")),
                "keep_alive_until": deadline_at,
                "auto_stop_at": deadline_at,
                "keep_alive_hhmm": hhmm,
                "remaining_minutes": round(rem_sec / 60.0, 1),
                "remaining_sec": int(rem_sec),
                "sessions_config_path": self.panel.colab_config,
                "notice": f"Machine is still running; auto-stop at {hhmm}" if hhmm else "Machine is still running",
                "auto_trigger_skipped": bool(idle_notice),
                "idle_notice": idle_notice,
            }
        return None

    def takeover_status_payload(self) -> dict:
        info = self.get_active_takeover_session()
        if not info:
            return self._empty_takeover_payload()
        return info

    def _compute_remaining_sec(self, due_at: str | None) -> int:
        dt = parse_iso(due_at)
        if not dt:
            return 0
        rem = (dt - datetime.now(TZ)).total_seconds()
        return max(0, int(math.ceil(rem)))

    def _refresh_shutdown_dynamic_fields(self, job: dict | None) -> dict | None:
        if not job:
            return None
        out = json.loads(json.dumps(job, ensure_ascii=False))
        step3 = out.get("steps", {}).get("step3_usage_ledger", {})
        if step3.get("status") == "waiting" and step3.get("due_at"):
            step3["wait_remaining_sec"] = self._compute_remaining_sec(step3["due_at"])
        return out

    def state_payload(self) -> dict:
        self.observe_live_sessions()
        active_power = (
            json.loads(json.dumps(self._active_power_job, ensure_ascii=False))
            if self._active_power_job
            else self.db.latest_power_job()
        )
        if (
            active_power
            and active_power.get("status") == "ready"
            and active_power.get("session_name")
            and not active_power.get("session_stopped")
        ):
            ms = self.db.get_managed_session(active_power["session_name"])
            if ms and ms.get("status") == "stopped":
                active_power["session_stopped"] = True
                self._mark_power_job_session_stopped(active_power["session_name"])

        running_shutdowns = []
        seen_ids = set()
        for jid, j in list(self._shutdown_jobs.items()):
            if j.get("overall_status") == "running":
                seen_ids.add(jid)
                running_shutdowns.append(self._refresh_shutdown_dynamic_fields(j))
        for j in self.db.running_shutdown_jobs():
            if j["job_id"] not in seen_ids:
                running_shutdowns.append(self._refresh_shutdown_dynamic_fields(j))

        recent_shutdown = self.db.latest_shutdown_job()
        if recent_shutdown and recent_shutdown["job_id"] in self._shutdown_jobs:
            recent_shutdown = self._shutdown_jobs[recent_shutdown["job_id"]]
        recent_shutdown = self._refresh_shutdown_dynamic_fields(recent_shutdown)

        pending_checks = []
        for row in self.db.pending_post_stop_checks():
            pending_checks.append(
                {
                    "id": row["id"],
                    "shutdown_job_id": row["shutdown_job_id"],
                    "session_name": row["session_name"],
                    "endpoint": row["endpoint"],
                    "due_at": row["due_at"],
                    "remaining_sec": self._compute_remaining_sec(row["due_at"]),
                    "status": row["status"],
                }
            )

        return {
            "active_power_on": active_power,
            "active_shutdowns": running_shutdowns,
            "recent_shutdown": recent_shutdown,
            "pending_usage_checks": pending_checks,
            "takeover": self.takeover_status_payload(),
            "defaults": self.defaults_payload(),
            "rates": dict(self.panel.rates),
            "rate_is_estimate": True,
            "approved_tasks": self.approved_tasks_list(),
            "poll_interval_sec": self.panel.current_poll_interval(),
        }

    # ------------------------------------------------------------ Power-On Preflight
    async def preflight(self, accelerator: str = "G4") -> dict:
        self._capture_loop()
        usage_data = await self.panel.refresh_usage("Power-on preflight")
        sessions_data = await self.panel.poll_once()
        if sessions_data.get("error"):
            raise ColabError(str(sessions_data["error"]))
        return {
            "usage": usage_data,
            "sessions": sessions_data,
            "defaults": self.defaults_payload(accelerator=accelerator, include_name=True),
            "rates": dict(self.panel.rates),
            "rate_is_estimate": True,
            "approved_tasks": self.approved_tasks_list(),
        }

    # ------------------------------------------------------------ Power-On Execution
    def _validate_real_power_on_files(self, *, watchdog: bool, bootstrap_comfy: bool):
        """Validate required remote bootstrap script and config before colab new in real mode (422 if missing)."""
        if self.mode != "real":
            return
        if not watchdog and not bootstrap_comfy:
            return
        h3_dir = resolve_h3_dir(self.cfg, getattr(self.panel, "project_dir", None))
        script_path = os.path.join(h3_dir, "g4_bootstrap_and_comfy.py")
        if not os.path.isfile(script_path):
            raise PowerValidationError(
                f"Missing remote watchdog/bootstrap script: {script_path} (check h3_dir in panel_config.json)"
            )
        if bootstrap_comfy:
            cfg_path = resolve_bootstrap_config(self.cfg, h3_dir)
            if not cfg_path or not os.path.isfile(cfg_path):
                raise PowerValidationError(
                    f"Missing ComfyUI bootstrap config: {cfg_path or 'no *_config.json found'} (check h3_dir or panel_config.json)"
                )

    async def start_power_on(self, params: dict) -> dict:
        self._capture_loop()
        acc = str(params.get("accelerator") or "G4").strip().upper()
        if acc not in ("G4", "CPU"):
            raise PowerValidationError(f"Unsupported accelerator: {acc} (only G4 or CPU is supported)")

        raw_name = params.get("session_name")
        session_name = str(raw_name).strip() if raw_name is not None and str(raw_name).strip() else default_session_name(acc)
        if not _SESSION_NAME_RE.match(session_name):
            raise PowerValidationError(
                f"Invalid session_name: {session_name!r} (allowed: letters, digits, dot, underscore, hyphen; max 64 chars)"
            )

        try:
            max_minutes = float(params.get("max_minutes", DEFAULT_POWER_OPTIONS["max_minutes"]))
        except (TypeError, ValueError):
            raise PowerValidationError("max_minutes must be numeric")
        if max_minutes <= 0 or max_minutes > 1440:
            raise PowerValidationError("max_minutes must be within (0, 1440] minutes")

        watchdog = bool(params.get("watchdog", True))
        run_approved_tasks = bool(params.get("run_approved_tasks", False))
        raw_bmode = params.get("bootstrap_mode")
        if raw_bmode is not None and str(raw_bmode).strip() != "":
            bootstrap_mode = str(raw_bmode).strip().lower()
            if bootstrap_mode not in VALID_BOOTSTRAP_MODES:
                raise PowerValidationError(
                    f"Unsupported bootstrap_mode: {raw_bmode!r} (allowed: none / image / video)"
                )
            bootstrap_comfy = bootstrap_mode != "none"
        else:
            bootstrap_comfy = bool(params.get("bootstrap_comfy", False))
            bootstrap_mode = "video" if bootstrap_comfy else "none"
        encoder_profile = str(params.get("encoder_profile") or "shared_heretic_nvfp4").strip()
        if encoder_profile not in ("shared_heretic_nvfp4", "official_nvfp4"):
            encoder_profile = "shared_heretic_nvfp4"
        wait_done = bool(params.get("wait", False))

        if run_approved_tasks and not watchdog:
            raise PowerValidationError(
                "Enabling run_approved_tasks requires watchdog auto-stop (watchdog=true)"
            )
        if bootstrap_comfy and acc != "G4":
            raise PowerValidationError("ComfyUI bootstrap is only supported on G4 sessions; set bootstrap_comfy=false / none for CPU")
        bootstrap_buffer = self.bootstrap_buffer_minutes()
        if (bootstrap_comfy or run_approved_tasks) and max_minutes <= bootstrap_buffer + 2.0:
            min_needed = int(math.floor(bootstrap_buffer + 2.0)) + 1
            raise PowerValidationError(
                f"Max runtime is only {max_minutes:g} minutes, and starting ComfyUI reserves ~{bootstrap_buffer:g} minutes, "
                f"leaving under 2 minutes for tasks. Set max runtime to at least {min_needed} minutes, "
                f"or disable ComfyUI bootstrap / run approved tasks before booting."
            )
        if run_approved_tasks:
            first_task, first_task_max = self._first_approved_task_info()
            if first_task is None or first_task_max is None:
                raise PowerValidationError("No approved tasks are queued; keep run_approved_tasks=false for standalone boot")
            if (max_minutes - bootstrap_buffer) + 1e-9 < first_task_max:
                min_power_needed = int(math.ceil(first_task_max + bootstrap_buffer))
                max_task_allowed = max(1, int(math.floor(max_minutes - bootstrap_buffer)))
                first_title = str(first_task.get("title") or first_task.get("id") or "first approved task")
                raise PowerValidationError(
                    f"Max runtime {max_minutes:g} minutes minus ~{bootstrap_buffer:g} minutes boot buffer leaves only "
                    f"{max(0.0, max_minutes - bootstrap_buffer):g} minutes, insufficient for first approved task '{first_title}' "
                    f"(max {first_task_max:g} minutes): set session runtime to at least {min_power_needed} minutes, "
                    f"or adjust task max duration to under {max_task_allowed} minutes."
                )

        self._validate_real_power_on_files(watchdog=watchdog, bootstrap_comfy=bootstrap_comfy)

        if self._allow_dev_overrides():
            try:
                max_retries = int(params.get("max_retries", self.panel.cfg.get("power_on_max_retries", 3)))
            except (TypeError, ValueError):
                raise PowerValidationError("max_retries must be an integer")
            if max_retries < 1 or max_retries > 5:
                raise PowerValidationError("max_retries must be between 1 and 5")

            default_new_timeout = 420.0 if acc == "G4" else 180.0
            new_timeout_sec = float(
                params["new_timeout_sec"]
                if params.get("new_timeout_sec") is not None
                else self.panel.cfg.get("new_timeout_sec", default_new_timeout)
            )
            default_retry_wait = 0.05 if self.mode == "mock" else 10.0
            retry_wait_sec = float(
                params["retry_wait_sec"]
                if params.get("retry_wait_sec") is not None
                else self.panel.cfg.get("retry_wait_sec", default_retry_wait)
            )
            orphan_recheck_count = int(
                params["orphan_recheck_count"]
                if params.get("orphan_recheck_count") is not None
                else self.panel.cfg.get("orphan_recheck_count", 7)
            )
            default_orphan_wait = 0.05 if self.mode == "mock" else 45.0
            orphan_recheck_wait_sec = float(
                params["orphan_recheck_wait_sec"]
                if params.get("orphan_recheck_wait_sec") is not None
                else self.panel.cfg.get("orphan_recheck_wait_sec", default_orphan_wait)
            )
        else:
            max_retries = 3
            new_timeout_sec = 420.0 if acc == "G4" else 180.0
            retry_wait_sec = 10.0
            orphan_recheck_count = 7
            orphan_recheck_wait_sec = 45.0

        # Compute remote watchdog timeouts: for standalone boot, align queue-idle timeout with max_minutes * 60
        if watchdog:
            wd_queue_idle = max(1, int(round(max_minutes * 60.0)))
            wd_hb_timeout = int(self.panel.cfg.get("watchdog_heartbeat_timeout_sec", 900))
            wd_max_uptime = max(1, int(round((max_minutes + 15.0) * 60.0)))
        else:
            wd_queue_idle = None
            wd_hb_timeout = None
            wd_max_uptime = None

        async with self._power_lock:
            if self._active_power_task and not self._active_power_task.done():
                raise PowerActionError(409, f"A power-on job is already running: {self._active_power_job.get('session_name')}")
            for s in self.panel.current:
                if s.get("name") == session_name:
                    raise PowerActionError(409, f"Session [{session_name}] is already online; duplicate boot rejected")

            self._idle_skip_notices.pop(session_name, None)
            started_at = now_iso()
            job_id = f"pon-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
            job = {
                "job_id": job_id,
                "session_name": session_name,
                "accelerator": acc,
                "max_minutes": max_minutes,
                "watchdog": watchdog,
                "watchdog_queue_idle_timeout_sec": wd_queue_idle,
                "watchdog_heartbeat_timeout_sec": wd_hb_timeout,
                "watchdog_max_uptime_sec": wd_max_uptime,
                "run_approved_tasks": run_approved_tasks,
                "bootstrap_comfy": bootstrap_comfy,
                "bootstrap_mode": bootstrap_mode,
                "encoder_profile": encoder_profile,
                "phase": "preflight",
                "status": "running",
                "attempt": 0,
                "max_retries": max_retries,
                "message": f"Running pre-boot balance and session check ({acc} - {session_name})",
                "pre_balance_ccu": None,
                "preexisting_count": 0,
                "bootstrap": None,
                "reaped_endpoints": [],
                "error": None,
                "started_at": started_at,
                "finished_at": None,
                "auto_stop_at": None,
            }
            self._active_power_job = job
            self.db.save_power_job(job)
            self.db.add_event(
                "power_on_start",
                f"Starting power-on: [{session_name}] {acc} (cap {max_minutes:g} min, watchdog={'on' if watchdog else 'off'}, "
                f"ComfyUI={'yes' if bootstrap_comfy else 'no'})",
                {"job_id": job_id, "session_name": session_name, "accelerator": acc, "max_minutes": max_minutes},
            )
            self.panel.wake_poll()
            self.panel.broadcast()

            task = self._track_task(
                asyncio.create_task(
                    self._run_power_on(
                        job=job,
                        new_timeout_sec=new_timeout_sec,
                        retry_wait_sec=retry_wait_sec,
                        orphan_recheck_count=max(0, orphan_recheck_count),
                        orphan_recheck_wait_sec=max(0.0, orphan_recheck_wait_sec),
                    )
                )
            )
            self._active_power_task = task

        if wait_done:
            await task
        return json.loads(json.dumps(self._active_power_job, ensure_ascii=False))

    def _update_power_job(self, job: dict, **fields):
        job.update(fields)
        self._active_power_job = job
        self.db.save_power_job(job)
        self.panel.broadcast()

    def _external_endpoints_set(self) -> set[str]:
        ext_map = scan_external_sessions(
            self.panel.cfg.get("external_session_configs"),
            own_config_path=self.panel.colab_config,
        )
        return set(ext_map.keys())

    @staticmethod
    def _accelerator_matches_job(session_acc: str | None, job_acc: str | None) -> bool:
        """Verify an orphan accelerator matches this job (or is unknown) so other accelerator types are never touched."""
        expected = (job_acc or "").strip().upper()
        if not expected:
            return True
        actual = (session_acc or "").strip().upper()
        if actual in _UNKNOWN_ACC_VALUES:
            return True
        return actual == expected

    async def _scan_and_register_new_orphans(
        self,
        preexisting_eps: set[str],
        job_id: str,
        target_session_name: str,
        job_acc: str | None = None,
        pre_balance_ccu: float | None = None,
    ) -> list[SessionInfo]:
        """Scan colab sessions for newly created same-accelerator instances absent before boot and outside external configs;
        register unnamed orphans in panel_known_orphans bound to pre_balance_ccu.
        """
        try:
            listing = await asyncio.to_thread(self.panel.adapter.sessions)
        except ColabError:
            return []
        external_eps = self._external_endpoints_set()
        own_map = read_session_endpoints_only(self.panel.colab_config)
        other_own_eps = {ep for s_name, ep in own_map.items() if s_name != target_session_name and ep}

        candidates: list[SessionInfo] = []
        for s in listing:
            ep = s.endpoint
            if not ep:
                continue
            if ep in preexisting_eps or ep in external_eps or ep in other_own_eps:
                continue
            if s.orphan:
                if not self._accelerator_matches_job(s.accelerator, job_acc):
                    continue
                self.db.register_known_orphan(
                    ep,
                    power_job_id=job_id,
                    accelerator=s.accelerator,
                    pre_balance_ccu=pre_balance_ccu,
                )
                candidates.append(s)
            elif s.name == target_session_name:
                candidates.append(s)
        return candidates

    async def _reap_attempt_leftovers(
        self,
        *,
        job: dict,
        preexisting_eps: set[str],
        checks: int,
        wait_sec: float,
    ) -> list[str]:
        """Reclaim same-accelerator residuals left by a failed boot (never touching preexisting, external, or other-accelerator sessions)."""
        reaped: list[str] = []
        session_name = job["session_name"]
        job_acc = job.get("accelerator")
        pre_bal = job.get("pre_balance_ccu")
        for i in range(checks):
            candidates = await self._scan_and_register_new_orphans(
                preexisting_eps=preexisting_eps,
                job_id=job["job_id"],
                target_session_name=session_name,
                job_acc=job_acc,
                pre_balance_ccu=pre_bal,
            )
            for c in candidates:
                if not c.endpoint:
                    continue
                try:
                    if c.name == session_name:
                        with contextlib.suppress(ColabError):
                            await asyncio.to_thread(self.panel.adapter.stop_session, session_name, 60)
                    await asyncio.to_thread(
                        self.panel.adapter.unassign_endpoint,
                        c.endpoint,
                        session_name if c.name == session_name else None,
                        60,
                    )
                    if c.orphan:
                        self.db.mark_orphan_unassigned(c.endpoint)
                    if c.endpoint not in reaped:
                        reaped.append(c.endpoint)
                    if c.endpoint not in job["reaped_endpoints"]:
                        job["reaped_endpoints"].append(c.endpoint)
                    self.db.add_event(
                        "orphan_reaped",
                        f"Auto-reclaimed residual instance from failed boot: {c.accelerator} {c.endpoint}",
                        {"job_id": job["job_id"], "endpoint": c.endpoint},
                    )
                except ColabError as exc:
                    log.warning("Failed to reclaim residual instance %s: %s", c.endpoint, exc.message)
            if i + 1 < checks and wait_sec > 0:
                await asyncio.sleep(wait_sec)
        return reaped

    def _schedule_failed_power_on_check(self, job: dict, pre_bal: float | None):
        """When boot fails after allocating/reclaiming same-accelerator residuals and reaching zero, schedule delayed balance reconciliation."""
        job_id = job["job_id"]
        reaped_eps = list(job.get("reaped_endpoints") or [])
        known = self.db.known_orphans_by_power_job(job_id)
        if not reaped_eps and not known:
            return
        live_eps = {
            s.get("endpoint")
            for s in self.panel.current
            if s.get("endpoint") and int(s.get("missing_streak") or 0) == 0
        }
        still_live_known = [
            o["endpoint"]
            for o in known
            if not o.get("unassigned_at") and o.get("endpoint") in live_eps
        ]
        if still_live_known:
            # Residual orphans from this attempt are still live; wait until manual single-orphan unassign verifies zero
            return

        session_name = job["session_name"]
        has_ext = self._has_live_external_or_unknown()
        wait_sec = self._formal_or_override_wait_sec()
        now_dt = datetime.now(TZ)
        verified_zero_at = now_dt.isoformat(timespec="seconds")
        due_iso = (now_dt + timedelta(seconds=wait_sec)).isoformat(timespec="milliseconds")
        chk_id = self.db.create_post_stop_check(
            shutdown_job_id=None,
            session_name=session_name,
            endpoint=",".join(reaped_eps) if reaped_eps else (known[-1].get("endpoint") if known else None),
            accelerator=job.get("accelerator") or "G4",
            started_at=job.get("started_at"),
            stopped_at=verified_zero_at,
            verified_zero_at=verified_zero_at,
            due_at=due_iso,
            wait_sec=wait_sec,
            baseline_balance_ccu=pre_bal,
            project="Panel power-on failure reclaim",
            external_overlap=has_ext,
            force_estimate=bool(has_ext or pre_bal is None),
        )
        job["post_stop_check_id"] = chk_id
        self.db.save_power_job(job)
        self._spawn_post_stop_check_task(chk_id)
        self.db.add_event(
            "failed_power_on_post_stop_scheduled",
            f"Reclaimed residual instances after failed boot [{session_name}]; scheduled reconciliation in {int(round(wait_sec))}s (#{chk_id})",
            {"job_id": job_id, "check_id": chk_id, "reaped_endpoints": reaped_eps},
        )

    def _bind_overlap_group_if_concurrent(self, session_name: str) -> str | None:
        """Check if running concurrently with other active managed sessions and bind into a shared overlap group."""
        active_others = [
            m
            for m in self.db.active_managed_sessions()
            if m.get("session_name") != session_name and m.get("status") in ("running", "stopping")
        ]
        if not active_others:
            return None
        cur_ms = self.db.get_managed_session(session_name)
        group_id = (cur_ms.get("overlap_group_id") if cur_ms else None) or next(
            (m.get("overlap_group_id") for m in active_others if m.get("overlap_group_id")),
            None,
        )
        if not group_id:
            group_id = f"ovg-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        names = [m["session_name"] for m in active_others] + [session_name]
        self.db.assign_overlap_group(names, group_id)
        return group_id

    async def _run_power_on(
        self,
        *,
        job: dict,
        new_timeout_sec: float,
        retry_wait_sec: float,
        orphan_recheck_count: int,
        orphan_recheck_wait_sec: float,
    ):
        session_name = job["session_name"]
        acc = job["accelerator"]
        max_minutes = float(job["max_minutes"])
        preexisting_eps: set[str] = set()
        allocated = False
        pre_bal: float | None = None

        try:
            # 1. Measure baseline usage + sessions before boot
            u_payload = await self.panel.refresh_usage(f"Pre-boot baseline [{session_name}]")
            pre_bal = u_payload.get("balance_ccu")

            listing = await asyncio.to_thread(self.panel.adapter.sessions)
            preexisting_eps = {s.endpoint for s in listing if s.endpoint}
            await self.panel.poll_once()
            has_ext_pre = self._has_live_external_or_unknown()
            if not has_ext_pre and not preexisting_eps:
                self.settle_pending_zero_lag_with_balance(
                    pre_bal,
                    trigger=f"next pre-boot baseline check [{session_name}]",
                    close_if_still_zero=True,
                )
            else:
                self.close_pending_zero_lag_without_backfill(
                    reason=f"other live sessions present before boot [{session_name}]"
                )

            prelim_deadline = (datetime.now(TZ) + timedelta(minutes=max_minutes)).isoformat(timespec="milliseconds")
            self.db.upsert_managed_session(
                session_name=session_name,
                accelerator=acc,
                endpoint=None,
                max_minutes=max_minutes,
                watchdog=bool(job["watchdog"]),
                bootstrap_comfy=bool(job["bootstrap_comfy"]),
                bootstrap_mode=str(job.get("bootstrap_mode") or ("video" if job["bootstrap_comfy"] else "none")),
                run_approved_tasks=bool(job["run_approved_tasks"]),
                pre_balance_ccu=pre_bal,
                started_at=job["started_at"],
                deadline_at=prelim_deadline,
                status="opening",
                power_job_id=job["job_id"],
                had_external_overlap=has_ext_pre,
            )
            self._update_power_job(
                job,
                pre_balance_ccu=pre_bal,
                preexisting_count=len(preexisting_eps),
            )

            # 2. Allocate runtime (up to max_retries; reclaim residuals before each retry)
            last_err: str | None = None
            max_retries = int(job["max_retries"])
            for attempt in range(1, max_retries + 1):
                self._update_power_job(
                    job,
                    phase="allocating",
                    attempt=attempt,
                    message=f"Provisioning {acc} session [{session_name}] (attempt {attempt}/{max_retries})...",
                )
                try:
                    await asyncio.to_thread(
                        self.panel.adapter.new_session,
                        session_name,
                        acc,
                        new_timeout_sec,
                    )
                    allocated = True
                    last_err = None
                    break
                except ColabError as exc:
                    last_err = exc.message
                    self.db.add_event(
                        "power_on_attempt_failed",
                        f"Power-on attempt {attempt}/{max_retries} failed [{session_name}]: {exc.message}",
                        {"job_id": job["job_id"], "attempt": attempt, "error": exc.message},
                    )
                    if exc.blocked:
                        break
                    # Register any late-arriving same-accelerator orphans from this attempt bound to pre_balance_ccu
                    await self._scan_and_register_new_orphans(
                        preexisting_eps=preexisting_eps,
                        job_id=job["job_id"],
                        target_session_name=session_name,
                        job_acc=acc,
                        pre_balance_ccu=pre_bal,
                    )
                    if attempt < max_retries:
                        self._update_power_job(
                            job,
                            phase="reaping_retry",
                            message=f"Attempt {attempt} failed; checking and reclaiming residual instances before retry {attempt + 1}...",
                        )
                        await self._reap_attempt_leftovers(
                            job=job,
                            preexisting_eps=preexisting_eps,
                            checks=2,
                            wait_sec=retry_wait_sec,
                        )

            if not allocated:
                # All attempts failed: scan/register late orphans and run periodic orphan rechecks when orphan_recheck_count > 0
                await self._scan_and_register_new_orphans(
                    preexisting_eps=preexisting_eps,
                    job_id=job["job_id"],
                    target_session_name=session_name,
                    job_acc=acc,
                    pre_balance_ccu=pre_bal,
                )
                if orphan_recheck_count > 0:
                    self._update_power_job(
                        job,
                        phase="orphan_rechecking",
                        message=f"Boot failed; running {orphan_recheck_count} late-orphan recheck pass(es) to prevent silent billing...",
                    )
                    await self._reap_attempt_leftovers(
                        job=job,
                        preexisting_eps=preexisting_eps,
                        checks=orphan_recheck_count,
                        wait_sec=orphan_recheck_wait_sec,
                    )
                await self.panel.poll_once()
                self.observe_live_sessions()
                err_msg = last_err or "colab new failed to allocate runtime"
                self.db.update_managed_session_fields(session_name, status="failed", ended_at=now_iso())
                self._schedule_failed_power_on_check(job, pre_bal)
                self.db.add_event(
                    "power_on_failed",
                    f"Power-on failed [{session_name}]: {err_msg}",
                    {"job_id": job["job_id"], "reaped_endpoints": job["reaped_endpoints"]},
                )
                self._update_power_job(
                    job,
                    phase="failed",
                    status="failed",
                    error=err_msg,
                    message=f"Power-on failed: {err_msg}",
                    finished_at=now_iso(),
                )
                return

            # 3. Allocation succeeded: record endpoint, deadline, and attach independent auto-stop timer
            await self.panel.poll_once()
            self.observe_live_sessions()
            has_ext_now = self._has_live_external_or_unknown()
            own_eps = read_session_endpoints_only(self.panel.colab_config)
            ep = own_eps.get(session_name)
            if not ep:
                for s in self.panel.current:
                    if s.get("name") == session_name and s.get("endpoint"):
                        ep = s["endpoint"]
                        break

            alloc_ts = now_iso()
            deadline_dt = datetime.now(TZ) + timedelta(seconds=max_minutes * 60.0)
            deadline_iso = deadline_dt.isoformat(timespec="milliseconds")
            self.db.upsert_managed_session(
                session_name=session_name,
                accelerator=acc,
                endpoint=ep,
                max_minutes=max_minutes,
                watchdog=bool(job["watchdog"]),
                bootstrap_comfy=bool(job["bootstrap_comfy"]),
                bootstrap_mode=str(job.get("bootstrap_mode") or ("video" if job["bootstrap_comfy"] else "none")),
                run_approved_tasks=bool(job["run_approved_tasks"]),
                pre_balance_ccu=pre_bal,
                started_at=alloc_ts,
                deadline_at=deadline_iso,
                status="running",
                power_job_id=job["job_id"],
                had_external_overlap=has_ext_now,
            )
            self._bind_overlap_group_if_concurrent(session_name)
            self._schedule_auto_stop(session_name, deadline_dt)
            self._update_power_job(job, auto_stop_at=deadline_iso)

            # 4. Start remote watchdog
            if job["watchdog"]:
                self._update_power_job(
                    job,
                    phase="starting_watchdog",
                    message=(
                        f"Session allocated; starting remote watchdog (idle cap {job['watchdog_queue_idle_timeout_sec']}s / "
                        f"disconnect release {job['watchdog_heartbeat_timeout_sec']}s)..."
                    ),
                )
                await self._deploy_and_start_watchdog(
                    session_name=session_name,
                    hb_timeout=int(job["watchdog_heartbeat_timeout_sec"]),
                    queue_idle_timeout=int(job["watchdog_queue_idle_timeout_sec"]),
                    max_uptime=int(job["watchdog_max_uptime_sec"]),
                )
                self._start_heartbeat_loop(session_name)

            # 5. Optionally bootstrap remote ComfyUI runtime (reusing h3/g4_bootstrap_and_comfy.py)
            if job["bootstrap_comfy"]:
                self._update_power_job(
                    job,
                    phase="bootstrapping_comfy",
                    bootstrap={"status": "starting", "phase": "uploading_payload", "tail": []},
                    message="Uploading bootstrap package and starting ComfyUI (staging models to local NVMe)...",
                )
                await self._deploy_and_wait_bootstrap_comfy(job)

            # 6. Ready
            await self.panel.poll_once()
            self.observe_live_sessions()
            self.db.add_event(
                "power_on_ready",
                f"Power-on ready: [{session_name}] {acc} {ep or ''} (auto-stop at {deadline_iso})".strip(),
                {"job_id": job["job_id"], "session_name": session_name, "endpoint": ep, "auto_stop_at": deadline_iso},
            )
            self._update_power_job(
                job,
                phase="ready",
                status="ready",
                finished_at=now_iso(),
                message=f"Session [{session_name}] is ready (auto-stop scheduled at {deadline_iso})",
            )
            if job["run_approved_tasks"] and self._run_approved_tasks_callback is not None:
                try:
                    cb = self._run_approved_tasks_callback
                    sig = inspect.signature(cb)
                    accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                    cb_kwargs: dict[str, Any] = {}
                    if accepts_kw or "sessions_config_path" in sig.parameters:
                        cb_kwargs["sessions_config_path"] = self.panel.colab_config
                    if accepts_kw or "deadline_at" in sig.parameters:
                        cb_kwargs["deadline_at"] = deadline_iso
                    res = cb(session_name, **cb_kwargs)
                    if inspect.isawaitable(res):
                        res = await res
                    if not res:
                        idle_msg = (
                            f"No runnable approved tasks found after boot ({session_name}); "
                            "ComfyUI is idling -- please stop the machine to avoid wasting compute units."
                        )
                        self._idle_skip_notices[session_name] = idle_msg
                        self.db.add_event(
                            "power_on_idle_skipped",
                            idle_msg,
                            {"job_id": job["job_id"], "session_name": session_name},
                        )
                        self.panel.broadcast()
                    else:
                        self._idle_skip_notices.pop(session_name, None)
                except Exception as cb_exc:
                    log.warning("Failed to trigger approved tasks callback [%s]: %s", session_name, cb_exc)
                    idle_msg = (
                        f"Failed to trigger task queue after boot ({session_name}): {cb_exc}. "
                        "ComfyUI is idling -- please stop the machine to avoid wasting compute units."
                    )
                    self._idle_skip_notices[session_name] = idle_msg
                    self.panel.broadcast()

        except asyncio.CancelledError:
            self._update_power_job(
                job,
                phase="cancelled",
                status="cancelled",
                finished_at=now_iso(),
                message=f"Power-on cancelled ([{session_name}])",
            )
            raise
        except Exception as exc:
            err_text = exc.message if isinstance(exc, ColabError) else f"{type(exc).__name__}: {exc}"
            log.warning("Power-on job error [%s]: %s", session_name, err_text)
            self.db.add_event(
                "power_on_error",
                f"Power-on error [{session_name}]: {err_text}",
                {"job_id": job["job_id"], "error": err_text},
            )
            self._update_power_job(
                job,
                phase="failed",
                status="failed",
                error=err_text,
                finished_at=now_iso(),
                message=f"Power-on aborted with error: {err_text}",
            )
            if allocated:
                # If runtime was allocated but watchdog or ComfyUI startup failed, auto-stop immediately to avoid idle CCU burn
                self.db.add_event(
                    "power_auto_reclaim",
                    f"Post-allocation step failed; auto-stopping [{session_name}] to prevent idle CCU burn",
                )
                with contextlib.suppress(Exception):
                    await self.stop_session(
                        session_name,
                        trigger="bootstrap_failed",
                        wait=False,
                        project_title="Panel power-on failure reclaim",
                    )
            else:
                self.observe_live_sessions()
                self.db.update_managed_session_fields(session_name, status="failed", ended_at=now_iso())
                self._schedule_failed_power_on_check(job, pre_bal)

    # ------------------------------------------------------------ Remote Watchdog & ComfyUI Reuse (Read-Only h3/)
    async def _deploy_and_start_watchdog(
        self,
        *,
        session_name: str,
        hb_timeout: int,
        queue_idle_timeout: int,
        max_uptime: int,
    ):
        h3_dir = resolve_h3_dir(self.panel.cfg)
        boot_py = os.path.join(h3_dir, "g4_bootstrap_and_comfy.py")
        if not os.path.isfile(boot_py):
            raise ColabError(f"Remote watchdog script not found: {boot_py}")

        await asyncio.to_thread(
            self.panel.adapter.upload_file,
            session_name,
            boot_py,
            "content/g4_bootstrap_and_comfy.py",
            180,
        )
        wd_script = os.path.join(self.scripts_dir, f"start_wd_{session_name}.py")
        script_body = (
            "import subprocess, time\n"
            "with open('/tmp/h3_watchdog_heartbeat.txt', 'w', encoding='utf-8') as hf:\n"
            "    hf.write(str(time.time()))\n"
            "log_fp = open('/tmp/h3_watchdog.log', 'a', encoding='utf-8')\n"
            "proc = subprocess.Popen(\n"
            "    [\n"
            "        'python3', '/content/g4_bootstrap_and_comfy.py',\n"
            "        '--mode', 'watchdog',\n"
            f"        '--watchdog-heartbeat-timeout-sec', '{int(hb_timeout)}',\n"
            f"        '--watchdog-queue-idle-timeout-sec', '{int(queue_idle_timeout)}',\n"
            f"        '--watchdog-max-uptime-sec', '{int(max_uptime)}',\n"
            "    ],\n"
            "    stdin=subprocess.DEVNULL,\n"
            "    stdout=log_fp,\n"
            "    stderr=subprocess.STDOUT,\n"
            "    start_new_session=True,\n"
            "    close_fds=True,\n"
            ")\n"
            "log_fp.close()\n"
            "with open('/tmp/h3_watchdog.pid', 'w', encoding='utf-8') as pf:\n"
            "    pf.write(str(proc.pid))\n"
            "time.sleep(1)\n"
            f"print(f'WATCHDOG_STARTED pid={{proc.pid}} hb={int(hb_timeout)}s idle={int(queue_idle_timeout)}s max={int(max_uptime)}s')\n"
        )
        with open(wd_script, "w", encoding="utf-8", newline="\n") as f:
            f.write(script_body)

        out = await asyncio.to_thread(
            self.panel.adapter.exec_file,
            session_name,
            wd_script,
            60,
            None,
            90,
        )
        self.db.add_event(
            "watchdog_started",
            f"Remote watchdog started [{session_name}] (idle timeout {queue_idle_timeout}s, disconnect timeout {hb_timeout}s)",
            {"session_name": session_name, "output": out[:200]},
        )

    def _start_heartbeat_loop(self, session_name: str):
        self._cancel_heartbeat(session_name)
        interval = float(
            self.panel.cfg.get(
                "watchdog_heartbeat_interval_sec",
                5.0 if self.panel.adapter.kind == "mock" else 180.0,
            )
        )
        if interval <= 0:
            return

        touch_script = os.path.join(self.scripts_dir, "remote_touch_hb.py")
        if not os.path.isfile(touch_script):
            with open(touch_script, "w", encoding="utf-8", newline="\n") as f:
                f.write(
                    "import time\n"
                    "with open('/tmp/h3_watchdog_heartbeat.txt', 'w', encoding='utf-8') as hf:\n"
                    "    hf.write(str(time.time()))\n"
                    "print('HB_TOUCHED')\n"
                )

        async def _hb_worker():
            try:
                while True:
                    await asyncio.sleep(interval)
                    ms = self.db.get_managed_session(session_name)
                    if not ms or ms.get("status") != "running":
                        break
                    with contextlib.suppress(ColabError, Exception):
                        await asyncio.to_thread(
                            self.panel.adapter.exec_file,
                            session_name,
                            touch_script,
                            30,
                            None,
                            45,
                        )
            except asyncio.CancelledError:
                return

        self._heartbeat_tasks[session_name] = self._track_task(asyncio.create_task(_hb_worker()))

    def _cancel_heartbeat(self, session_name: str | None):
        if not session_name:
            return
        t = self._heartbeat_tasks.pop(session_name, None)
        if t and not t.done():
            t.cancel()

    async def _deploy_and_wait_bootstrap_comfy(self, job: dict):
        session_name = job["session_name"]
        h3_dir = resolve_h3_dir(self.panel.cfg)
        boot_py = os.path.join(h3_dir, "g4_bootstrap_and_comfy.py")
        cfg_path = resolve_bootstrap_config(self.panel.cfg, h3_dir=h3_dir)
        if not os.path.isfile(boot_py):
            raise ColabError(f"Bootstrap script not found: {boot_py}")
        if not os.path.isfile(cfg_path):
            raise ColabError(f"ComfyUI bootstrap config not found: {cfg_path}")

        tar_path = os.path.join(self.scripts_dir, f"payload_{session_name}.tar.gz")
        with tarfile.open(tar_path, "w:gz") as tar:
            tar.add(boot_py, arcname="g4_bootstrap_and_comfy.py")
            tar.add(cfg_path, arcname="project_config.json")

        await asyncio.to_thread(
            self.panel.adapter.upload_file,
            session_name,
            tar_path,
            "content/payload.tar.gz",
            300,
        )

        boot_mode = str(job.get("bootstrap_mode") or ("video" if job.get("bootstrap_comfy") else "none")).strip().lower()
        enc_prof = str(job.get("encoder_profile") or "shared_heretic_nvfp4").strip()
        extra_boot_args = ""
        if boot_mode == "image":
            extra_boot_args = (
                "        '--pipeline-mode', 'h3_image',\n"
                f"        '--encoder-profile', {enc_prof!r},\n"
            )
        start_script = os.path.join(self.scripts_dir, f"start_boot_{session_name}.py")
        with open(start_script, "w", encoding="utf-8", newline="\n") as f:
            f.write(
                "import os, subprocess, tarfile, time\n"
                "os.makedirs('/content/h3_work/assets', exist_ok=True)\n"
                "with tarfile.open('/content/payload.tar.gz', 'r:gz') as tar:\n"
                "    tar.extractall('/content/h3_work')\n"
                "for fp in ('/tmp/h3_bootstrap_status.json', '/tmp/h3_bootstrap.log'):\n"
                "    if os.path.exists(fp):\n"
                "        os.remove(fp)\n"
                "log_fp = open('/tmp/h3_bootstrap.log', 'w', encoding='utf-8')\n"
                "proc = subprocess.Popen(\n"
                "    [\n"
                "        'python3', '/content/h3_work/g4_bootstrap_and_comfy.py',\n"
                "        '--mode', 'g4-launch',\n"
                "        '--config', '/content/h3_work/project_config.json',\n"
                "        '--assets-dir', '/content/h3_work/assets',\n"
                "        '--reuse-comfyui',\n"
                f"{extra_boot_args}"
                "    ],\n"
                "    stdin=subprocess.DEVNULL,\n"
                "    stdout=log_fp,\n"
                "    stderr=subprocess.STDOUT,\n"
                "    start_new_session=True,\n"
                "    close_fds=True,\n"
                ")\n"
                "log_fp.close()\n"
                "with open('/tmp/h3_bootstrap.pid', 'w', encoding='utf-8') as pf:\n"
                "    pf.write(str(proc.pid))\n"
                "time.sleep(1)\n"
                f"print(f'BOOTSTRAP_SPAWNED pid={{proc.pid}} poll={{proc.poll()}} mode={boot_mode}')\n"
            )
        await asyncio.to_thread(
            self.panel.adapter.exec_file,
            session_name,
            start_script,
            120,
            None,
            150,
        )

        poll_script = os.path.join(self.scripts_dir, f"poll_boot_{session_name}.py")
        with open(poll_script, "w", encoding="utf-8", newline="\n") as f:
            f.write(
                "import json, os, time\n"
                "if os.path.exists('/tmp/h3_watchdog_heartbeat.txt'):\n"
                "    open('/tmp/h3_watchdog_heartbeat.txt', 'w', encoding='utf-8').write(str(time.time()))\n"
                "st_path = '/tmp/h3_bootstrap_status.json'\n"
                "log_path = '/tmp/h3_bootstrap.log'\n"
                "st = json.load(open(st_path, 'r', encoding='utf-8')) if os.path.exists(st_path) else {'status': 'starting'}\n"
                "tail = []\n"
                "if os.path.exists(log_path):\n"
                "    tail = open(log_path, 'r', encoding='utf-8', errors='replace').read().splitlines()[-10:]\n"
                "print('BOOT_STATUS_JSON:' + json.dumps({\n"
                "    'status': st.get('status'),\n"
                "    'phase': st.get('phase'),\n"
                "    'elapsed_sec': st.get('elapsed_sec'),\n"
                "    'gpu_info': st.get('gpu_info'),\n"
                "    'comfyui': st.get('comfyui'),\n"
                "    'reused_comfyui_env': st.get('reused_comfyui_env'),\n"
                "    'error': st.get('error'),\n"
                "    'tail': tail,\n"
                "}, ensure_ascii=False))\n"
            )

        poll_wait = float(
            self.panel.cfg.get(
                "bootstrap_poll_interval_sec",
                0.05 if self.panel.adapter.kind == "mock" else 15.0,
            )
        )
        max_boot_sec = float(self.panel.cfg.get("bootstrap_timeout_sec", 2100.0))
        max_boot_poll_failures = max(
            1,
            int(self.panel.cfg.get("bootstrap_max_poll_failures", 5)),
        )
        boot_poll_failures = 0
        loop = asyncio.get_running_loop()
        t_start = loop.time()

        while True:
            if loop.time() - t_start > max_boot_sec:
                raise ColabError(f"Remote ComfyUI startup timed out (exceeded {int(max_boot_sec)}s)")
            await asyncio.sleep(poll_wait)
            try:
                out = await asyncio.to_thread(
                    self.panel.adapter.exec_file,
                    session_name,
                    poll_script,
                    120,
                    None,
                    150,
                )
            except ColabError as exc:
                boot_poll_failures += 1
                self.db.add_event(
                    "comfy_poll_retry",
                    f"Remote ComfyUI status poll failed ({boot_poll_failures}/{max_boot_poll_failures}): {exc.message}",
                    {"session_name": session_name, "failures": boot_poll_failures, "error": exc.message},
                )
                self._update_power_job(
                    job,
                    message=f"Remote ComfyUI poll unanswered ({boot_poll_failures}/{max_boot_poll_failures}); checking session and retrying...",
                )
                session_still_live = True
                try:
                    live_infos = await asyncio.to_thread(self.panel.adapter.sessions)
                    ms_cur = self.db.get_managed_session(session_name)
                    cur_ep = ms_cur.get("endpoint") if ms_cur else None
                    session_still_live = any(
                        getattr(s, "name", None) == session_name
                        or (cur_ep and getattr(s, "endpoint", None) == cur_ep)
                        for s in (live_infos or [])
                    )
                except ColabError:
                    session_still_live = True

                if not session_still_live:
                    raise ColabError(
                        f"Remote session [{session_name}] disappeared from server during ComfyUI bootstrap; stopping poll"
                    ) from exc
                if boot_poll_failures >= max_boot_poll_failures:
                    raise ColabError(
                        f"Remote ComfyUI poll failed {boot_poll_failures} consecutive times ({exc.message})"
                    ) from exc

                cfg_backoff = self.panel.cfg.get("bootstrap_retry_backoff_sec")
                if cfg_backoff is not None:
                    backoff = max(0.0, float(cfg_backoff))
                else:
                    backoff = 0.05 if self.panel.adapter.kind == "mock" else min(20.0 * boot_poll_failures, 90.0)
                if backoff > 0:
                    await asyncio.sleep(backoff)
                continue

            boot_poll_failures = 0
            boot_obj = None
            for line in out.splitlines():
                if line.startswith("BOOT_STATUS_JSON:"):
                    with contextlib.suppress(ValueError):
                        boot_obj = json.loads(line[len("BOOT_STATUS_JSON:") :])
            if not boot_obj:
                continue

            st = boot_obj.get("status")
            phase = boot_obj.get("phase") or "starting"
            self._update_power_job(
                job,
                bootstrap=boot_obj,
                message=f"Bootstrapping remote ComfyUI: {phase} (elapsed {boot_obj.get('elapsed_sec') or 0}s)",
            )
            if st == "ready":
                self.db.add_event(
                    "comfy_ready",
                    f"Remote ComfyUI ready [{session_name}] ({boot_obj.get('gpu_info') or 'GPU'})",
                    {"session_name": session_name},
                )
                return
            if st == "failed":
                raise ColabError(f"Remote ComfyUI startup failed: {boot_obj.get('error') or 'unknown error'}")

    # ------------------------------------------------------------ Independent Deadline Auto-Stop Timer
    def _schedule_auto_stop(self, session_name: str, deadline_dt: datetime):
        self._cancel_auto_stop(session_name)

        async def _timer():
            try:
                delay = (deadline_dt - datetime.now(TZ)).total_seconds()
                if delay > 0:
                    await asyncio.sleep(delay)
                ms = self.db.get_managed_session(session_name)
                if not ms or ms.get("status") not in ("opening", "running"):
                    return
                self.db.add_event(
                    "auto_stop_triggered",
                    f"Reached configured max runtime ({ms['max_minutes']:g} min); triggering auto-stop [{session_name}]",
                    {"session_name": session_name, "deadline_at": ms["deadline_at"]},
                )
                await self.stop_session(session_name, trigger="auto_timeout", wait=False)
            except asyncio.CancelledError:
                return
            except Exception:
                log.exception("Auto-stop timer error [%s]", session_name)

        self._auto_stop_tasks[session_name] = self._track_task(asyncio.create_task(_timer()))

    def _cancel_auto_stop(self, session_name: str | None):
        if not session_name:
            return
        t = self._auto_stop_tasks.pop(session_name, None)
        if t and not t.done():
            t.cancel()

    # ------------------------------------------------------------ Three-Step Shutdown & Orphan Unassign
    def _make_shutdown_job(
        self,
        *,
        session_name: str | None,
        endpoint: str | None,
        accelerator: str,
        trigger: str,
        wait_total_sec: float,
        before_balance_ccu: float | None,
    ) -> dict:
        job_id = f"stop-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        ts = now_iso()
        stop_title = "Unassign panel-created orphan instance" if trigger == "orphan_unassign" else "Send colab stop command"
        return {
            "job_id": job_id,
            "session_name": session_name,
            "endpoint": endpoint,
            "accelerator": accelerator,
            "trigger": trigger,
            "overall_status": "running",
            "started_at": ts,
            "completed_at": None,
            "steps": {
                "step1_stop": {
                    "status": "pending",
                    "title": stop_title,
                    "detail": "Waiting to send stop command",
                    "started_at": None,
                    "finished_at": None,
                },
                "step2_verify_zero": {
                    "status": "pending",
                    "title": "Verify zero active sessions twice",
                    "detail": "Waiting for Step 1 before verifying session list",
                    "consecutive_absent": 0,
                    "required_absent": 2,
                    "retried_stop": False,
                    "used_unassign_fallback": False,
                    "started_at": None,
                    "finished_at": None,
                },
                "step3_usage_ledger": {
                    "status": "pending",
                    "title": "Delayed colab usage balance-delta reconciliation",
                    "detail": f"Will wait {int(round(wait_total_sec))}s after verified zero to measure balance delta",
                    "wait_total_sec": float(wait_total_sec),
                    "wait_remaining_sec": int(math.ceil(wait_total_sec)),
                    "due_at": None,
                    "check_id": None,
                    "before_balance_ccu": before_balance_ccu,
                    "after_balance_ccu": None,
                    "delta_ccu": None,
                    "ccu_is_estimate": None,
                    "ledger_id": None,
                    "started_at": None,
                    "finished_at": None,
                },
            },
        }

    def _save_and_broadcast_shutdown(self, job: dict):
        self._shutdown_jobs[job["job_id"]] = job
        self.db.save_shutdown_job(job)
        self.panel.broadcast()

    async def stop_session(
        self,
        session_name: str,
        *,
        trigger: str = "manual",
        wait: bool = False,
        usage_wait_sec: float | None = None,
        verify_interval_sec: float | None = None,
        project_title: str | None = None,
    ) -> dict:
        name = (session_name or "").strip()
        if not name:
            raise PowerActionError(422, "session_name cannot be empty")

        self.observe_live_sessions()

        # Reuse an already-running shutdown job for this session idempotently
        for jid, existing in list(self._shutdown_jobs.items()):
            if existing.get("session_name") == name and existing.get("overall_status") == "running":
                t = self._shutdown_tasks.get(jid)
                if wait and t and not t.done():
                    await t
                return self._refresh_shutdown_dynamic_fields(self._shutdown_jobs[jid])

        # External config sessions are strictly read-only and never stopped by this panel
        ext_map = scan_external_sessions(
            self.panel.cfg.get("external_session_configs"),
            own_config_path=self.panel.colab_config,
        )
        for ep, ext_name in ext_map.items():
            if ext_name == name:
                raise PowerActionError(403, f"Stop denied: [{name}] belongs to an external config session (read-only)")

        live_match = None
        for s in self.panel.current:
            if s.get("name") == name:
                live_match = s
                break
        if live_match and live_match.get("endpoint") in ext_map:
            raise PowerActionError(403, f"Stop denied: [{name}] belongs to an external config session (read-only)")

        ms = self.db.get_managed_session(name)
        own_eps = read_session_endpoints_only(self.panel.colab_config)
        sess_cfg_path = ms.get("sessions_config_path") if ms else None
        task_eps = (
            read_session_endpoints_only(sess_cfg_path)
            if sess_cfg_path and os.path.isfile(sess_cfg_path)
            else {}
        )
        is_panel_named = bool(
            (ms and ms.get("status") in ("opening", "running", "stopping"))
            or (name in own_eps)
            or (name in task_eps)
            or (live_match and not live_match.get("orphan"))
        )
        if not is_panel_named:
            raise PowerActionError(404, f"Running panel session not found: {name}")

        # If post-allocation power-on steps (e.g. ComfyUI polling) are still running, cancel power-on first
        if (
            self._active_power_job
            and self._active_power_job.get("session_name") == name
            and self._active_power_task
            and not self._active_power_task.done()
        ):
            self._active_power_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._active_power_task

        self._cancel_auto_stop(name)
        self._cancel_heartbeat(name)
        self._idle_skip_notices.pop(name, None)

        ep = (
            (live_match.get("endpoint") if live_match else None)
            or (ms.get("endpoint") if ms else None)
            or own_eps.get(name)
            or task_eps.get(name)
        )
        acc = (
            (live_match.get("accelerator") if live_match else None)
            or (ms.get("accelerator") if ms else None)
            or "G4"
        )
        sess_started_at = (ms.get("started_at") if ms else None) or (live_match.get("first_seen") if live_match else now_iso())
        before_bal = ms.get("pre_balance_ccu") if ms else None
        if before_bal is None and ms is None:
            latest_u = self.db.latest_usage()
            before_bal = latest_u["balance_ccu"] if latest_u else None

        if ms:
            self.db.update_managed_session_fields(name, status="stopping")

        eff_wait = self._formal_or_override_wait_sec(usage_wait_sec)
        eff_verify = self._formal_or_override_verify_sec(verify_interval_sec)
        resolved_project = project_title or (ms.get("project_title") if ms else None)
        if not resolved_project and trigger == "bootstrap_failed":
            resolved_project = "Panel power-on failure reclaim"

        job = self._make_shutdown_job(
            session_name=name,
            endpoint=ep,
            accelerator=acc,
            trigger=trigger,
            wait_total_sec=max(0.0, eff_wait),
            before_balance_ccu=before_bal,
        )
        if sess_cfg_path:
            job["sessions_config_path"] = sess_cfg_path
        if resolved_project:
            job["project_title"] = resolved_project
        self._save_and_broadcast_shutdown(job)
        self.db.add_event(
            "power_stop_start",
            f"Starting 3-step shutdown: [{name}] {acc} (trigger: {trigger})",
            {"job_id": job["job_id"], "session_name": name, "endpoint": ep, "trigger": trigger},
        )
        self.panel.wake_poll()

        t = self._track_task(
            asyncio.create_task(
                self._execute_shutdown_pipeline(
                    job=job,
                    orphan_only=False,
                    session_started_at=sess_started_at,
                    verify_interval_sec=max(0.0, eff_verify),
                    project_title=resolved_project,
                )
            )
        )
        self._shutdown_tasks[job["job_id"]] = t

        if wait:
            await t
            chk_id = job["steps"]["step3_usage_ledger"].get("check_id")
            if chk_id and chk_id in self._usage_check_tasks:
                await self._usage_check_tasks[chk_id]

        return self._refresh_shutdown_dynamic_fields(self._shutdown_jobs[job["job_id"]])

    async def unassign_orphan(
        self,
        endpoint: str,
        *,
        wait: bool = False,
        usage_wait_sec: float | None = None,
        verify_interval_sec: float | None = None,
    ) -> dict:
        ep = (endpoint or "").strip()
        if not ep:
            raise PowerActionError(422, "endpoint cannot be empty")

        self.observe_live_sessions()

        # Strict authorization: only unnamed orphans created during this workbench's power-on may be unassigned
        ext_map = scan_external_sessions(
            self.panel.cfg.get("external_session_configs"),
            own_config_path=self.panel.colab_config,
        )
        if ep in ext_map:
            raise PowerActionError(
                403,
                f"Unassign denied: instance {ep} belongs to external session [{ext_map[ep]}]",
            )
        for s in self.panel.current:
            if s.get("endpoint") == ep and s.get("name"):
                raise PowerActionError(
                    403,
                    f"Unassign denied: instance {ep} is named session [{s['name']}]; use normal stop endpoint",
                )
        if not self.db.is_panel_known_orphan(ep):
            raise PowerActionError(
                403,
                f"Unassign denied: instance {ep} is not a panel-created orphan (may predate boot or belong to another client)",
            )

        for jid, existing in list(self._shutdown_jobs.items()):
            if existing.get("endpoint") == ep and existing.get("overall_status") == "running":
                t = self._shutdown_tasks.get(jid)
                if wait and t and not t.done():
                    await t
                return self._refresh_shutdown_dynamic_fields(self._shutdown_jobs[jid])

        orphan_row = self.db.get_known_orphan(ep)
        acc = (orphan_row.get("accelerator") if orphan_row else None) or "G4"
        first_seen = (orphan_row.get("first_seen") if orphan_row else None) or now_iso()
        for s in self.panel.current:
            if s.get("endpoint") == ep:
                acc = s.get("accelerator") or acc
                first_seen = s.get("first_seen") or first_seen
                break

        # Prefer pre-boot pre_balance_ccu; if missing, keep None to use duration estimate rather than faking baseline
        before_bal = orphan_row.get("pre_balance_ccu") if orphan_row else None
        if before_bal is None and orphan_row and orphan_row.get("power_job_id"):
            pj = self.db.get_power_job(orphan_row["power_job_id"])
            if pj is not None:
                before_bal = pj.get("pre_balance_ccu")

        eff_wait = self._formal_or_override_wait_sec(usage_wait_sec)
        eff_verify = self._formal_or_override_verify_sec(verify_interval_sec)

        job = self._make_shutdown_job(
            session_name=None,
            endpoint=ep,
            accelerator=acc,
            trigger="orphan_unassign",
            wait_total_sec=max(0.0, eff_wait),
            before_balance_ccu=before_bal,
        )
        self._save_and_broadcast_shutdown(job)
        self.db.add_event(
            "orphan_unassign_start",
            f"Executing targeted single-orphan unassign: {acc} {ep}",
            {"job_id": job["job_id"], "endpoint": ep},
        )
        self.panel.wake_poll()

        t = self._track_task(
            asyncio.create_task(
                self._execute_shutdown_pipeline(
                    job=job,
                    orphan_only=True,
                    session_started_at=first_seen,
                    verify_interval_sec=max(0.0, eff_verify),
                )
            )
        )
        self._shutdown_tasks[job["job_id"]] = t

        if wait:
            await t
            chk_id = job["steps"]["step3_usage_ledger"].get("check_id")
            if chk_id and chk_id in self._usage_check_tasks:
                await self._usage_check_tasks[chk_id]

        return self._refresh_shutdown_dynamic_fields(self._shutdown_jobs[job["job_id"]])

    def _is_target_still_in_listing(
        self,
        listing: list[SessionInfo],
        session_name: str | None,
        endpoint: str | None,
    ) -> bool:
        for s in listing:
            if session_name and s.name == session_name:
                return True
            if endpoint and s.endpoint == endpoint:
                return True
        return False

    def _on_managed_session_zeroed(self, session_name: str | None, ended_at: str | None = None) -> str | None:
        """On verified zero, mark stopped/ended_at, sync power-on card, and bind overlap group if concurrent managed sessions exist."""
        if not session_name:
            return None
        self._idle_skip_notices.pop(session_name, None)
        ts = ended_at or now_iso()
        cur_ms = self.db.get_managed_session(session_name)
        self.db.update_managed_session_fields(session_name, status="stopped", ended_at=ts)
        self._mark_power_job_session_stopped(session_name)

        active_others = [
            m
            for m in self.db.active_managed_sessions()
            if m.get("session_name") != session_name and m.get("status") in ("running", "stopping")
        ]
        group_id = cur_ms.get("overlap_group_id") if cur_ms else None
        if active_others:
            if not group_id:
                group_id = next((m.get("overlap_group_id") for m in active_others if m.get("overlap_group_id")), None)
            if not group_id:
                group_id = f"ovg-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
            names = [m["session_name"] for m in active_others] + [session_name]
            self.db.assign_overlap_group(names, group_id)
        return group_id

    async def _execute_shutdown_pipeline(
        self,
        *,
        job: dict,
        orphan_only: bool,
        session_started_at: str | None,
        verify_interval_sec: float,
        project_title: str | None = None,
    ):
        s1 = job["steps"]["step1_stop"]
        s2 = job["steps"]["step2_verify_zero"]
        s3 = job["steps"]["step3_usage_ledger"]
        session_name = job.get("session_name")
        endpoint = job.get("endpoint")
        sess_cfg_path = job.get("sessions_config_path")
        stop_adapter = self._adapter_for_sessions_config(sess_cfg_path)
        label = session_name or endpoint or "unknown"

        try:
            # ---------------- Step 1: Send stop / unassign command ----------------
            s1["status"] = "running"
            s1["started_at"] = now_iso()
            s1["detail"] = f"Stopping {label}..."
            self._save_and_broadcast_shutdown(job)

            if orphan_only:
                await asyncio.to_thread(stop_adapter.unassign_endpoint, str(endpoint), None, 60)
                s1["detail"] = f"Unassigned targeted orphan instance {endpoint}"
            else:
                try:
                    await asyncio.to_thread(stop_adapter.stop_session, str(session_name), 120)
                    s1["detail"] = f"colab stop -s {session_name} completed"
                except ColabError as stop_exc:
                    if endpoint:
                        await asyncio.to_thread(
                            stop_adapter.unassign_endpoint,
                            endpoint,
                            session_name,
                            60,
                        )
                        s2["used_unassign_fallback"] = True
                        s1["detail"] = f"colab stop failed ({stop_exc.message[:120]}); fell back to single-endpoint unassign"
                    else:
                        raise
            s1["status"] = "done"
            s1["finished_at"] = now_iso()
            stopped_at = s1["finished_at"]

            # ---------------- Step 2: Verify zero twice in colab sessions ----------------
            s2["status"] = "running"
            s2["started_at"] = now_iso()
            s2["detail"] = "Running 1/2 colab sessions verification..."
            self._save_and_broadcast_shutdown(job)

            consecutive_absent = 0
            retried_fallback = False
            max_verify_rounds = 6
            for round_idx in range(max_verify_rounds):
                await self.panel.poll_once()
                self.observe_live_sessions()
                if self.panel.sessions_error is not None:
                    raise ColabError(f"colab sessions failed while verifying zero: {self.panel.sessions_error}")

                live_infos = [
                    SessionInfo(
                        name=r.get("name"),
                        accelerator=r.get("accelerator") or "?",
                        endpoint=r.get("endpoint"),
                        orphan=bool(r.get("orphan")),
                    )
                    for r in self.panel.current
                    if int(r.get("missing_streak") or 0) == 0
                ]
                still_there = self._is_target_still_in_listing(live_infos, session_name, endpoint)
                if not still_there and stop_adapter is not self.panel.adapter and sess_cfg_path and os.path.isfile(sess_cfg_path):
                    extra_infos = await asyncio.to_thread(stop_adapter.sessions)
                    if self._is_target_still_in_listing(extra_infos, session_name, endpoint):
                        still_there = True
                if not still_there:
                    consecutive_absent += 1
                    s2["consecutive_absent"] = consecutive_absent
                    s2["detail"] = f"Verification {consecutive_absent}/2 confirmed target absent"
                    self._save_and_broadcast_shutdown(job)
                    if consecutive_absent >= 2:
                        break
                    if verify_interval_sec > 0:
                        await asyncio.sleep(verify_interval_sec)
                else:
                    consecutive_absent = 0
                    s2["consecutive_absent"] = 0
                    if not retried_fallback:
                        retried_fallback = True
                        s2["retried_stop"] = True
                        s2["detail"] = "Target still present on first check; retrying stop with single-endpoint unassign fallback..."
                        self._save_and_broadcast_shutdown(job)
                        if session_name:
                            with contextlib.suppress(ColabError):
                                await asyncio.to_thread(stop_adapter.stop_session, session_name, 120)
                        if endpoint:
                            s2["used_unassign_fallback"] = True
                            with contextlib.suppress(ColabError):
                                await asyncio.to_thread(
                                    stop_adapter.unassign_endpoint,
                                    endpoint,
                                    session_name,
                                    60,
                                )
                    if round_idx + 1 < max_verify_rounds and verify_interval_sec > 0:
                        await asyncio.sleep(verify_interval_sec)

            if consecutive_absent < 2:
                raise ColabError(f"Target [{label}] did not disappear across two consecutive colab sessions checks after retries")

            verified_zero_at = now_iso()
            s2["status"] = "done"
            s2["finished_at"] = verified_zero_at
            s2["detail"] = "Verified target absent in 2 consecutive colab sessions polls (verified_zero)"

            if orphan_only and endpoint:
                self.db.mark_orphan_unassigned(endpoint, ts=verified_zero_at)

            group_id = self._on_managed_session_zeroed(session_name, ended_at=verified_zero_at)
            ext_overlap = self._has_live_external_or_unknown()
            if session_name:
                ms_latest = self.db.get_managed_session(session_name)
                if ms_latest and ms_latest.get("had_external_overlap"):
                    ext_overlap = True

            self.db.add_event(
                "power_stop_verified_zero",
                f"Shutdown verified zero: [{label}] absent across 2 consecutive colab sessions polls (verified_zero)",
                {"job_id": job["job_id"], "session_name": session_name, "endpoint": endpoint},
                ts=verified_zero_at,
            )

            # ---------------- Step 3: Create independent persistent post-stop balance check ----------------
            wait_sec = float(s3["wait_total_sec"])
            due_dt = datetime.now(TZ) + timedelta(seconds=wait_sec)
            due_iso = due_dt.isoformat(timespec="milliseconds")
            before_bal = s3.get("before_balance_ccu")
            check_id = self.db.create_post_stop_check(
                shutdown_job_id=job["job_id"],
                session_name=session_name,
                endpoint=endpoint,
                accelerator=job["accelerator"],
                started_at=session_started_at,
                stopped_at=stopped_at,
                verified_zero_at=verified_zero_at,
                due_at=due_iso,
                wait_sec=wait_sec,
                baseline_balance_ccu=before_bal,
                project=project_title,
                overlap_group_id=group_id,
                external_overlap=ext_overlap,
                force_estimate=bool(ext_overlap or before_bal is None),
            )
            s3["status"] = "waiting"
            s3["started_at"] = verified_zero_at
            s3["due_at"] = due_iso
            s3["check_id"] = check_id
            s3["wait_remaining_sec"] = self._compute_remaining_sec(due_iso)
            s3["detail"] = f"Runtime verified zero; independent countdown ({s3['wait_remaining_sec']}s remaining) before balance-delta reconciliation"
            self._save_and_broadcast_shutdown(job)

            self._spawn_post_stop_check_task(check_id)

        except Exception as exc:
            err_text = exc.message if isinstance(exc, ColabError) else f"{type(exc).__name__}: {exc}"
            ts_err = now_iso()
            if s1["status"] == "running":
                s1["status"] = "failed"
                s1["finished_at"] = ts_err
                s1["detail"] = err_text
            elif s2["status"] == "running":
                s2["status"] = "failed"
                s2["finished_at"] = ts_err
                s2["detail"] = err_text
            job["overall_status"] = "failed"
            job["completed_at"] = ts_err
            self.db.add_event(
                "power_stop_failed",
                f"Shutdown verification failed [{label}]: {err_text}",
                {"job_id": job["job_id"], "error": err_text},
                ts=ts_err,
            )
            self._save_and_broadcast_shutdown(job)

    # ------------------------------------------------------------ Independent Post-Stop Reconciliation (Isolated from 30s Poll)
    def _spawn_post_stop_check_task(self, check_id: int):
        existing = self._usage_check_tasks.get(check_id)
        if existing and not existing.done():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            loop = self._loop
            if loop is not None and not loop.is_closed() and loop.is_running():
                loop.call_soon_threadsafe(self._spawn_post_stop_check_task, check_id)
            return
        t = self._track_task(asyncio.create_task(self._run_post_stop_check(check_id)))
        self._usage_check_tasks[check_id] = t

    @staticmethod
    def _calc_alloc_sec(
        sessions: list[dict] | None,
        fallback_started_at: str | None,
        fallback_ended_at: str | None,
    ) -> float:
        """Compute elapsed seconds from session allocation to verified zero."""
        if sessions:
            total_sec = 0.0
            for m in sessions:
                st_dt = parse_iso(m.get("started_at"))
                ed_dt = parse_iso(m.get("ended_at")) or parse_iso(fallback_ended_at) or datetime.now(TZ)
                if st_dt:
                    total_sec += max(0.0, (ed_dt - st_dt).total_seconds())
            return total_sec

        st_dt = parse_iso(fallback_started_at)
        ed_dt = parse_iso(fallback_ended_at) or datetime.now(TZ)
        return max(0.0, (ed_dt - st_dt).total_seconds()) if st_dt else 0.0

    def _estimate_duration_ccu(
        self,
        sessions: list[dict] | None,
        fallback_started_at: str | None,
        fallback_ended_at: str | None,
        fallback_acc: str,
    ) -> tuple[float, float, str]:
        """Estimate CCU from runtime duration x hourly rate (summing across overlap group). Returns (est_ccu, total_min, desc)."""
        if sessions:
            total_ccu = 0.0
            total_min = 0.0
            parts = []
            for m in sessions:
                st_dt = parse_iso(m.get("started_at"))
                ed_dt = parse_iso(m.get("ended_at")) or parse_iso(fallback_ended_at) or datetime.now(TZ)
                dur_hr = max(0.0, (ed_dt - st_dt).total_seconds() / 3600.0) if st_dt else 0.0
                m_acc = (m.get("accelerator") or fallback_acc or "G4").split("+")[0].strip()
                rate = float(self.panel.rates.get(m_acc, 0.0))
                total_ccu += dur_hr * rate
                total_min += dur_hr * 60.0
                parts.append(f"{m.get('session_name')}({dur_hr * 60:.1f}m x {rate})")
            return round(total_ccu, 4), round(total_min, 1), " + ".join(parts)

        st_dt = parse_iso(fallback_started_at)
        ed_dt = parse_iso(fallback_ended_at) or datetime.now(TZ)
        dur_hr = max(0.0, (ed_dt - st_dt).total_seconds() / 3600.0) if st_dt else 0.0
        rate = float(self.panel.rates.get(fallback_acc, 0.0))
        return round(dur_hr * rate, 4), round(dur_hr * 60.0, 1), f"{dur_hr * 60:.1f} min x {rate} CCU/h"

    async def _run_post_stop_check(self, check_id: int):
        try:
            row = self.db.get_post_stop_check(check_id)
            if not row or row["status"] == "completed":
                return

            shutdown_job_id = row.get("shutdown_job_id")
            job = (
                self._shutdown_jobs.get(shutdown_job_id)
                if shutdown_job_id
                else None
            ) or (self.db.get_shutdown_job(shutdown_job_id) if shutdown_job_id else None)
            if job:
                self._shutdown_jobs[job["job_id"]] = job

            due_dt = parse_iso(row["due_at"])
            if due_dt:
                while True:
                    rem = (due_dt - datetime.now(TZ)).total_seconds()
                    if rem <= 0:
                        break
                    step_sleep = rem if rem <= 5.0 else min(5.0, rem)
                    await asyncio.sleep(step_sleep)
                    if job:
                        s3 = job["steps"]["step3_usage_ledger"]
                        s3["wait_remaining_sec"] = self._compute_remaining_sec(row["due_at"])
                        s3["detail"] = f"Runtime verified zero; independent countdown ({s3['wait_remaining_sec']}s remaining) before balance-delta reconciliation"
                        self.panel.broadcast()

            self.observe_live_sessions()

            async with self._ledger_settle_lock:
                row = self.db.get_post_stop_check(check_id)
                if not row or row["status"] == "completed":
                    return

                sname = row.get("session_name")
                ms_row = self.db.get_managed_session(sname) if sname else None
                group_id = row.get("overlap_group_id") or (ms_row.get("overlap_group_id") if ms_row else None)
                if group_id and not row.get("overlap_group_id"):
                    self.db.update_post_stop_check(check_id, overlap_group_id=group_id)

                group_sessions: list[dict] = []
                if group_id:
                    group_sessions = self.db.managed_sessions_by_overlap_group(group_id)
                    still_active = [
                        m for m in group_sessions if m.get("status") in ("running", "stopping")
                    ]
                    other_pending = [
                        c
                        for c in self.db.post_stop_checks_by_overlap_group(group_id)
                        if c["id"] != check_id and c["status"] in ("pending", "running")
                    ]
                    if still_active or other_pending:
                        done_ts = now_iso()
                        self.db.update_post_stop_check(
                            check_id,
                            status="completed",
                            delta_ccu=0.0,
                            ccu_is_estimate=bool(row.get("external_overlap") or row.get("force_estimate")),
                            ledger_id=None,
                            completed_at=done_ts,
                        )
                        self.db.add_event(
                            "post_stop_deferred_to_overlap_group",
                            f"Session [{sname or row.get('endpoint')}] deferred to final member of overlap group [{group_id}] for merged reconciliation",
                            {"check_id": check_id, "overlap_group_id": group_id},
                            ts=done_ts,
                        )
                        if job:
                            s3 = job["steps"]["step3_usage_ledger"]
                            s3.update(
                                status="done",
                                wait_remaining_sec=0,
                                finished_at=done_ts,
                                detail=f"Other sessions in overlap group ({group_id}) are still active or pending; deferred to merged reconciliation",
                            )
                            job["overall_status"] = "completed"
                            job["completed_at"] = done_ts
                            self._save_and_broadcast_shutdown(job)
                        else:
                            self.panel.broadcast()
                        return

                self.db.update_post_stop_check(check_id, status="running")
                if job:
                    s3 = job["steps"]["step3_usage_ledger"]
                    s3["status"] = "running"
                    s3["wait_remaining_sec"] = 0
                    s3["detail"] = "Countdown finished; querying colab usage for balance-delta reconciliation..."
                    self._save_and_broadcast_shutdown(job)

                is_overlap_merge = bool(group_id and len(group_sessions) > 1)
                if is_overlap_merge:
                    merged_names = list(
                        dict.fromkeys(m["session_name"] for m in group_sessions if m.get("session_name"))
                    )
                    if sname and sname not in merged_names:
                        merged_names.append(sname)
                    label = " + ".join(merged_names)
                    acc_list = list(
                        dict.fromkeys((m.get("accelerator") or "G4") for m in group_sessions)
                    )
                    acc = " + ".join(acc_list) if len(acc_list) > 1 else (acc_list[0] if acc_list else "G4")
                    before_bal = group_sessions[0].get("pre_balance_ccu")
                    if before_bal is None:
                        before_bal = row.get("baseline_balance_ccu")
                    ext_overlap = bool(
                        row.get("external_overlap")
                        or any(m.get("had_external_overlap") for m in group_sessions)
                        or any(
                            c.get("external_overlap")
                            for c in self.db.post_stop_checks_by_overlap_group(group_id)
                        )
                    )
                    project_name = (
                        row.get("project")
                        or next((m.get("project_title") for m in group_sessions if m.get("project_title")), None)
                        or "Panel standalone boot"
                    )
                else:
                    label = sname or row.get("endpoint") or f"check-{check_id}"
                    acc = row.get("accelerator") or (ms_row.get("accelerator") if ms_row else None) or "G4"
                    before_bal = row.get("baseline_balance_ccu")
                    ext_overlap = bool(
                        row.get("external_overlap")
                        or (ms_row and ms_row.get("had_external_overlap"))
                    )
                    project_name = (
                        row.get("project")
                        or (ms_row.get("project_title") if ms_row else None)
                        or ("Panel standalone boot" if sname else "Panel orphan reclaim")
                    )

                usage_payload = await self.panel.refresh_usage(f"Post-stop reconciliation [{label}]")
                after_bal = usage_payload.get("balance_ccu")

                wait_sec = float(row["wait_sec"])
                short_real_wait = self.mode == "real" and wait_sec < FORMAL_POST_STOP_WAIT_SEC
                missing_baseline = before_bal is None or after_bal is None
                est_dur_ccu, _, dur_desc = self._estimate_duration_ccu(
                    group_sessions if is_overlap_merge else None,
                    row.get("started_at"),
                    row.get("verified_zero_at"),
                    acc.split("+")[0].strip(),
                )
                alloc_sec = self._calc_alloc_sec(
                    group_sessions if is_overlap_merge else None,
                    row.get("started_at"),
                    row.get("verified_zero_at") or row.get("stopped_at"),
                )
                diff_ccu = (
                    round(max(0.0, float(before_bal) - float(after_bal)), 4)
                    if not missing_baseline
                    else None
                )
                merge_tag = f" (merged sessions: {label})" if is_overlap_merge else ""
                is_g4_zero_lag = (
                    not missing_baseline
                    and "G4" in acc.upper()
                    and alloc_sec > 60.0
                    and diff_ccu == 0.0
                )

                if ext_overlap:
                    delta_ccu = est_dur_ccu if est_dur_ccu > 0 else (diff_ccu if diff_ccu is not None else 0.0)
                    is_est = True
                    count_in_total = False
                    src_label = "panel_external_overlap_estimate"
                    note = f"Est: Estimated with external concurrent session{merge_tag} ({dur_desc})"
                elif missing_baseline:
                    delta_ccu = est_dur_ccu
                    is_est = True
                    count_in_total = True
                    src_label = "panel_duration_estimate"
                    note = f"Est: Missing pre-boot balance baseline; estimated by duration {dur_desc}{merge_tag}"
                elif is_g4_zero_lag:
                    delta_ccu = 0.0
                    is_est = True
                    count_in_total = False
                    src_label = "colab_usage_zero_lag_estimate"
                    alloc_sec_display = int(round(alloc_sec))
                    note = (
                        f"Est: G4 allocated {alloc_sec_display}s ({dur_desc}, ref ~{est_dur_ccu} CCU), "
                        f"balance delta 0.00 CCU pending reconciliation (will recheck after delay or before next boot){merge_tag}"
                    )
                elif short_real_wait:
                    delta_ccu = float(diff_ccu)
                    is_est = True
                    count_in_total = True
                    src_label = "colab_usage_diff_short_wait"
                    note = (
                        f"Est: Wait under 180s (actual {int(round(wait_sec))}s); "
                        f"balance delta {before_bal} -> {after_bal} CCU marked estimated{merge_tag}"
                    )
                elif row.get("force_estimate"):
                    delta_ccu = float(diff_ccu)
                    is_est = True
                    count_in_total = True
                    src_label = "panel_forced_estimate"
                    note = f"Est: Post-stop balance delta {before_bal} -> {after_bal} CCU{merge_tag}"
                else:
                    delta_ccu = float(diff_ccu)
                    is_est = False
                    count_in_total = True
                    src_label = "mock_usage_diff" if self.mode == "mock" else "colab_usage_diff"
                    if is_overlap_merge:
                        note = (
                            f"Overlap group merged measurement (merged sessions: {label}): "
                            f"{before_bal} -> {after_bal} CCU (wait {int(round(wait_sec))}s)"
                        )
                    else:
                        note = f"Measured post-stop balance delta: {before_bal} -> {after_bal} CCU (wait {int(round(wait_sec))}s)"

                done_ts = now_iso()
                today_str = datetime.now(TZ).strftime("%Y-%m-%d")
                ledger_id = f"L-panel-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{check_id}"
                self.db.insert_ledger_entry(
                    entry_id=ledger_id,
                    date=today_str,
                    project=project_name,
                    machine=acc,
                    session=label,
                    ccu=delta_ccu,
                    ccu_is_estimate=is_est,
                    note=note,
                    source=src_label,
                    count_in_total=count_in_total,
                    executor=self.panel.host_alias,
                    raw={
                        "check_id": check_id,
                        "shutdown_job_id": shutdown_job_id,
                        "before_balance_ccu": before_bal,
                        "after_balance_ccu": after_bal,
                        "wait_sec": wait_sec,
                        "alloc_sec": round(alloc_sec, 1),
                        "est_dur_ccu": est_dur_ccu,
                        "overlap_group_id": group_id,
                        "external_overlap": ext_overlap,
                    },
                )

                lag_due_iso: str | None = None
                if is_g4_zero_lag:
                    lag_wait_sec = self._zero_lag_recheck_wait_sec()
                    lag_due_iso = (datetime.now(TZ) + timedelta(seconds=lag_wait_sec)).isoformat(timespec="milliseconds")

                self.db.update_post_stop_check(
                    check_id,
                    status="completed",
                    settled_balance_ccu=after_bal,
                    delta_ccu=delta_ccu,
                    ccu_is_estimate=is_est,
                    external_overlap=ext_overlap,
                    ledger_id=ledger_id,
                    lag_pending=bool(is_g4_zero_lag),
                    lag_recheck_due_at=lag_due_iso,
                    completed_at=done_ts,
                )
                if is_g4_zero_lag:
                    self._spawn_zero_lag_recheck_task(check_id)

                # Backfill non-takeover task_runs actual CCU, estimate flag, and terminal phase by session_name
                backfill_names = list(
                    dict.fromkeys(
                        [m.get("session_name") for m in group_sessions if m.get("session_name")]
                        + ([sname] if sname else [])
                    )
                )
                for sn in backfill_names:
                    self.db.backfill_task_runs_by_session(
                        sn,
                        actual_ccu=None if is_overlap_merge else delta_ccu,
                        actual_ccu_is_estimate=True if is_overlap_merge else is_est,
                        phase="completed",
                        ledger_id=ledger_id,
                    )
                self.db.add_event(
                    "ledger_recorded",
                    f"Post-stop ledger recorded [{label}]: {delta_ccu} CCU ({'Est' if is_est else 'measured delta'}, entry {ledger_id})",
                    {
                        "ledger_id": ledger_id,
                        "session": label,
                        "ccu": delta_ccu,
                        "ccu_is_estimate": is_est,
                        "count_in_total": count_in_total,
                        "overlap_group_id": group_id,
                    },
                    ts=done_ts,
                )

                if job:
                    s3 = job["steps"]["step3_usage_ledger"]
                    s3.update(
                        status="done",
                        wait_remaining_sec=0,
                        after_balance_ccu=after_bal,
                        delta_ccu=delta_ccu,
                        ccu_is_estimate=is_est,
                        ledger_id=ledger_id,
                        finished_at=done_ts,
                        detail=f"{'Estimated' if is_est else 'Measured'} usage {delta_ccu} CCU recorded in ledger ({ledger_id})",
                    )
                    job["overall_status"] = "completed"
                    job["completed_at"] = done_ts
                    self._save_and_broadcast_shutdown(job)
                else:
                    self.panel.broadcast()

        except asyncio.CancelledError:
            return
        except Exception as exc:
            err_text = exc.message if isinstance(exc, ColabError) else f"{type(exc).__name__}: {exc}"
            ts_err = now_iso()
            self.db.update_post_stop_check(check_id, status="failed", error=err_text, completed_at=ts_err)
            row = self.db.get_post_stop_check(check_id)
            shutdown_job_id = row.get("shutdown_job_id") if row else None
            job = self._shutdown_jobs.get(shutdown_job_id) if shutdown_job_id else None
            if job:
                s3 = job["steps"]["step3_usage_ledger"]
                s3["status"] = "failed"
                s3["finished_at"] = ts_err
                s3["detail"] = f"Delayed balance check failed: {err_text}"
                job["overall_status"] = "failed"
                job["completed_at"] = ts_err
                self._save_and_broadcast_shutdown(job)
            self.db.add_event("post_stop_usage_error", f"Post-stop reconciliation failed (#{check_id}): {err_text}", ts=ts_err)
        finally:
            self._usage_check_tasks.pop(check_id, None)

    def _cancel_zero_lag_recheck(self, check_id: int):
        t = self._lag_recheck_tasks.pop(check_id, None)
        if t and not t.done():
            t.cancel()

    def _spawn_zero_lag_recheck_task(self, check_id: int):
        existing = self._lag_recheck_tasks.get(check_id)
        if existing and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = self._loop
        if loop and loop.is_running():
            def _launch():
                if check_id in self._lag_recheck_tasks and not self._lag_recheck_tasks[check_id].done():
                    return
                self._lag_recheck_tasks[check_id] = self._track_task(
                    asyncio.create_task(self._run_zero_lag_recheck(check_id))
                )
            loop.call_soon_threadsafe(_launch)

    async def _run_zero_lag_recheck(self, check_id: int):
        """Independent delayed recheck coroutine for zero-delta G4 entries; queries colab usage when idle to backfill lagging CCU."""
        try:
            row = self.db.get_post_stop_check(check_id)
            if not row or not bool(row.get("lag_pending")):
                return
            due_dt = parse_iso(row.get("lag_recheck_due_at"))
            if due_dt:
                while True:
                    rem = (due_dt - datetime.now(TZ)).total_seconds()
                    if rem <= 0:
                        break
                    await asyncio.sleep(min(5.0, rem))
                    cur = self.db.get_post_stop_check(check_id)
                    if not cur or not bool(cur.get("lag_pending")):
                        return

            self.observe_live_sessions()
            active_ms = [
                m for m in self.db.active_managed_sessions()
                if m.get("status") in ("opening", "running", "stopping")
            ]
            has_live = bool(
                active_ms
                or any(int(s.get("missing_streak") or 0) == 0 for s in self.panel.current)
                or self._has_live_external_or_unknown()
            )
            if has_live:
                self.close_pending_zero_lag_without_backfill(reason=f"live sessions present during delayed recheck #{check_id}")
                return

            sname = row.get("session_name") or f"check-{check_id}"
            usage_payload = await self.panel.refresh_usage(f"Delayed lag recheck [{sname}]")
            latest_bal = usage_payload.get("balance_ccu")
            async with self._ledger_settle_lock:
                self.settle_pending_zero_lag_with_balance(
                    latest_bal,
                    trigger=f"delayed lag recheck [{sname}]",
                    close_if_still_zero=True,
                    only_check_id=check_id,
                )
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning("Zero-delta lag recheck error (#%s): %s", check_id, exc)
        finally:
            self._lag_recheck_tasks.pop(check_id, None)

    def close_pending_zero_lag_without_backfill(self, *, reason: str) -> int:
        """Safely close pending zero-delta entries when external/other live sessions overlap so unrelated usage is never counted as measured."""
        pending = self.db.pending_zero_lag_checks()
        if not pending:
            return 0
        ts = now_iso()
        closed = 0
        for chk in pending:
            cid = int(chk["id"])
            self._cancel_zero_lag_recheck(cid)
            self.db.update_post_stop_check(cid, lag_pending=False, lag_settled_at=ts)
            closed += 1
            self.db.add_event(
                "zero_lag_closed_unsettled",
                f"Pending zero-delta entry #{cid} closed without backfill (reason: {reason})",
                {"check_id": cid, "reason": reason},
                ts=ts,
            )
        return closed

    def settle_pending_zero_lag_with_balance(
        self,
        measured_balance_ccu: float | None,
        *,
        trigger: str,
        close_if_still_zero: bool = True,
        only_check_id: int | None = None,
        now_dt: datetime | None = None,
    ) -> list[dict]:
        """Reconcile pending zero-delta G4 entries against a newly measured idle baseline; if elapsed since completed_at (fallback stopped_at/verified_zero_at/created_at) exceeds 2*zero_lag_recheck_wait_sec, keep Est flag and never double-count."""
        pending = self.db.pending_zero_lag_checks()
        if only_check_id is not None:
            pending = [c for c in pending if int(c["id"]) == int(only_check_id)]
        if not pending or measured_balance_ccu is None:
            return []

        eff_now = now_dt if now_dt is not None else datetime.now(TZ)
        if eff_now.tzinfo is None:
            eff_now = eff_now.replace(tzinfo=TZ)
        ts = eff_now.isoformat(timespec="seconds")
        max_clean_sec = 2.0 * self._zero_lag_recheck_wait_sec()
        settled_items: list[dict] = []
        has_live_ext = self._has_live_external_or_unknown()

        for chk in pending:
            cid = int(chk["id"])
            if bool(chk.get("external_overlap")) or has_live_ext:
                self._cancel_zero_lag_recheck(cid)
                self.db.update_post_stop_check(cid, lag_pending=False, lag_settled_at=ts, external_overlap=True)
                continue

            # Anti-double-count guardrail: confirm no later completed post_stop_checks already deducted balance after cid
            later_deducted = self.db._one(
                "SELECT id FROM post_stop_checks WHERE id>? AND status='completed' AND COALESCE(delta_ccu, 0) > 0 LIMIT 1",
                (cid,),
            )
            if later_deducted is not None:
                self._cancel_zero_lag_recheck(cid)
                self.db.update_post_stop_check(cid, lag_pending=False, lag_settled_at=ts)
                continue

            base_settled = chk.get("settled_balance_ccu")
            if base_settled is None:
                base_settled = chk.get("baseline_balance_ccu")
            if base_settled is None:
                self._cancel_zero_lag_recheck(cid)
                self.db.update_post_stop_check(cid, lag_pending=False, lag_settled_at=ts)
                continue

            lag_diff = round(max(0.0, float(base_settled) - float(measured_balance_ccu)), 4)
            if lag_diff <= 0.0:
                if close_if_still_zero:
                    self._cancel_zero_lag_recheck(cid)
                    self.db.update_post_stop_check(cid, lag_pending=False, lag_settled_at=ts)
                continue

            self._cancel_zero_lag_recheck(cid)
            anchor_iso = (
                chk.get("completed_at")
                or chk.get("stopped_at")
                or chk.get("verified_zero_at")
                or chk.get("created_at")
            )
            anchor_dt = parse_iso(anchor_iso)
            if anchor_dt is not None and anchor_dt.tzinfo is None:
                anchor_dt = anchor_dt.replace(tzinfo=eff_now.tzinfo)
            elapsed_sec: float | None = (eff_now - anchor_dt).total_seconds() if anchor_dt is not None else None
            is_long_delay = bool(anchor_dt is None or (elapsed_sec is not None and elapsed_sec > max_clean_sec))

            wait_sec = float(chk.get("wait_sec") or 0.0)
            short_real_wait = self.mode == "real" and wait_sec < FORMAL_POST_STOP_WAIT_SEC
            force_est = bool(chk.get("force_estimate"))
            new_is_est = bool(force_est or short_real_wait or is_long_delay)
            if force_est:
                new_src = "panel_forced_estimate"
            elif is_long_delay:
                new_src = "colab_usage_diff_long_delay_estimate"
            elif short_real_wait:
                new_src = "colab_usage_diff_short_wait"
            elif self.mode == "mock":
                new_src = "mock_usage_diff"
            else:
                new_src = "colab_usage_diff"

            before_bal = chk.get("baseline_balance_ccu")
            group_id = chk.get("overlap_group_id")
            group_sessions = self.db.managed_sessions_by_overlap_group(group_id) if group_id else []
            is_overlap_merge = bool(group_id and len(group_sessions) > 1)
            sname = chk.get("session_name")
            if is_overlap_merge:
                merged_names = list(dict.fromkeys(m["session_name"] for m in group_sessions if m.get("session_name")))
                if sname and sname not in merged_names:
                    merged_names.append(sname)
                label = " + ".join(merged_names)
                merge_tag = f" (merged sessions: {label})"
            else:
                label = sname or chk.get("endpoint") or f"check-{cid}"
                merge_tag = ""

            if is_long_delay:
                elapsed_desc = (
                    f"{int(round(elapsed_sec))}s after stop reconciliation (>{int(round(max_clean_sec))}s)"
                    if elapsed_sec is not None
                    else "missing stop reconciliation timestamp"
                )
                new_note = (
                    f"Est: Delayed post-stop balance backfill ({elapsed_desc}, interval too long; external usage may be mixed in): "
                    f"{before_bal} -> {measured_balance_ccu} CCU "
                    f"(initial post-stop settled {base_settled} CCU, reconciled via {trigger}){merge_tag}"
                )
            else:
                prefix = "Est: " if new_is_est else ""
                new_note = (
                    f"{prefix}Measured post-stop balance delta (verified backfill): {before_bal} -> {measured_balance_ccu} CCU "
                    f"(initial post-stop settled {base_settled} CCU, reconciled via {trigger}){merge_tag}"
                )

            elapsed_rounded = round(elapsed_sec, 3) if elapsed_sec is not None else None
            ledger_id = chk.get("ledger_id")
            if ledger_id:
                self.db.update_ledger_entry(
                    ledger_id,
                    ccu=lag_diff,
                    ccu_is_estimate=new_is_est,
                    count_in_total=True,
                    source=new_src,
                    note=new_note,
                    raw_patch={
                        "after_balance_ccu": measured_balance_ccu,
                        "initial_settled_balance_ccu": base_settled,
                        "lag_recovered_ccu": lag_diff,
                        "lag_recovered_by": trigger,
                        "lag_recovered_at": ts,
                        "lag_elapsed_sec": elapsed_rounded,
                        "lag_long_delay": is_long_delay,
                    },
                )

            self.db.update_post_stop_check(
                cid,
                settled_balance_ccu=measured_balance_ccu,
                delta_ccu=lag_diff,
                ccu_is_estimate=new_is_est,
                lag_pending=False,
                lag_settled_at=ts,
            )

            backfill_names = list(
                dict.fromkeys(
                    [m.get("session_name") for m in group_sessions if m.get("session_name")]
                    + ([sname] if sname else [])
                )
            )
            for sn in backfill_names:
                self.db.backfill_task_runs_by_session(
                    sn,
                    actual_ccu=None if is_overlap_merge else lag_diff,
                    actual_ccu_is_estimate=True if is_overlap_merge else new_is_est,
                    phase="completed",
                    ledger_id=ledger_id,
                )

            if is_long_delay:
                s3_detail = f"Delayed usage {lag_diff} CCU recorded via estimated reconciliation in ledger ({ledger_id}, interval too long; external usage may be mixed in)"
                evt_msg = (
                    f"Delayed CCU reconciliation completed [{label}]: estimated reconciliation {lag_diff} CCU "
                    f"(interval too long; external usage may be mixed in, {before_bal} -> {measured_balance_ccu} CCU, entry {ledger_id})"
                )
            elif new_is_est:
                s3_detail = f"Delayed usage {lag_diff} CCU recorded via estimated reconciliation in ledger ({ledger_id})"
                evt_msg = (
                    f"Delayed CCU reconciliation completed [{label}]: estimated reconciliation {lag_diff} CCU "
                    f"({before_bal} -> {measured_balance_ccu} CCU, entry {ledger_id})"
                )
            else:
                s3_detail = f"Delayed usage {lag_diff} CCU recorded via verified reconciliation (verified backfill) in ledger ({ledger_id})"
                evt_msg = (
                    f"Delayed CCU reconciliation completed [{label}]: verified reconciliation / verified backfill {lag_diff} CCU "
                    f"({before_bal} -> {measured_balance_ccu} CCU, entry {ledger_id})"
                )

            shutdown_job_id = chk.get("shutdown_job_id")
            sj = (
                self._shutdown_jobs.get(shutdown_job_id)
                if shutdown_job_id
                else None
            ) or (self.db.get_shutdown_job(shutdown_job_id) if shutdown_job_id else None)
            if sj and "steps" in sj and "step3_usage_ledger" in sj["steps"]:
                s3 = sj["steps"]["step3_usage_ledger"]
                s3.update(
                    after_balance_ccu=measured_balance_ccu,
                    delta_ccu=lag_diff,
                    ccu_is_estimate=new_is_est,
                    detail=s3_detail,
                )
                self._shutdown_jobs[sj["job_id"]] = sj
                self.db.save_shutdown_job(sj)

            self.db.add_event(
                "zero_lag_ccu_recovered",
                evt_msg,
                {
                    "check_id": cid,
                    "ledger_id": ledger_id,
                    "ccu": lag_diff,
                    "ccu_is_estimate": new_is_est,
                    "lag_elapsed_sec": elapsed_rounded,
                    "lag_long_delay": is_long_delay,
                    "trigger": trigger,
                },
                ts=ts,
            )
            settled_items.append(
                {
                    "check_id": cid,
                    "ledger_id": ledger_id,
                    "ccu": lag_diff,
                    "ccu_is_estimate": new_is_est,
                    "lag_long_delay": is_long_delay,
                }
            )

        if settled_items:
            self.panel.broadcast()
        return settled_items

    # ------------------------------------------------------------ Task Engine Coordination API
    def register_task_session(
        self,
        session_name: str,
        accelerator: str = "G4",
        max_minutes: float = 90.0,
        sessions_config_path: str | None = None,
        pre_balance_ccu: float | None = None,
        project_title: str | None = None,
        *,
        endpoint: str | None = None,
        started_at: str | None = None,
    ) -> dict:
        """Register a managed session before task provisioning/execution for conflict guards, overlap grouping, and external-session tracking."""
        name = (session_name or "").strip()
        if not name:
            raise PowerValidationError("session_name cannot be empty")
        acc = (accelerator or "G4").strip().upper()
        ep = endpoint
        cfg_eps: set[str] = set()
        if sessions_config_path and os.path.isfile(sessions_config_path):
            cfg_map = read_session_endpoints_only(sessions_config_path)
            cfg_eps = {str(v) for v in cfg_map.values() if v}
            if not ep:
                ep = cfg_map.get(name)
        if ep:
            cfg_eps.add(str(ep))

        self.observe_live_sessions(exclude_names={name}, exclude_eps=cfg_eps)
        has_ext = self._has_live_external_or_unknown(exclude_names={name}, exclude_eps=cfg_eps)
        other_active = [
            m for m in self.db.active_managed_sessions()
            if m.get("session_name") != name and m.get("status") in ("opening", "running", "stopping")
        ]
        if not has_ext and not other_active and pre_balance_ccu is not None:
            self.settle_pending_zero_lag_with_balance(
                pre_balance_ccu,
                trigger=f"next task pre-boot baseline check [{name}]",
                close_if_still_zero=True,
            )
        elif has_ext or other_active:
            self.close_pending_zero_lag_without_backfill(
                reason=f"other live instances present before task boot [{name}]"
            )
        ts_start = started_at or now_iso()
        deadline_iso = (datetime.now(TZ) + timedelta(minutes=float(max_minutes))).isoformat(timespec="milliseconds")

        self.db.upsert_managed_session(
            session_name=name,
            accelerator=acc,
            endpoint=ep,
            max_minutes=float(max_minutes),
            watchdog=True,
            bootstrap_comfy=False,
            run_approved_tasks=True,
            pre_balance_ccu=pre_balance_ccu,
            started_at=ts_start,
            deadline_at=deadline_iso,
            status="running",
            had_external_overlap=has_ext,
            sessions_config_path=sessions_config_path,
            project_title=project_title,
        )
        self._bind_overlap_group_if_concurrent(name)
        return self.db.get_managed_session(name) or {}

    async def verify_session_absent_dual_configs(
        self,
        session_name: str,
        task_sessions_config_path: str | None = None,
        *,
        endpoint: str | None = None,
        verify_interval_sec: float | None = None,
    ) -> tuple[bool, list[dict]]:
        """Verify target session is absent across both default and task session tables in 2 consecutive polls; return False on any residual."""
        name = (session_name or "").strip()
        if not name and not endpoint:
            return True, []

        ms = self.db.get_managed_session(name) if name else None
        eff_ep = endpoint or (ms.get("endpoint") if ms else None)
        own_eps = read_session_endpoints_only(self.panel.colab_config)
        if not eff_ep and name:
            eff_ep = own_eps.get(name)
        if not eff_ep and name and task_sessions_config_path and os.path.isfile(task_sessions_config_path):
            eff_ep = read_session_endpoints_only(task_sessions_config_path).get(name)

        adapters = [self.panel.adapter]
        task_ad = self._adapter_for_sessions_config(task_sessions_config_path)
        if task_ad is not self.panel.adapter and task_sessions_config_path and os.path.isfile(task_sessions_config_path):
            adapters.append(task_ad)

        eff_interval = self._formal_or_override_verify_sec(verify_interval_sec)
        for check_round in range(2):
            live_matches: list[dict] = []
            for ad in adapters:
                try:
                    infos = await asyncio.to_thread(ad.sessions)
                except ColabError:
                    # On query failure, conservatively treat as unverified so caller triggers fallback stop
                    return False, [{"error": "colab_sessions_query_failed"}]
                for s in infos:
                    s_name = getattr(s, "name", None)
                    s_ep = getattr(s, "endpoint", None)
                    if (name and s_name == name) or (eff_ep and s_ep == eff_ep):
                        live_matches.append(
                            {
                                "name": s_name,
                                "endpoint": s_ep,
                                "accelerator": getattr(s, "accelerator", None),
                            }
                        )
            if live_matches:
                return False, live_matches
            if check_round == 0 and eff_interval > 0:
                await asyncio.sleep(eff_interval)

        return True, []

    def schedule_task_post_stop_ledger(
        self,
        session_name: str,
        pre_balance_ccu: float | None = None,
        project_title: str | None = None,
        accelerator: str = "G4",
        reason: str = "task_finished",
        *,
        endpoint: str | None = None,
        started_at: str | None = None,
        wait_sec: float | None = None,
    ) -> dict:
        """Schedule 180s post-stop balance reconciliation after task exit (supporting overlap merging, external estimates, and recent shutdown display)."""
        name = (session_name or "").strip()
        if not name:
            raise PowerValidationError("session_name cannot be empty")

        self.observe_live_sessions()
        ms = self.db.get_managed_session(name)
        eff_pre_bal = pre_balance_ccu if pre_balance_ccu is not None else (ms.get("pre_balance_ccu") if ms else None)
        eff_project = project_title or (ms.get("project_title") if ms else None) or "Task production"
        eff_acc = (accelerator or (ms.get("accelerator") if ms else None) or "G4").strip().upper()
        eff_ep = endpoint or (ms.get("endpoint") if ms else None)
        if not eff_ep and ms and ms.get("sessions_config_path"):
            cfg_p = ms["sessions_config_path"]
            if os.path.isfile(cfg_p):
                eff_ep = read_session_endpoints_only(cfg_p).get(name)
        eff_started = started_at or (ms.get("started_at") if ms else None) or now_iso()

        now_dt = datetime.now(TZ)
        now_s = now_dt.isoformat(timespec="seconds")
        group_id = self._on_managed_session_zeroed(name, ended_at=now_s)
        ms_after = self.db.get_managed_session(name)
        has_ext = bool((ms_after and ms_after.get("had_external_overlap")) or self._has_live_external_or_unknown())

        for pending in self.db.pending_post_stop_checks():
            if pending.get("session_name") == name:
                self._spawn_post_stop_check_task(pending["id"])
                return {
                    "check_id": pending["id"],
                    "shutdown_job_id": pending.get("shutdown_job_id"),
                    "due_at": pending["due_at"],
                    "wait_sec": pending["wait_sec"],
                    "overlap_group_id": pending.get("overlap_group_id") or group_id,
                    "session_name": name,
                    "reason": reason,
                }

        eff_wait = self._formal_or_override_wait_sec(wait_sec)
        due_iso = (now_dt + timedelta(seconds=eff_wait)).isoformat(timespec="milliseconds")

        # Record a shutdown_jobs entry when standalone tasks self-stop cleanly so overview recent-shutdown reflects it
        sj = self._make_shutdown_job(
            session_name=name,
            endpoint=eff_ep,
            accelerator=eff_acc,
            trigger=reason,
            wait_total_sec=max(0.0, eff_wait),
            before_balance_ccu=eff_pre_bal,
        )
        sj["project_title"] = eff_project
        if ms and ms.get("sessions_config_path"):
            sj["sessions_config_path"] = ms["sessions_config_path"]
        s1 = sj["steps"]["step1_stop"]
        s2 = sj["steps"]["step2_verify_zero"]
        s3 = sj["steps"]["step3_usage_ledger"]
        s1.update(
            status="done",
            started_at=now_s,
            finished_at=now_s,
            detail=f"Task self-stopped cleanly ({reason})",
        )
        s2.update(
            status="done",
            started_at=now_s,
            finished_at=now_s,
            consecutive_absent=2,
            detail="Verified zero across both default and task session tables twice (verified_zero)",
        )

        chk_id = self.db.create_post_stop_check(
            shutdown_job_id=sj["job_id"],
            session_name=name,
            endpoint=eff_ep,
            accelerator=eff_acc,
            started_at=eff_started,
            stopped_at=now_s,
            verified_zero_at=now_s,
            due_at=due_iso,
            wait_sec=eff_wait,
            baseline_balance_ccu=eff_pre_bal,
            project=eff_project,
            overlap_group_id=group_id,
            external_overlap=has_ext,
            force_estimate=bool(has_ext or eff_pre_bal is None),
        )
        s3.update(
            status="waiting",
            started_at=now_s,
            due_at=due_iso,
            check_id=chk_id,
            before_balance_ccu=eff_pre_bal,
            wait_remaining_sec=self._compute_remaining_sec(due_iso),
            detail=f"Runtime verified zero; independent countdown ({self._compute_remaining_sec(due_iso)}s remaining) before balance-delta reconciliation",
        )
        self._save_and_broadcast_shutdown(sj)
        self._spawn_post_stop_check_task(chk_id)
        self.db.add_event(
            "task_post_stop_ledger_scheduled",
            f"Task [{eff_project}] session [{name}] scheduled post-stop reconciliation in {int(round(eff_wait))}s (reason: {reason}, #{chk_id})",
            {
                "check_id": chk_id,
                "shutdown_job_id": sj["job_id"],
                "session_name": name,
                "reason": reason,
                "overlap_group_id": group_id,
            },
            ts=now_s,
        )
        return {
            "check_id": chk_id,
            "shutdown_job_id": sj["job_id"],
            "due_at": due_iso,
            "wait_sec": eff_wait,
            "overlap_group_id": group_id,
            "session_name": name,
            "reason": reason,
        }

    # ------------------------------------------------------------ Crash / Restart Recovery
    def _advance_shutdown_job_to_step3(self, sj: dict, m: dict | None, ts_now: str) -> int:
        """During crash recovery, if the shutdown target is already gone remotely, advance to Step 3 and create post_stop_checks."""
        s1 = sj["steps"]["step1_stop"]
        s2 = sj["steps"]["step2_verify_zero"]
        s3 = sj["steps"]["step3_usage_ledger"]
        if s1.get("status") != "done":
            s1["status"] = "done"
            s1["started_at"] = s1.get("started_at") or ts_now
            s1["finished_at"] = ts_now
            s1["detail"] = "Restart confirmed remote runtime is gone; marked stop complete"
        if s2.get("status") != "done":
            s2["status"] = "done"
            s2["started_at"] = s2.get("started_at") or ts_now
            s2["finished_at"] = ts_now
            s2["consecutive_absent"] = 2
            s2["detail"] = "Restart verified remote session is zero (verified_zero)"

        sname = sj.get("session_name")
        before_bal = s3.get("before_balance_ccu")
        if before_bal is None and m:
            before_bal = m.get("pre_balance_ccu")
        wait_sec = float(s3.get("wait_total_sec") or self._formal_or_override_wait_sec())
        due_iso = (datetime.now(TZ) + timedelta(seconds=wait_sec)).isoformat(timespec="milliseconds")
        group_id = m.get("overlap_group_id") if m else None
        has_ext = bool((m and m.get("had_external_overlap")) or self._has_live_external_or_unknown())
        chk_id = self.db.create_post_stop_check(
            shutdown_job_id=sj["job_id"],
            session_name=sname,
            endpoint=sj.get("endpoint") or (m.get("endpoint") if m else None),
            accelerator=sj.get("accelerator") or (m.get("accelerator") if m else "G4"),
            started_at=(m.get("started_at") if m else None) or sj.get("started_at"),
            stopped_at=s1.get("finished_at") or ts_now,
            verified_zero_at=ts_now,
            due_at=due_iso,
            wait_sec=wait_sec,
            baseline_balance_ccu=before_bal,
            project=m.get("project_title") if m else None,
            overlap_group_id=group_id,
            external_overlap=has_ext,
            force_estimate=bool(has_ext or before_bal is None),
        )
        s3.update(
            status="waiting",
            started_at=ts_now,
            due_at=due_iso,
            check_id=chk_id,
            before_balance_ccu=before_bal,
            wait_remaining_sec=self._compute_remaining_sec(due_iso),
            detail=f"Restart recovery: runtime verified zero; independent countdown ({self._compute_remaining_sec(due_iso)}s remaining) before reconciliation",
        )
        self._save_and_broadcast_shutdown(sj)
        self._spawn_post_stop_check_task(chk_id)
        return chk_id

    async def recover_on_startup(self):
        """On startup, recover running panel machines from SQLite state, data/colab_sessions.json, and live colab sessions."""
        self._capture_loop()
        ts_now = now_iso()

        # 1. Reconcile power-on jobs interrupted by previous restart
        for pj in self.db.running_power_jobs():
            pj["status"] = "failed"
            pj["phase"] = "failed"
            pj["error"] = "Server restarted; previous power-on coroutine was interrupted"
            pj["finished_at"] = ts_now
            pj["message"] = "Power-on interrupted by server restart (any allocated runtime will be auto-recovered)"
            self.db.save_power_job(pj)
        self._active_power_job = self.db.latest_power_job()

        # 2. Run initial live session poll; if any legacy row has missing_streak==1, poll once more to confirm 2 consecutive misses
        await self.panel.poll_once()
        if self.panel.sessions_error is None and any(
            int(s.get("missing_streak") or 0) > 0 for s in self.panel.current
        ):
            await self.panel.poll_once()

        own_eps = read_session_endpoints_only(self.panel.colab_config)
        ext_map = scan_external_sessions(
            self.panel.cfg.get("external_session_configs"),
            own_config_path=self.panel.colab_config,
        )
        managed_map = {m["session_name"]: m for m in self.db.active_managed_sessions()}
        live_by_name = {
            s["name"]: s
            for s in self.panel.current
            if s.get("name") and int(s.get("missing_streak") or 0) == 0
        }
        live_eps = {
            s["endpoint"]
            for s in self.panel.current
            if s.get("endpoint") and int(s.get("missing_streak") or 0) == 0
        }

        # 3. Recover still-running panel sessions, restoring auto-stop timers and watchdog heartbeats
        recovered_names: set[str] = set()
        for name, live in live_by_name.items():
            ep = live.get("endpoint")
            if ep and ep in ext_map:
                continue
            if name not in managed_map and name not in own_eps and self.panel.adapter.kind != "mock":
                continue
            if name not in managed_map and name not in own_eps:
                continue

            recovered_names.add(name)
            m = managed_map.get(name)
            if m:
                max_min = float(m["max_minutes"])
                wd = bool(m["watchdog"])
                boot_comfy = bool(m["bootstrap_comfy"])
                run_tasks = bool(m["run_approved_tasks"])
                pre_bal = m["pre_balance_ccu"]
                started_at = m["started_at"]
                deadline_iso = m["deadline_at"]
            else:
                max_min = float(DEFAULT_POWER_OPTIONS["max_minutes"])
                wd = True
                boot_comfy = False
                run_tasks = False
                latest_u = self.db.latest_usage()
                pre_bal = latest_u["balance_ccu"] if latest_u else None
                started_at = live.get("first_seen") or ts_now
                st_dt = parse_iso(started_at) or datetime.now(TZ)
                deadline_iso = (st_dt + timedelta(minutes=max_min)).isoformat(timespec="milliseconds")

            self.db.upsert_managed_session(
                session_name=name,
                accelerator=live.get("accelerator") or "G4",
                endpoint=ep or own_eps.get(name),
                max_minutes=max_min,
                watchdog=wd,
                bootstrap_comfy=boot_comfy,
                bootstrap_mode=(m.get("bootstrap_mode") if m else None) or ("video" if boot_comfy else "none"),
                run_approved_tasks=run_tasks,
                pre_balance_ccu=pre_bal,
                started_at=started_at,
                deadline_at=deadline_iso,
                status="running",
                recovered=True,
                recovered_at=ts_now,
                power_job_id=m.get("power_job_id") if m else None,
                had_external_overlap=bool(m.get("had_external_overlap")) if m else False,
                overlap_group_id=m.get("overlap_group_id") if m else None,
                sessions_config_path=m.get("sessions_config_path") if m else None,
                project_title=m.get("project_title") if m else None,
            )
            self._bind_overlap_group_if_concurrent(name)
            deadline_dt = parse_iso(deadline_iso) or (datetime.now(TZ) + timedelta(minutes=max_min))
            self._schedule_auto_stop(name, deadline_dt)
            if wd and not (m and m.get("sessions_config_path")):
                self._start_heartbeat_loop(name)

            self.db.add_event(
                "session_recovered",
                f"Recovered running panel session after restart: [{name}] {live.get('accelerator')} (auto-stop at {deadline_iso})",
                {"session_name": name, "endpoint": ep, "deadline_at": deadline_iso},
                ts=ts_now,
            )

        self.observe_live_sessions()

        # 4. Resume pending post_stop_checks and zero-delta lag recheck tasks
        resumed_job_ids: set[str] = set()
        for chk in self.db.pending_post_stop_checks():
            if chk.get("shutdown_job_id"):
                sj = self.db.get_shutdown_job(chk["shutdown_job_id"])
                if sj:
                    self._shutdown_jobs[sj["job_id"]] = sj
                    resumed_job_ids.add(sj["job_id"])
            self._spawn_post_stop_check_task(chk["id"])
        for lag_chk in self.db.pending_zero_lag_checks():
            self._spawn_zero_lag_recheck_task(int(lag_chk["id"]))

        # 5. Mark vanished managed sessions (opening/running/stopping) as stopped and schedule post-stop reconciliation
        if self.panel.sessions_error is None:
            running_sjs = [sj for sj in self.db.running_shutdown_jobs() if sj["job_id"] not in resumed_job_ids]
            sj_by_session = {sj.get("session_name"): sj for sj in running_sjs if sj.get("session_name")}

            for name, m in managed_map.items():
                if name in recovered_names:
                    continue
                if m.get("status") not in ("opening", "running", "stopping"):
                    continue
                scfg = m.get("sessions_config_path")
                if scfg and os.path.isfile(scfg):
                    task_ad = self._adapter_for_sessions_config(scfg)
                    if task_ad is not self.panel.adapter:
                        try:
                            task_live = await asyncio.to_thread(task_ad.sessions)
                            if self._is_target_still_in_listing(task_live, name, m.get("endpoint")):
                                # Standalone task session is still running remotely: keep active for tasks.recover_on_startup to stop and reclaim
                                continue
                        except ColabError:
                            continue
                self.db.update_managed_session_fields(name, status="stopped", ended_at=ts_now)
                self._mark_power_job_session_stopped(name)

                sj = sj_by_session.get(name)
                if sj and not self.db.has_post_stop_check_for_session(name):
                    self._advance_shutdown_job_to_step3(sj, m, ts_now)
                    resumed_job_ids.add(sj["job_id"])
                    continue

                if not self.db.has_post_stop_check_for_session(name) and not self.db.has_ledger_for_session(name):
                    pre_bal = m.get("pre_balance_ccu")
                    wait_sec = self._formal_or_override_wait_sec()
                    due_iso = (datetime.now(TZ) + timedelta(seconds=wait_sec)).isoformat(timespec="milliseconds")
                    has_ext = bool(m.get("had_external_overlap") or self._has_live_external_or_unknown())
                    chk_id = self.db.create_post_stop_check(
                        shutdown_job_id=None,
                        session_name=name,
                        endpoint=m.get("endpoint"),
                        accelerator=m.get("accelerator") or "G4",
                        started_at=m.get("started_at"),
                        stopped_at=ts_now,
                        verified_zero_at=ts_now,
                        due_at=due_iso,
                        wait_sec=wait_sec,
                        baseline_balance_ccu=pre_bal,
                        project=m.get("project_title"),
                        overlap_group_id=m.get("overlap_group_id"),
                        external_overlap=has_ext,
                        force_estimate=bool(has_ext or pre_bal is None),
                    )
                    self._spawn_post_stop_check_task(chk_id)
                    self.db.add_event(
                        "session_vanished_recovered_check",
                        f"Restart found managed session [{name}] vanished; scheduled reconciliation in {int(round(wait_sec))}s (#{chk_id})",
                        {"session_name": name, "check_id": chk_id},
                        ts=ts_now,
                    )

        # 6. Recover shutdown jobs interrupted in Step1/Step2: resume if still live, or advance to Step 3 if vanished
        for sj in self.db.running_shutdown_jobs():
            if sj["job_id"] in resumed_job_ids:
                continue
            sname = sj.get("session_name")
            ep = sj.get("endpoint")
            still_live = bool((sname and sname in live_by_name) or (ep and ep in live_eps))
            if still_live and sname:
                sj["overall_status"] = "failed"
                sj["completed_at"] = ts_now
                self.db.save_shutdown_job(sj)
                self._track_task(asyncio.create_task(self.stop_session(sname, trigger="recovery_resume", wait=False)))
            elif self.panel.sessions_error is None and not still_live:
                m = managed_map.get(sname) if sname else None
                self._advance_shutdown_job_to_step3(sj, m, ts_now)
                resumed_job_ids.add(sj["job_id"])
            else:
                sj["overall_status"] = "failed"
                sj["completed_at"] = ts_now
                self.db.save_shutdown_job(sj)

        if recovered_names:
            self.panel.broadcast()

    async def shutdown_manager(self):
        """Cancel in-memory background tasks on shutdown (SQLite state is preserved for recovery on next start)."""
        tasks = (
            list(self._auto_stop_tasks.values())
            + list(self._heartbeat_tasks.values())
            + list(self._usage_check_tasks.values())
            + list(self._lag_recheck_tasks.values())
            + list(self._shutdown_tasks.values())
            + list(self._bg_tasks)
        )
        if self._active_power_task:
            tasks.append(self._active_power_task)
        for t in tasks:
            if t and not t.done():
                t.cancel()
        for t in tasks:
            if t:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
