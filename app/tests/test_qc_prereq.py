"""Automated tests for QC prerequisites, session takeover, startup crash recovery,
reconciliation backfill, and resource estimation (0 CCU).
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

APP_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = APP_DIR.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from panel.config import (  # noqa: E402
    DEFAULT_VERSION,
    resolve_sample_configs,
    resolve_sample_demo_config,
)
from panel.db import DB  # noqa: E402
from panel.main import create_app  # noqa: E402
from panel.tasks import TaskError, TaskManager, estimate_task_resources, write_dialogue_to_prompt  # noqa: E402
from tests.test_power import BASE_URL, FakeColabHarness, PANEL_HEADERS, _write_cfg  # noqa: E402
from tests.test_tasks import _prepare_valid_cfg  # noqa: E402


def _build_local_app(tmp_path: Path, harness: FakeColabHarness, *, extra_cfg: dict[str, Any] | None = None):
    data_dir = tmp_path / "data"
    static_dir = APP_DIR / "panel" / "static"
    cfg: dict[str, Any] = {
        "colab_exe": str(harness.colab_exe),
        "h3_dir": str(harness.h3_dir),
        "host_alias": "TestHost",
        "dev_overrides": True,
        "post_stop_usage_wait_sec": 0.04,
        "stop_verify_interval_sec": 0.02,
    }
    if extra_cfg:
        cfg.update(extra_cfg)
    _write_cfg(data_dir, cfg)
    adapter = harness.make_adapter(tmp_path)
    app = create_app(
        mode="real",
        adapter=adapter,
        data_dir=str(data_dir),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(static_dir),
        startup_usage=False,
    )
    return app, data_dir, adapter


def _create_ready_task(
    mgr: TaskManager,
    tmp_path: Path,
    *,
    title: str = "Prerequisite Test Task",
    shots_selection: str = "ALL",
    max_minutes: int = 30,
    ccu_cap: float = 5.0,
) -> tuple[dict[str, Any], Path, dict[str, Any]]:
    cfg, asset_dir = _prepare_valid_cfg(tmp_path)
    # Trim to the first two shots (typically S1, S2), pin single seed=1001 with compliant short dialogue,
    # and import once so config SHA-256 and assets directory stay aligned.
    shots = copy.deepcopy((cfg.get("shots") or [])[:2])
    for idx, shot in enumerate(shots):
        shot["frames"] = 124
        shot["seeds"] = [1001]
        shot["prompt"] = write_dialogue_to_prompt(
            shot.get("prompt", ""),
            f"Shot {idx + 1} line.",
            lang_tag="[English]",
        )
    cfg["shots"] = shots
    shot_ids = [str(s["shot_id"]) for s in shots]

    task = mgr.create_task(
        {
            "source_type": "import",
            "config_json": cfg,
            "assets_source_dir": str(asset_dir),
            "title": title,
            "profile": "speed",
            "shots_selection": shots_selection,
            "max_minutes": max_minutes,
        }
    )["task"]
    cfg_path = Path(task["config_path"])

    # Substitute external subprocess calls with a deterministic 0-CCU self-check stub.
    mgr._run_subprocess_text = lambda *_args, **_kwargs: (0, "OK")  # type: ignore[method-assign]
    sc = mgr.run_self_check(task["id"])
    assert sc["self_check"]["passed"] is True
    mgr.approve_task(task["id"], {"ccu_cap": ccu_cap, "confirmed_over_30": False})
    return mgr.get_task_detail(task["id"])["task"], cfg_path, {"shot_ids": shot_ids, "cfg": cfg}


def test_version_and_resolve_sample_demo_config(tmp_path: Path) -> None:
    """Verify default version and three-tier resolution plus sample discovery for resolve_sample_demo_config."""
    assert DEFAULT_VERSION == "0.7.0"

    # 1. Explicit cfg['sample_demo_config'] has highest priority.
    explicit_file = tmp_path / "custom" / "demo_config.json"
    explicit_file.parent.mkdir(parents=True, exist_ok=True)
    explicit_file.write_text("{}", encoding="utf-8")
    assert (
        Path(resolve_sample_demo_config({"sample_demo_config": str(explicit_file)}, project_dir=str(tmp_path)))
        == explicit_file.resolve()
    )

    # 2. Ancestor lookup for <anc>/workflows/sample-demo/demo_config.json.
    anc_root = tmp_path / "ws_anc"
    proj_dir = anc_root / "sub1" / "sub2" / "proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    bundled_demo = anc_root / "workflows" / "sample-demo" / "demo_config.json"
    bundled_demo.parent.mkdir(parents=True, exist_ok=True)
    bundled_demo.write_text("{}", encoding="utf-8")
    resolved_anc = resolve_sample_demo_config({}, project_dir=str(proj_dir))
    assert Path(resolved_anc) == bundled_demo.resolve()

    # 3. Fallback to resolve_h3_dir()/demo_config.json and inclusion via resolve_sample_configs.
    fb_root = tmp_path / "fallback_only"
    fb_h3 = fb_root / "h3"
    fb_h3.mkdir(parents=True, exist_ok=True)
    fb_demo = fb_h3 / "demo_config.json"
    fb_demo.write_text("{}", encoding="utf-8")
    assert Path(resolve_sample_demo_config({"h3_dir": str(fb_h3)}, project_dir=str(fb_root))) == fb_demo.resolve()

    extra_demo = tmp_path / "ext_demo" / "demo_config.json"
    extra_demo.parent.mkdir(parents=True, exist_ok=True)
    extra_demo.write_text("{}", encoding="utf-8")
    collected = resolve_sample_configs(
        {"h3_dir": str(fb_h3), "sample_demo_config": str(extra_demo)},
        project_dir=str(fb_root),
    )
    assert str(extra_demo.resolve()) in [str(Path(p).resolve()) for p in collected]


def test_power_on_requires_watchdog_for_run_approved_and_takeover_queue(tmp_path: Path) -> None:
    """run_approved_tasks without watchdog returns 422; with watchdog boots once and runs queued tasks via takeover."""
    harness = FakeColabHarness(tmp_path, balance=100.0)
    app, _data_dir, _adapter = _build_local_app(tmp_path, harness)

    popen_cmds: list[list[str]] = []

    class _TakeoverQueueProc:
        def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
            self.pid = 70001 + len(popen_cmds)
            popen_cmds.append(list(cmd))
            cfg_idx = cmd.index("--config") + 1
            cfg_obj = json.loads(Path(cmd[cfg_idx]).read_text(encoding="utf-8"))
            batch = cfg_obj.get("project_id", "b")
            shots = cfg_obj.get("shots") or []
            s1_id = str(shots[0]["shot_id"]) if len(shots) > 0 else "S1"
            s2_id = str(shots[1]["shot_id"]) if len(shots) > 1 else "S2"
            sess_idx = cmd.index("--reuse-session") + 1
            sess = cmd[sess_idx]
            harness.balance = round(harness.balance - 0.85, 2)
            usage_line = json.dumps(
                {
                    "pre_balance": round(harness.balance + 0.85, 2),
                    "post_balance": harness.balance,
                    "delta_est": 0.85,
                    "wall_est_ccu": 0.90,
                    "session_name": sess,
                    "batch_name": batch,
                },
                ensure_ascii=False,
            )
            self._lines = [
                f"[ORCH] Reusing session {sess}\n",
                f"[ORCH] QC [{s1_id}_s1001]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n",
                f"[ORCH] QC [{s2_id}_s1001]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n",
                f"TAKEOVER_USAGE {usage_line}\n",
            ]
            self.stdout = iter(self._lines)

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        panel.tasks._popen_factory = _TakeoverQueueProc
        panel.tasks._runner_mode = "real"
        panel.tasks._post_stop_wait_sec = 0.04
        panel.tasks._verify_interval_sec = 0.02

        t1, _, _ = _create_ready_task(panel.tasks, tmp_path / "t1", title="Takeover Task One", max_minutes=20)
        t2, _, _ = _create_ready_task(panel.tasks, tmp_path / "t2", title="Takeover Task Two", max_minutes=20)

        # 1) Requesting run_approved_tasks without watchdog -> 422 rejection and zero colab new calls.
        r_bad = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "takeover-g4",
                "watchdog": False,
                "run_approved_tasks": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_bad.status_code == 422
        assert harness.new_calls == 0

        # 2) Enabling watchdog + run_approved_tasks -> boots 1 session, runs both approved tasks, keeps machine alive.
        r_ok = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "takeover-g4",
                "watchdog": True,
                "max_minutes": 90,
                "run_approved_tasks": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_ok.status_code == 200
        assert harness.new_calls == 1

        # Wait for both queued takeover tasks to finish asynchronously.
        deadline = time.time() + 8.0
        while time.time() < deadline:
            d1 = panel.tasks.get_task_detail(t1["id"])["task"]["status"]
            d2 = panel.tasks.get_task_detail(t2["id"])["task"]["status"]
            if d1 == "completed" and d2 == "completed":
                break
            time.sleep(0.05)

        assert panel.tasks.get_task_detail(t1["id"])["task"]["status"] == "completed"
        assert panel.tasks.get_task_detail(t2["id"])["task"]["status"] == "completed"
        assert len(popen_cmds) == 2
        for cmd in popen_cmds:
            assert "--reuse-session" in cmd
            assert cmd[cmd.index("--reuse-session") + 1] == "takeover-g4"
            assert "--sessions-config" in cmd
            assert "--session-name" not in cmd
            assert "--leave-session-open" not in cmd

        # In takeover mode: single colab new, no extra stop calls, and no per-task ledger entries.
        assert harness.new_calls == 1
        assert harness.stop_calls == []
        assert panel.power.has_active_sessions() is True
        assert len(panel.db.ledger_entries()) == 0
        for tid in (t1["id"], t2["id"]):
            run = panel.db.list_task_runs(tid)[0]
            assert run["is_takeover"] == 1
            assert run["actual_ccu_is_estimate"] == 1
            assert run["actual_ccu"] == pytest.approx(0.85, abs=0.01)


def test_startup_recovery_frees_locks_kills_pid_and_handles_remote(tmp_path: Path) -> None:
    """Startup recovery marks stale running tasks interrupted, kills leftover PIDs, stops/reconciles remotes,
    and unblocks resume, revoke, and delete operations.
    """
    harness = FakeColabHarness(tmp_path, balance=300.0)
    data_dir = tmp_path / "data"
    static_dir = APP_DIR / "panel" / "static"
    _write_cfg(
        data_dir,
        {
            "colab_exe": str(harness.colab_exe),
            "h3_dir": str(harness.h3_dir),
            "host_alias": "TestHost",
            "dev_overrides": True,
            "post_stop_usage_wait_sec": 0.04,
            "stop_verify_interval_sec": 0.02,
        },
    )

    db = DB(str(data_dir / "panel.db"))
    sleep_started_epoch = round(time.time(), 3)
    popen_extra: dict[str, Any] = {"start_new_session": True} if os.name != "nt" else {}
    sleep_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", "orchestrate_g4.py"],
        **popen_extra,
    )
    try:
        mgr1 = TaskManager(
            db,
            None,
            panel_config={"h3_dir": str(harness.h3_dir)},
            data_dir=data_dir,
            repo_root=REPO_ROOT,
            h3_dir=harness.h3_dir,
            runner_mode="mock",
        )
        t_live, cfg_live, info1 = _create_ready_task(mgr1, tmp_path / "live", title="Live Remote Task")
        t_gone, _cfg_gone, _info2 = _create_ready_task(mgr1, tmp_path / "gone", title="Gone Remote Task")
        s1_id, s2_id = info1["shot_ids"][0], info1["shot_ids"][1]

        # Seed a completed local 9x16 clip for shot S1 to simulate a crash after the first shot finished.
        task_dir1 = cfg_live.parent
        out_dir1 = task_dir1 / "outputs"
        out_dir1.mkdir(parents=True, exist_ok=True)
        clip_path = out_dir1 / f"{s1_id}_s1001_9x16.mp4"
        clip_path.write_bytes(b"fake_mp4_s1")

        task_sess_cfg = task_dir1 / "colab_sessions.json"
        harness.add_server_session("sess-crash-live", "ep-crash-live", "G4", str(task_sess_cfg))

        db.update_task(t_live["id"], status="running")
        db.create_task_run(
            {
                "id": "RUN-CRASH-LIVE",
                "task_id": t_live["id"],
                "mode": "real",
                "status": "running",
                "phase": "running",
                "session_name": "sess-crash-live",
                "sessions_config_path": str(task_sess_cfg),
                "is_takeover": 0,
                "data_json": {
                    "pid": sleep_proc.pid,
                    "proc_started_epoch": sleep_started_epoch,
                    "script": "orchestrate_g4.py",
                },
            }
        )
        db.update_task(t_gone["id"], status="running")
        db.create_task_run(
            {
                "id": "RUN-CRASH-GONE",
                "task_id": t_gone["id"],
                "mode": "real",
                "status": "starting",
                "phase": "starting",
                "session_name": "sess-crash-gone",
                "sessions_config_path": str(Path(t_gone["config_path"]).parent / "colab_sessions.json"),
                "is_takeover": 0,
                "data_json": {},
            }
        )
        db.conn.close()

        # Boot a fresh app instance; lifespan automatically runs recover_on_startup().
        app = create_app(
            mode="real",
            adapter=harness.make_adapter(tmp_path),
            data_dir=str(data_dir),
            seed_path=str(tmp_path / "seed.json"),
            static_dir=str(static_dir),
            startup_usage=False,
        )
        with TestClient(app, base_url=BASE_URL) as c:
            panel = app.state.panel
            assert sleep_proc.wait(timeout=5) is not None

            d_live = panel.tasks.get_task_detail(t_live["id"])["task"]
            d_gone = panel.tasks.get_task_detail(t_gone["id"])["task"]
            assert d_live["status"] == "interrupted"
            assert d_gone["status"] == "interrupted"
            assert panel.db.active_task_runs() == []
            assert "sess-crash-live" in harness.stop_calls

            # Wait for asynchronous post-stop reconciliation backfill to register.
            deadline = time.time() + 3.0
            while time.time() < deadline:
                if panel.db.has_ledger_for_session("sess-crash-gone") or panel.db.has_post_stop_check_for_session("sess-crash-gone"):
                    break
                time.sleep(0.05)
            assert panel.db.has_post_stop_check_for_session("sess-crash-gone") or panel.db.has_ledger_for_session("sess-crash-gone")

            # Finished local clip is preserved; resuming remaining shots, revoking, and deleting succeed without 409.
            assert clip_path.is_file()
            r_res = c.post(f"/api/tasks/{t_live['id']}/resume-remaining", headers=PANEL_HEADERS)
            assert r_res.status_code == 200
            assert r_res.json()["completed_shots"] == [s1_id]
            assert r_res.json()["remaining_shots"] == [s2_id]

            r_rev = c.post(f"/api/tasks/{t_gone['id']}/revoke-approval", json={"reason": "test"}, headers=PANEL_HEADERS)
            assert r_rev.status_code == 200
            r_del = c.delete(f"/api/tasks/{t_gone['id']}", headers=PANEL_HEADERS)
            assert r_del.status_code == 200
    finally:
        if sleep_proc.poll() is None:
            sleep_proc.kill()
            sleep_proc.wait(timeout=3)


def test_dual_config_verify_backfill_and_recent_shutdown(tmp_path: Path) -> None:
    """Standalone rc==0 runs verify absence across both session configs twice, auto-stop residual sessions,
    backfill actual_ccu, and expose recent_shutdown state.
    """
    harness = FakeColabHarness(tmp_path, balance=250.0)
    app, _data_dir, _adapter = _build_local_app(tmp_path, harness)

    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        panel.tasks._runner_mode = "real"
        panel.tasks._post_stop_wait_sec = 0.04
        panel.tasks._verify_interval_sec = 0.02

        # Case 1: Normal exit with residual remote session -> dual-config check detects it ->
        # panel 3-step shutdown stops it -> settlement backfills actual_ccu and recent_shutdown.
        t1, _, info1 = _create_ready_task(panel.tasks, tmp_path / "case1", title="Residual Auto-Stop Task")
        s1_id, s2_id = info1["shot_ids"][0], info1["shot_ids"][1]

        class _ResidualProc:
            def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
                self.pid = 71001
                sess = cmd[cmd.index("--session-name") + 1]
                cfg_p = Path(cmd[cmd.index("--config") + 1])
                task_scfg = str(cfg_p.parent / "colab_sessions.json")
                harness.add_server_session(sess, "ep-res-1", "G4", task_scfg)
                harness.balance = 247.20
                self.stdout = iter(
                    [
                        f"Creating G4 Colab session [{sess}] ...\n",
                        "Bootstrap READY\n",
                        f"[ORCH] QC [{s1_id}_s1001]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n",
                        f"[ORCH] QC [{s2_id}_s1001]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n",
                    ]
                )

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            def wait(self, timeout: float | None = None) -> int:
                return 0

        panel.tasks._popen_factory = _ResidualProc
        panel.tasks.start_run(t1["id"], wait=True)

        # Wait for 3-step shutdown and post-stop reconciliation backfill to finish.
        deadline = time.time() + 5.0
        while time.time() < deadline:
            runs = panel.db.list_task_runs(t1["id"])
            st = panel.power.state_payload()
            if runs and runs[0]["actual_ccu"] is not None and st.get("recent_shutdown"):
                break
            time.sleep(0.05)

        runs = panel.db.list_task_runs(t1["id"])
        assert runs[0]["phase"] == "completed"
        assert runs[0]["actual_ccu"] == pytest.approx(2.80, abs=0.05)
        assert runs[0]["actual_ccu_is_estimate"] in (0, 1)
        assert any(s.startswith("h3-") for s in harness.stop_calls)

        state = c.get("/api/power/state").json()
        assert state["recent_shutdown"] is not None
        assert state["recent_shutdown"]["overall_status"] == "completed"
        status_payload = panel.status_payload()
        assert status_payload["power"]["recent_shutdown"]["overall_status"] == "completed"

        # Case 1.5: Standalone rc==0 when remote already shut down -> 2 consecutive empty dual checks ->
        # skips colab session stop and proceeds directly to reconciliation.
        stop_count_before = len(harness.stop_calls)
        t2, _, info2 = _create_ready_task(panel.tasks, tmp_path / "case1_clean", title="Clean Zero-Session Task")
        s1_2, s2_2 = info2["shot_ids"][0], info2["shot_ids"][1]

        class _CleanZeroProc:
            def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
                self.pid = 71002
                sess = cmd[cmd.index("--session-name") + 1]
                harness.balance = 245.50
                self.stdout = iter(
                    [
                        f"Creating G4 Colab session [{sess}] ...\n",
                        "Bootstrap READY\n",
                        f"[ORCH] QC [{s1_2}_s1001]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n",
                        f"[ORCH] QC [{s2_2}_s1001]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n",
                    ]
                )

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            def wait(self, timeout: float | None = None) -> int:
                return 0

        panel.tasks._popen_factory = _CleanZeroProc
        panel.tasks.start_run(t2["id"], wait=True)
        assert len(harness.stop_calls) == stop_count_before
        deadline2 = time.time() + 5.0
        while time.time() < deadline2:
            runs2 = panel.db.list_task_runs(t2["id"])
            if runs2 and runs2[0]["actual_ccu"] is not None:
                break
            time.sleep(0.05)
        runs2 = panel.db.list_task_runs(t2["id"])
        assert runs2[0]["phase"] == "completed"
        assert runs2[0]["actual_ccu"] == pytest.approx(1.70, abs=0.05)

        # Case 2: verify_session_absent_dual_configs requires 2 consecutive empty reads on both default & task configs.
        task_scfg2 = tmp_path / "dual" / "colab_sessions.json"
        task_scfg2.parent.mkdir(parents=True, exist_ok=True)
        task_scfg2.write_text("{}", encoding="utf-8")

        # 2a) Round 1 default config empty, but task config reports a live session -> immediately returns False + matches.
        harness.sessions_Sequence = [
            [],
            [{"name": "sess-ghost", "endpoint": "ep-ghost", "accelerator": "G4"}],
        ]
        ok_live, live_matches = c.portal.call(
            lambda: panel.power.verify_session_absent_dual_configs(
                "sess-ghost",
                str(task_scfg2),
                verify_interval_sec=0.01,
            )
        )
        assert ok_live is False
        assert len(live_matches) == 1
        assert live_matches[0]["name"] == "sess-ghost"

        # 2b) Two consecutive empty rounds across both configs (4 sessions queries total) -> returns (True, []).
        calls_before = len(harness.calls)
        harness.sessions_Sequence = [
            [],  # round 1 default
            [],  # round 1 task
            [],  # round 2 default
            [],  # round 2 task
        ]
        ok_zero, checks_zero = c.portal.call(
            lambda: panel.power.verify_session_absent_dual_configs(
                "sess-ghost",
                str(task_scfg2),
                verify_interval_sec=0.01,
            )
        )
        assert ok_zero is True
        assert checks_zero == []
        new_session_calls = [cl for cl in harness.calls[calls_before:] if "sessions" in cl]
        assert len(new_session_calls) == 4


def test_takeover_guards_keepalive_no_ledger_abort_and_reroll(tmp_path: Path) -> None:
    """Verify takeover remaining-time guard, keepalive notice without ledger writes, immediate stop on abort,
    and single-shot rerun self-check plus >30 CCU confirmation guard.
    """
    harness = FakeColabHarness(tmp_path, balance=400.0)
    app, _data_dir, _adapter = _build_local_app(tmp_path, harness)

    class _ShortG4Proc:
        def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
            self.pid = 72001
            self.terminated = False
            sess = cmd[cmd.index("--reuse-session") + 1]
            cfg_p = Path(cmd[cmd.index("--config") + 1])
            cfg_obj = json.loads(cfg_p.read_text(encoding="utf-8"))
            batch = cfg_obj.get("project_id", "b")
            shots = cfg_obj.get("shots") or []
            s1_id = str(shots[0]["shot_id"]) if shots else "S1"
            harness.balance = round(harness.balance - 0.60, 2)
            self._lines = [
                f"[ORCH] Reusing session {sess}\n",
                f"[ORCH] QC [{s1_id}_s1001]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n",
                f'TAKEOVER_USAGE {{"pre_balance": 400.0, "post_balance": {harness.balance}, "delta_est": 0.60, "session_name": "{sess}", "batch_name": "{batch}"}}\n',
            ]
            self.stdout = self._iter()

        def _iter(self):
            for idx, ln in enumerate(self._lines):
                if idx == 1:
                    time.sleep(0.06)
                yield ln

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            return -15 if self.terminated else 0

    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        panel.tasks._popen_factory = _ShortG4Proc
        panel.tasks._runner_mode = "real"
        panel.tasks._post_stop_wait_sec = 0.04
        panel.tasks._verify_interval_sec = 0.02

        # Boot a watchdog-managed G4 session with ~35 minutes remaining.
        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-keepalive",
                "watchdog": True,
                "max_minutes": 35,
                "run_approved_tasks": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200

        # 1) max_minutes=50 exceeds remaining ~35m -> hard block before start.
        t_too_long, _, _ = _create_ready_task(panel.tasks, tmp_path / "long", title="Overtime Task", max_minutes=50)
        with pytest.raises(TaskError) as exc_info:
            panel.tasks.start_run(t_too_long["id"], wait=True)
        assert exc_info.value.status_code in (409, 422)

        # 2) max_minutes=20 fits within ~35m -> takeover completes, machine stays alive, zero new ledger rows, run marked estimate.
        t_ok, _, info_ok = _create_ready_task(panel.tasks, tmp_path / "ok", title="Normal Takeover Task", max_minutes=20)
        s1_id = info_ok["shot_ids"][0]
        res_ok = panel.tasks.start_run(t_ok["id"], wait=True)
        assert res_ok["task"]["status"] == "completed"
        assert res_ok["machine_keepalive"]["takeover_active"] is True
        assert "Machine is still running" in str(res_ok["machine_keepalive"]["notice"])
        assert len(panel.db.ledger_entries()) == 0
        assert harness.stop_calls == []
        run_ok = panel.db.list_task_runs(t_ok["id"])[0]
        assert run_ok["is_takeover"] == 1
        assert run_ok["actual_ccu_is_estimate"] == 1
        assert run_ok["actual_ccu"] == pytest.approx(0.60, abs=0.01)

        # 3) Single-shot rerun entry: enforces 0-CCU self-check + >30 CCU confirmation and reuses the managed session.
        with pytest.raises(TaskError) as exc_cap:
            panel.tasks.execute_shot_reroll(t_ok["id"], s1_id, 35.0, confirmed_over_30=False, wait=True)
        assert exc_cap.value.status_code == 422

        rr = panel.db.create_shot_reroll(
            {"task_id": t_ok["id"], "shot_id": s1_id, "reason_type": "seed_only", "defect_class": "hard_defect"}
        )
        rr_res = panel.tasks.execute_shot_reroll(
            t_ok["id"],
            s1_id,
            3.0,
            confirmed_over_30=False,
            reroll_id=rr["reroll_id"],
            new_seed=2025,
            wait=True,
        )
        assert rr_res["ok"] is True
        assert rr_res["reroll"]["status"] == "completed"
        assert harness.stop_calls == []

        # 3.5) Non-zero runner exit in takeover mode keeps the machine online without creating a ledger entry.
        t_err, _, _ = _create_ready_task(panel.tasks, tmp_path / "err", title="Takeover Error Keepalive Task", max_minutes=20)

        class _ErrTakeoverProc(_ShortG4Proc):
            def wait(self, timeout: float | None = None) -> int:
                return 1

        panel.tasks._popen_factory = _ErrTakeoverProc
        res_err = panel.tasks.start_run(t_err["id"], wait=True)
        assert res_err["task"]["status"] == "failed"
        assert res_err["machine_keepalive"]["takeover_active"] is True
        assert harness.stop_calls == []
        assert panel.power.has_active_sessions() is True
        assert len(panel.db.ledger_entries()) == 0

        # 4) Explicit user abort-and-stop on a takeover task -> immediately runs 3-step shutdown on that managed session.
        t_ab, _, info_ab = _create_ready_task(panel.tasks, tmp_path / "ab", title="Abort Stop Task", max_minutes=20)
        ab_s1 = info_ab["shot_ids"][0]

        class _SlowTakeoverProc(_ShortG4Proc):
            def _iter(self):
                yield "[ORCH] Reusing session g4-keepalive\n"
                time.sleep(0.25)
                yield f"[ORCH] QC [{ab_s1}_s1001]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n"

        panel.tasks._popen_factory = _SlowTakeoverProc
        panel.tasks.start_run(t_ab["id"], wait=False)
        time.sleep(0.05)
        r_abort = c.post(f"/api/tasks/{t_ab['id']}/abort", headers=PANEL_HEADERS)
        assert r_abort.status_code == 200

        deadline = time.time() + 5.0
        while time.time() < deadline:
            if "g4-keepalive" in harness.stop_calls and not panel.power.has_active_sessions():
                break
            time.sleep(0.05)
        assert "g4-keepalive" in harness.stop_calls
        assert panel.power.has_active_sessions() is False


def test_resume_remaining_estimate_preview_and_review_route(tmp_path: Path) -> None:
    """Verify resume-remaining selects only unfinished shots and clears approval, unified estimation matches
    calibrated 316-frame speed benchmarks, and /review HTML route responds cleanly.
    """
    harness = FakeColabHarness(tmp_path, balance=200.0)
    app, _data_dir, _adapter = _build_local_app(tmp_path, harness)

    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        t, cfg_p, info = _create_ready_task(panel.tasks, tmp_path / "resume", title="Resume And Estimate Task")
        s1_id, s2_id = info["shot_ids"][0], info["shot_ids"][1]

        # 1) Calibrated 316-frame speed benchmark (cold boot ~18.3m / ~3.07 CCU; takeover saves 5.3m -> ~13.0m / ~2.18 CCU).
        bench_cfg = {
            "shots": [
                {"shot_id": "S06", "frames": 158, "seeds": [1]},
                {"shot_id": "S07", "frames": 158, "seeds": [1]},
            ]
        }
        est_boot = estimate_task_resources(bench_cfg, "speed", "ALL", takeover=False)
        est_take = estimate_task_resources(bench_cfg, "speed", "ALL", takeover=True)
        assert est_boot["bootstrap_minutes"] == pytest.approx(5.3, abs=0.05)
        assert est_boot["est_minutes"] == pytest.approx(18.3, abs=0.1)
        assert est_boot["est_ccu"] == pytest.approx(3.07, abs=0.05)
        assert est_take["bootstrap_minutes"] == 0.0
        assert est_take["est_minutes"] == pytest.approx(13.0, abs=0.1)
        assert est_take["est_ccu"] == pytest.approx(2.18, abs=0.05)

        r_est = c.post(
            "/api/tasks/estimate-preview",
            json={"profile": "speed", "shots": bench_cfg["shots"], "takeover": False},
            headers=PANEL_HEADERS,
        )
        assert r_est.status_code == 200
        assert r_est.json()["estimate"]["est_minutes"] == pytest.approx(est_boot["est_minutes"])

        est_single = panel.tasks.estimate_single_shot(t["id"], s1_id, takeover=True)
        assert est_single["takeover"] is True
        assert est_single["bootstrap_minutes"] == 0.0
        assert est_single["shot_id"] == s1_id

        # 2) Paused task with valid S1 output -> resume-remaining keeps only S2 and resets self-check & approval.
        out_dir = cfg_p.parent / "outputs"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{s1_id}_s1001_9x16.mp4").write_bytes(b"mp4_s1_valid")
        panel.db.update_task(t["id"], status="paused")

        r_res = c.post(f"/api/tasks/{t['id']}/resume-remaining", headers=PANEL_HEADERS)
        assert r_res.status_code == 200
        body = r_res.json()
        assert body["completed_shots"] == [s1_id]
        assert body["remaining_shots"] == [s2_id]
        assert body["shots_selection"] == s2_id
        assert body["task"]["status"] == "draft"
        assert body["task"]["self_check_passed"] is False
        assert body["task"]["approval"] is None or body["task"]["approval"].get("valid") is False

        # 3) Review page route /review is reachable.
        r_page = c.get("/review")
        assert r_page.status_code == 200


def test_historical_post_stop_backfill_on_db_migration_and_startup_recovery(tmp_path: Path) -> None:
    """Completed post_stop_checks and ledger rows automatically backfill actual_ccu and phase='completed'
    during DB initialization and recover_on_startup().
    """
    harness = FakeColabHarness(tmp_path)
    db_path = tmp_path / "data" / "panel.db"
    db = DB(str(db_path))
    mgr = TaskManager(
        db,
        None,
        panel_config={"h3_dir": str(harness.h3_dir)},
        data_dir=tmp_path / "data",
        repo_root=REPO_ROOT,
        h3_dir=harness.h3_dir,
        runner_mode="mock",
    )
    t_hist, _, _ = _create_ready_task(mgr, tmp_path / "hist", title="Historical Real Run Backfill")
    t_led, _, _ = _create_ready_task(mgr, tmp_path / "led", title="Historical Ledger Fallback Backfill")
    t_take, _, _ = _create_ready_task(mgr, tmp_path / "take", title="Historical Takeover Preserved")

    # 1) Simulate legacy DB state: post_stop_checks is completed (delta_ccu=2.68), while the non-takeover run
    # still has actual_ccu=None and phase='stopping'.
    db.create_task_run(
        {
            "id": "run_hist_old",
            "task_id": t_hist["id"],
            "mode": "real",
            "status": "completed",
            "phase": "stopping",
            "session_name": "h3-hist-001",
            "is_takeover": 0,
            "actual_ccu": None,
            "actual_ccu_is_estimate": 0,
        }
    )
    chk_id = db.create_post_stop_check(
        shutdown_job_id="sd-hist-1",
        session_name="h3-hist-001",
        endpoint="ep-hist-1",
        accelerator="G4",
        started_at="2026-11-15T09:00:00+08:00",
        stopped_at="2026-11-15T09:18:00+08:00",
        verified_zero_at="2026-11-15T09:18:30+08:00",
        due_at="2026-11-15T09:21:30+08:00",
        wait_sec=180.0,
        baseline_balance_ccu=250.0,
        project="Historical Reel",
    )
    db.update_post_stop_check(
        chk_id,
        status="completed",
        settled_balance_ccu=247.32,
        delta_ccu=2.68,
        ccu_is_estimate=False,
        ledger_id="L-panel-hist-1",
        completed_at="2026-11-15T09:21:35+08:00",
    )

    # A takeover run sharing the same session name (is_takeover=1) must not be overwritten by standalone backfill.
    db.create_task_run(
        {
            "id": "run_takeover_preserve",
            "task_id": t_take["id"],
            "mode": "real",
            "status": "completed",
            "phase": "completed",
            "session_name": "h3-hist-001",
            "is_takeover": 1,
            "actual_ccu": 0.77,
            "actual_ccu_is_estimate": 1,
        }
    )
    db.close()

    # Reopening DB runs _init_schema(), which backfills run_hist_old without touching run_takeover_preserve.
    db2 = DB(str(db_path))
    fixed_run = db2.get_task_run("run_hist_old")
    assert fixed_run is not None
    assert fixed_run["actual_ccu"] == pytest.approx(2.68)
    assert fixed_run["actual_ccu_is_estimate"] == 0
    assert fixed_run["phase"] == "completed"
    assert db2.get_task_run("run_takeover_preserve")["actual_ccu"] == pytest.approx(0.77)
    assert db2.get_task_run("run_takeover_preserve")["actual_ccu_is_estimate"] == 1

    # 2) Seed a legacy row with only a ledger entry (no post_stop_checks) and verify recover_on_startup() backfills it.
    db2.create_task_run(
        {
            "id": "run_led_old",
            "task_id": t_led["id"],
            "mode": "real",
            "status": "completed",
            "phase": "stopping",
            "session_name": "h3-led-002",
            "is_takeover": 0,
            "actual_ccu": None,
        }
    )
    db2.insert_ledger_entry(
        entry_id="L-panel-hist-2",
        date="2026-11-15",
        project="Ledger Fallback Test",
        machine="G4",
        session="h3-led-002",
        ccu=1.95,
        ccu_is_estimate=True,
    )
    mgr2 = TaskManager(
        db2,
        None,
        panel_config={"h3_dir": str(harness.h3_dir)},
        data_dir=tmp_path / "data",
        repo_root=REPO_ROOT,
        h3_dir=harness.h3_dir,
        runner_mode="mock",
    )
    rec = mgr2.recover_on_startup()
    assert rec["backfilled_runs"] >= 1
    fixed_led = db2.get_task_run("run_led_old")
    assert fixed_led is not None
    assert fixed_led["actual_ccu"] == pytest.approx(1.95)
    assert fixed_led["actual_ccu_is_estimate"] == 1
    assert fixed_led["phase"] == "completed"
    db2.close()


def test_bootstrap_comfy_poll_retries_transient_timeouts_and_closes_fds(tmp_path: Path) -> None:
    """Recovering after 2 transient poll_boot timeouts does not trigger reclaim; start_wd/start_boot close
    inherited file descriptors and use relaxed 120s/150s poll timeouts.
    """
    harness = FakeColabHarness(tmp_path, balance=500.0)
    app, _data_dir, _adapter = _build_local_app(
        tmp_path,
        harness,
        extra_cfg={
            "bootstrap_poll_interval_sec": 0.01,
            "bootstrap_retry_backoff_sec": 0.01,
            "bootstrap_max_poll_failures": 5,
        },
    )

    poll_attempts = 0
    poll_cmd_timeouts: list[tuple[str | None, float | None]] = []

    def _flaky_runner(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess:
        nonlocal poll_attempts
        cmd_list = [str(x) for x in cmd]
        if "exec" in cmd_list and "-f" in cmd_list:
            f_path = cmd_list[cmd_list.index("-f") + 1]
            if "poll_boot_" in f_path:
                poll_attempts += 1
                cli_to = cmd_list[cmd_list.index("--timeout") + 1] if "--timeout" in cmd_list else None
                poll_cmd_timeouts.append((cli_to, kw.get("timeout")))
                if poll_attempts <= 2:
                    raise subprocess.TimeoutExpired(cmd_list, 150)
        return harness.runner(cmd, **kw)

    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        panel.adapter._runner = _flaky_runner  # type: ignore[attr-defined]

        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-boot-retry",
                "watchdog": True,
                "bootstrap_comfy": True,
                "run_approved_tasks": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200
        job = r_on.json()["power_on"]
        assert job["status"] == "ready"
        assert job["phase"] == "ready"
        assert poll_attempts == 3
        assert poll_cmd_timeouts == [("120", 150), ("120", 150), ("120", 150)]
        assert harness.new_calls == 1
        assert harness.stop_calls == []
        assert panel.power.has_active_sessions() is True

        events = panel.db.events(100)
        retry_events = [ev for ev in events if ev["kind"] == "comfy_poll_retry"]
        assert len(retry_events) == 2
        assert any(ev["kind"] == "comfy_ready" for ev in events)

        # Verify both start_wd and start_boot close stdin/fds and parent log_fp so colab exec never hangs.
        wd_scripts = [txt for _s, txt in harness.exec_scripts if "--mode', 'watchdog'" in txt]
        boot_scripts = [txt for _s, txt in harness.exec_scripts if "--mode', 'g4-launch'" in txt]
        assert wd_scripts and boot_scripts
        for txt in wd_scripts + boot_scripts:
            assert "stdin=subprocess.DEVNULL" in txt
            assert "close_fds=True" in txt
            assert "log_fp.close()" in txt


def test_bootstrap_comfy_poll_stops_session_when_consecutive_failures_hit_limit(tmp_path: Path) -> None:
    """Hitting the consecutive poll_boot timeout limit (5) triggers automatic 3-step reclaim to avoid idle CCU burn."""
    harness = FakeColabHarness(tmp_path, balance=500.0)
    app, _data_dir, _adapter = _build_local_app(
        tmp_path,
        harness,
        extra_cfg={
            "bootstrap_poll_interval_sec": 0.01,
            "bootstrap_retry_backoff_sec": 0.01,
            "bootstrap_max_poll_failures": 5,
        },
    )

    poll_attempts = 0

    def _always_timeout_runner(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess:
        nonlocal poll_attempts
        cmd_list = [str(x) for x in cmd]
        if "exec" in cmd_list and "-f" in cmd_list:
            f_path = cmd_list[cmd_list.index("-f") + 1]
            if "poll_boot_" in f_path:
                poll_attempts += 1
                raise subprocess.TimeoutExpired(cmd_list, 150)
        return harness.runner(cmd, **kw)

    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        panel.adapter._runner = _always_timeout_runner  # type: ignore[attr-defined]

        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-boot-fail",
                "watchdog": True,
                "bootstrap_comfy": True,
                "run_approved_tasks": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200
        job = r_on.json()["power_on"]
        assert job["status"] == "failed"
        assert poll_attempts == 5

        deadline = time.time() + 5.0
        while time.time() < deadline:
            if "g4-boot-fail" in harness.stop_calls and not panel.power.has_active_sessions():
                break
            time.sleep(0.05)

        assert "g4-boot-fail" in harness.stop_calls
        assert panel.power.has_active_sessions() is False
        events = panel.db.events(100)
        assert len([ev for ev in events if ev["kind"] == "comfy_poll_retry"]) == 5
        assert any(ev["kind"] == "power_auto_reclaim" for ev in events)
