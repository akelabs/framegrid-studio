"""Task prerequisite tests: portable config discovery, preflight validation, overlap merging,
crash recovery, seed ledger deduplication, and task/power coordination hooks.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from panel.config import (  # noqa: E402
    DEFAULT_VERSION,
    resolve_h3_dir,
    resolve_media_bin,
    resolve_sample_configs,
)
from panel.db import DB, TZ, import_seed_ledger, now_iso  # noqa: E402
from panel.main import create_app  # noqa: E402
from panel.power import FORMAL_POST_STOP_WAIT_SEC, PowerValidationError  # noqa: E402
from tests.test_power import BASE_URL, PANEL_HEADERS, FakeColabHarness, _write_cfg  # noqa: E402


# ==============================================================================
# 1. Portable workflow dir discovery / sample configs / media binaries / preflight 422
# ==============================================================================


def test_config_h3_resolution_sample_configs_and_media_bin(tmp_path, monkeypatch):
    assert DEFAULT_VERSION == "0.7.0"

    # Build a workspace tree containing <root>/workflows/video-pipeline
    ws_root = tmp_path / "workspace_root"
    wf_dir = ws_root / "workflows" / "video-pipeline"
    wf_dir.mkdir(parents=True)
    other_video_dir = ws_root / "workflows" / "other-project"
    other_video_dir.mkdir(parents=True)

    (wf_dir / "template_project_config.json").write_text("{}", encoding="utf-8")
    (other_video_dir / "extra_scene_config.json").write_text("{}", encoding="utf-8")

    # Nested subdirectory: walking <= 4 ancestors resolves ws_root/workflows/video-pipeline
    proj_nested = ws_root / "workspace" / "panel_proj"
    proj_nested.mkdir(parents=True)
    assert os.path.abspath(resolve_h3_dir({}, project_dir=str(proj_nested))) == os.path.abspath(wf_dir)

    # Explicit cfg["h3_dir"] stays strictly isolated (no ancestor fallback)
    empty_isolated = tmp_path / "isolated_empty_h3"
    empty_isolated.mkdir()
    resolved_isolated = resolve_h3_dir({"h3_dir": str(empty_isolated)}, project_dir=str(proj_nested))
    assert os.path.abspath(resolved_isolated) == os.path.abspath(empty_isolated)

    # Fallback to <project_dir>/h3 when neither cfg['h3_dir'] nor ancestor workflows/ exists
    standalone_proj = tmp_path / "standalone"
    standalone_proj.mkdir()
    assert os.path.abspath(resolve_h3_dir({}, project_dir=str(standalone_proj))) == os.path.abspath(
        standalone_proj / "h3"
    )

    # resolve_sample_configs scans h3_dir + workflows/** + extra_config_dirs
    extra_dir = tmp_path / "my_extra_cfgs"
    extra_dir.mkdir()
    extra_cfg = extra_dir / "custom_task_config.json"
    extra_cfg.write_text("{}", encoding="utf-8")
    (extra_dir / "other_notes.json").write_text("{}", encoding="utf-8")

    samples = resolve_sample_configs(
        {"h3_dir": str(empty_isolated), "extra_config_dirs": [str(extra_dir)]},
        project_dir=str(proj_nested),
    )
    sample_names = {os.path.basename(p) for p in samples}
    assert {"template_project_config.json", "extra_scene_config.json", "custom_task_config.json"} <= sample_names
    assert "other_notes.json" not in sample_names

    # resolve_media_bin: cfg["ffmpeg_exe"] takes priority and infers sibling ffprobe(.exe)
    bin_dir = tmp_path / "media_bin"
    bin_dir.mkdir()
    ff_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    fp_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    ff_path = bin_dir / ff_name
    fp_path = bin_dir / fp_name
    ff_path.write_bytes(b"")
    fp_path.write_bytes(b"")

    assert os.path.abspath(resolve_media_bin("ffmpeg", {"ffmpeg_exe": str(ff_path)}) or "") == os.path.abspath(
        ff_path
    )
    assert os.path.abspath(resolve_media_bin("ffprobe", {"ffmpeg_exe": str(ff_path)}) or "") == os.path.abspath(
        fp_path
    )

    # Environment variable {TOOL}_EXE falls back when cfg is empty
    monkeypatch.setenv("FFMPEG_EXE", str(ff_path))
    assert os.path.abspath(resolve_media_bin("ffmpeg", {}) or "") == os.path.abspath(ff_path)
    assert os.path.abspath(resolve_media_bin("ffprobe", {}) or "") == os.path.abspath(fp_path)


def test_fix_a_real_power_on_preflight_422_before_colab_new(tmp_path):
    harness = FakeColabHarness(tmp_path, balance=1000.0)
    empty_h3 = tmp_path / "empty_h3"
    empty_h3.mkdir()
    _write_cfg(tmp_path, {"h3_dir": str(empty_h3), "dev_overrides": True})

    app = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app, base_url=BASE_URL) as c:
        # 1) watchdog=True with missing g4_bootstrap_and_comfy.py -> 422, never invokes colab new
        r_wd = c.post(
            "/api/power/on",
            json={"accelerator": "G4", "session_name": "g4-no-script", "watchdog": True, "wait": True},
            headers=PANEL_HEADERS,
        )
        assert r_wd.status_code == 422
        assert "g4_bootstrap_and_comfy.py" in r_wd.json()["error"]
        assert harness.new_calls == 0

        # 2) Script present but missing bootstrap_config with bootstrap_comfy=True -> 422, never invokes colab new
        (empty_h3 / "g4_bootstrap_and_comfy.py").write_text("# stub\n", encoding="utf-8")
        r_boot = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-no-cfg",
                "watchdog": True,
                "bootstrap_comfy": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_boot.status_code == 422
        assert harness.new_calls == 0

        # 3) Bare boot with watchdog=False and bootstrap_comfy=False succeeds without scripts
        r_bare = c.post(
            "/api/power/on",
            json={
                "accelerator": "CPU",
                "session_name": "cpu-bare-ok",
                "watchdog": False,
                "bootstrap_comfy": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_bare.status_code == 200 and r_bare.json()["power_on"]["status"] == "ready"
        assert harness.new_calls == 1


# ==============================================================================
# 2. Failed boot after reaping residual instances still schedules post-stop ledger
# ==============================================================================


def test_fix_b_power_on_failure_after_reap_schedules_post_stop_ledger(tmp_path):
    harness = FakeColabHarness(tmp_path, balance=300.00)
    _write_cfg(
        tmp_path,
        {
            "h3_dir": str(harness.h3_dir),
            "dev_overrides": True,
            "post_stop_usage_wait_sec": 0.05,
        },
    )

    def leak_then_fail(cmd_list, sname, gpu, cfg_path, attempt_idx):
        harness.add_server_session(None, f"ep-leak-{attempt_idx}", gpu, config_path=None)
        return subprocess.CompletedProcess(cmd_list, 1, "", "503 transient leak")

    harness.new_handler = leak_then_fail
    app = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app, base_url=BASE_URL) as c:
        harness.balance = 300.00  # Baseline before failed boot deducts 0.80 CCU

        def wrapped_leak(cmd_list, sname, gpu, cfg_path, attempt_idx):
            res = leak_then_fail(cmd_list, sname, gpu, cfg_path, attempt_idx)
            harness.balance = 299.20
            return res

        harness.new_handler = wrapped_leak
        r_fail = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-fail-reap",
                "watchdog": False,
                "max_retries": 2,
                "retry_wait_sec": 0.02,
                "orphan_recheck_count": 1,
                "orphan_recheck_wait_sec": 0.02,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        po = r_fail.json()["power_on"]
        assert po["status"] == "failed"
        assert po["reaped_endpoints"], "Should reap residual orphans during failed boot"
        assert po.get("post_stop_check_id") is not None

        # Wait for background post_stop_checks to record ledger entry
        hit = None
        for _ in range(50):
            entries = c.get("/api/ledger").json()["entries"]
            matches = [e for e in entries if e.get("session") == "g4-fail-reap"]
            if matches:
                hit = matches[0]
                break
            time.sleep(0.05)
        assert hit is not None
        assert hit["project"] == "Panel power-on failure reclaim"
        assert round(hit["ccu"], 2) == 0.80


# ==============================================================================
# 3. Late orphan unassign reuses pre_balance_ccu (marks estimate only if missing)
# ==============================================================================


def test_fix_c_orphan_unassign_reuses_pre_balance_or_marks_estimate(tmp_path):
    harness = FakeColabHarness(tmp_path, balance=800.00)
    _write_cfg(
        tmp_path,
        {
            "h3_dir": str(harness.h3_dir),
            "dev_overrides": True,
            "post_stop_usage_wait_sec": 0.04,
            "stop_verify_interval_sec": 0.02,
        },
    )

    def timeout_with_orphan(cmd_list, sname, gpu, cfg_path, attempt_idx):
        harness.add_server_session(None, "ep-late-orphan-c", gpu, config_path=None)
        raise subprocess.TimeoutExpired(cmd_list, timeout=1)

    harness.new_handler = timeout_with_orphan
    app = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app, base_url=BASE_URL) as c:
        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-orphan-c",
                "watchdog": False,
                "max_retries": 1,
                "retry_wait_sec": 0.01,
                "orphan_recheck_count": 0,
                "orphan_recheck_wait_sec": 0.01,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.json()["power_on"]["status"] == "failed"

        db: DB = app.state.panel.db
        orphan_row = db.get_known_orphan("ep-late-orphan-c")
        assert orphan_row is not None
        assert orphan_row["pre_balance_ccu"] == 800.00

        # Mid-run refresh to 799.00 must NOT overwrite pre-boot baseline 800.00 on unassign
        harness.balance = 799.00
        c.post("/api/usage/refresh", headers=PANEL_HEADERS)
        harness.balance = 798.20

        r_un = c.post(
            "/api/sessions/orphan/unassign",
            json={"endpoint": "ep-late-orphan-c", "wait": True, "usage_wait_sec": 0.04, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        assert r_un.status_code == 200
        s3 = r_un.json()["shutdown"]["steps"]["step3_usage_ledger"]
        assert s3["before_balance_ccu"] == 800.00
        assert s3["after_balance_ccu"] == 798.20
        assert round(s3["delta_ccu"], 2) == 1.80

        # Case 2: missing pre_balance_ccu and power_job -> mark as estimate, never grab latest_usage
        db.register_known_orphan("ep-no-base-orphan", power_job_id=None, accelerator="G4", pre_balance_ccu=None)
        harness.add_server_session(None, "ep-no-base-orphan", "G4", config_path=None)
        c.portal.call(app.state.panel.poll_once)
        r_un2 = c.post(
            "/api/sessions/orphan/unassign",
            json={"endpoint": "ep-no-base-orphan", "wait": True, "usage_wait_sec": 0.04, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        assert r_un2.status_code == 200
        s3_2 = r_un2.json()["shutdown"]["steps"]["step3_usage_ledger"]
        assert s3_2["before_balance_ccu"] is None
        assert s3_2["ccu_is_estimate"] is True


# ==============================================================================
# 4. External concurrency overlap marks estimate + managed overlap merges ledger
# ==============================================================================


def test_fix_d_external_overlap_and_concurrent_managed_merge(tmp_path):
    # --- Case 1: External session coexists -> force estimate & count_in_total=False ---
    d1 = tmp_path / "ext_case"
    ext_dir = d1 / "ext_proj"
    ext_dir.mkdir(parents=True)
    (ext_dir / "colab_sessions.json").write_text(
        json.dumps({"sessions": {"ext-other": {"endpoint": "ep-ext-1", "accelerator": "CPU"}}}),
        encoding="utf-8",
    )
    h1 = FakeColabHarness(d1, balance=500.00)
    h1.add_server_session(None, "ep-ext-1", "CPU", config_path=None)
    _write_cfg(
        d1,
        {
            "h3_dir": str(h1.h3_dir),
            "dev_overrides": True,
            "external_session_configs": [str(ext_dir)],
            "post_stop_usage_wait_sec": 0.04,
            "stop_verify_interval_sec": 0.02,
        },
    )
    app1 = create_app(
        mode="real",
        adapter=h1.make_adapter(d1),
        data_dir=str(d1),
        seed_path=str(d1 / "seed.json"),
        static_dir=str(d1 / "static"),
        startup_usage=False,
    )
    with TestClient(app1, base_url=BASE_URL) as c1:
        r_on = c1.post(
            "/api/power/on",
            json={"accelerator": "G4", "session_name": "g4-with-ext", "watchdog": False, "wait": True},
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200
        h1.balance = 497.00
        r_stop = c1.post(
            "/api/sessions/g4-with-ext/stop",
            json={"wait": True, "usage_wait_sec": 0.04, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        assert r_stop.status_code == 200
        led1 = [e for e in c1.get("/api/ledger").json()["entries"] if e.get("session") == "g4-with-ext"]
        assert len(led1) == 1
        assert led1[0]["ccu_is_estimate"] is True
        assert led1[0]["count_in_total"] is False
        assert "Estimated with external concurrent session" in (led1[0]["note"] or "")

    # --- Case 2: Two panel-managed sessions overlap -> defer & merge into "sess-a + sess-b" ---
    d2 = tmp_path / "merge_case"
    h2 = FakeColabHarness(d2, balance=400.00)
    _write_cfg(
        d2,
        {
            "h3_dir": str(h2.h3_dir),
            "dev_overrides": True,
            "post_stop_usage_wait_sec": 0.05,
            "stop_verify_interval_sec": 0.02,
        },
    )
    app2 = create_app(
        mode="real",
        adapter=h2.make_adapter(d2),
        data_dir=str(d2),
        seed_path=str(d2 / "seed.json"),
        static_dir=str(d2 / "static"),
        startup_usage=False,
    )
    with TestClient(app2, base_url=BASE_URL) as c2:
        # Session A starts at balance 400.00
        assert (
            c2.post(
                "/api/power/on",
                json={"accelerator": "G4", "session_name": "sess-a", "watchdog": False, "wait": True},
                headers=PANEL_HEADERS,
            ).status_code
            == 200
        )
        # While A is active, balance drops to 399.50 and session B boots
        h2.balance = 399.50
        assert (
            c2.post(
                "/api/power/on",
                json={"accelerator": "CPU", "session_name": "sess-b", "watchdog": False, "wait": True},
                headers=PANEL_HEADERS,
            ).status_code
            == 200
        )

        # Stopping A while B is active must not write an isolated ledger entry
        h2.balance = 398.00
        r_sa = c2.post(
            "/api/sessions/sess-a/stop",
            json={"wait": True, "usage_wait_sec": 0.05, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        assert r_sa.status_code == 200
        assert len(c2.get("/api/ledger").json()["entries"]) == 0

        # Stopping B settles merged delta from earliest baseline 400.00 -> 396.25 = 3.75 CCU
        h2.balance = 396.25
        r_sb = c2.post(
            "/api/sessions/sess-b/stop",
            json={"wait": True, "usage_wait_sec": 0.05, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        assert r_sb.status_code == 200

        entries2 = c2.get("/api/ledger").json()["entries"]
        assert len(entries2) == 1
        assert entries2[0]["session"] == "sess-a + sess-b"
        assert round(entries2[0]["ccu"], 2) == 3.75
        assert "sess-a + sess-b" in (entries2[0]["note"] or "")


# ==============================================================================
# 5. Crash restart recovers vanished managed sessions & stuck running shutdown jobs
# ==============================================================================


def test_fix_e_crash_restart_vanished_session_and_running_shutdown(tmp_path):
    harness = FakeColabHarness(tmp_path, balance=250.00)
    _write_cfg(
        tmp_path,
        {
            "h3_dir": str(harness.h3_dir),
            "dev_overrides": True,
            "post_stop_usage_wait_sec": 0.05,
        },
    )
    db_path = tmp_path / "panel.db"
    seed_db = DB(str(db_path))
    ts0 = now_iso()
    dl = (datetime.now(TZ) + timedelta(minutes=60)).isoformat(timespec="milliseconds")
    # Simulate a pre-crash vanished running session and a shutdown job stuck in step1
    seed_db.upsert_managed_session(
        session_name="g4-vanished-plain",
        accelerator="G4",
        endpoint="ep-van-1",
        max_minutes=60,
        watchdog=False,
        bootstrap_comfy=False,
        run_approved_tasks=False,
        pre_balance_ccu=250.00,
        started_at=ts0,
        deadline_at=dl,
        status="running",
    )
    seed_db.upsert_managed_session(
        session_name="cpu-vanished-sh",
        accelerator="CPU",
        endpoint="ep-van-2",
        max_minutes=60,
        watchdog=False,
        bootstrap_comfy=False,
        run_approved_tasks=False,
        pre_balance_ccu=250.00,
        started_at=ts0,
        deadline_at=dl,
        status="stopping",
    )
    seed_db.save_shutdown_job(
        {
            "job_id": "stop-stuck-1",
            "session_name": "cpu-vanished-sh",
            "endpoint": "ep-van-2",
            "accelerator": "CPU",
            "trigger": "manual",
            "overall_status": "running",
            "started_at": ts0,
            "completed_at": None,
            "steps": {
                "step1_stop": {"status": "running", "started_at": ts0, "finished_at": None, "detail": "stuck"},
                "step2_verify_zero": {"status": "pending", "consecutive_absent": 0},
                "step3_usage_ledger": {
                    "status": "pending",
                    "wait_total_sec": 0.05,
                    "before_balance_ccu": 250.00,
                },
            },
        }
    )
    seed_db.close()

    # Remote server is already zeroed on restart with balance 249.10
    harness.balance = 249.10
    app = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app, base_url=BASE_URL) as c:
        for _ in range(60):
            entries = c.get("/api/ledger").json()["entries"]
            sessions_logged = {e.get("session") for e in entries}
            if {"g4-vanished-plain", "cpu-vanished-sh"} <= sessions_logged:
                break
            time.sleep(0.05)

        entries = c.get("/api/ledger").json()["entries"]
        by_sess = {e.get("session"): e for e in entries}
        assert "g4-vanished-plain" in by_sess and round(by_sess["g4-vanished-plain"]["ccu"], 2) == 0.90
        assert "cpu-vanished-sh" in by_sess and round(by_sess["cpu-vanished-sh"]["ccu"], 2) == 0.90

        panel_db = app.state.panel.db
        ms1 = panel_db.get_managed_session("g4-vanished-plain")
        ms2 = panel_db.get_managed_session("cpu-vanished-sh")
        assert ms1["status"] == "stopped" and ms1["ended_at"]
        assert ms2["status"] == "stopped" and ms2["ended_at"]
        sj = panel_db.get_shutdown_job("stop-stuck-1")
        assert sj["overall_status"] == "completed"


# ==============================================================================
# 6. Param gate / >=180s measured vs <180s est / same-acc reap / session_stopped linkage
# ==============================================================================


def test_fix_f_g_param_gate_wait_threshold_same_acc_and_power_card_linkage(tmp_path):
    # --- 1) Without dev_overrides in real mode, ignore short wait/retry overrides ---
    d_gate = tmp_path / "gate_case"
    h_gate = FakeColabHarness(d_gate, balance=100.00)
    _write_cfg(d_gate, {"h3_dir": str(h_gate.h3_dir)})  # dev_overrides intentionally omitted
    app_gate = create_app(
        mode="real",
        adapter=h_gate.make_adapter(d_gate),
        data_dir=str(d_gate),
        seed_path=str(d_gate / "seed.json"),
        static_dir=str(d_gate / "static"),
        startup_usage=False,
    )
    with TestClient(app_gate, base_url=BASE_URL) as c_gate:
        r_on = c_gate.post(
            "/api/power/on",
            json={
                "accelerator": "CPU",
                "session_name": "cpu-gate",
                "watchdog": False,
                "max_retries": 1,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200
        assert r_on.json()["power_on"]["max_retries"] == 3  # Request override 1 ignored by param gate

        r_st = c_gate.post(
            "/api/sessions/cpu-gate/stop",
            json={"wait": False, "usage_wait_sec": 0.02, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        assert r_st.status_code == 200
        assert r_st.json()["shutdown"]["steps"]["step3_usage_ledger"]["wait_total_sec"] == FORMAL_POST_STOP_WAIT_SEC

    # --- 2) Direct post_stop_checks threshold: wait_sec=180.0 measured vs 60.0 estimated ---
    d_wait = tmp_path / "wait_case"
    h_wait = FakeColabHarness(d_wait, balance=200.00)
    _write_cfg(d_wait, {"h3_dir": str(h_wait.h3_dir), "dev_overrides": True})
    app_wait = create_app(
        mode="real",
        adapter=h_wait.make_adapter(d_wait),
        data_dir=str(d_wait),
        seed_path=str(d_wait / "seed.json"),
        static_dir=str(d_wait / "static"),
        startup_usage=False,
    )
    with TestClient(app_wait, base_url=BASE_URL) as c_wait:
        panel = app_wait.state.panel
        db = panel.db
        past_due = (datetime.now(TZ) - timedelta(seconds=1)).isoformat(timespec="milliseconds")
        h_wait.balance = 198.50
        chk_short = db.create_post_stop_check(
            shutdown_job_id=None,
            session_name="sess-short-60",
            endpoint="ep-s1",
            accelerator="G4",
            started_at=now_iso(),
            stopped_at=now_iso(),
            verified_zero_at=now_iso(),
            due_at=past_due,
            wait_sec=60.0,
            baseline_balance_ccu=200.00,
        )
        c_wait.portal.call(panel.power._run_post_stop_check, chk_short)

        chk_180 = db.create_post_stop_check(
            shutdown_job_id=None,
            session_name="sess-full-180",
            endpoint="ep-s2",
            accelerator="G4",
            started_at=now_iso(),
            stopped_at=now_iso(),
            verified_zero_at=now_iso(),
            due_at=past_due,
            wait_sec=180.0,
            baseline_balance_ccu=200.00,
        )
        c_wait.portal.call(panel.power._run_post_stop_check, chk_180)

        entries = {e["session"]: e for e in c_wait.get("/api/ledger").json()["entries"]}
        assert entries["sess-short-60"]["ccu_is_estimate"] is True
        assert entries["sess-full-180"]["ccu_is_estimate"] is False
        assert round(entries["sess-full-180"]["ccu"], 2) == 1.50

    # --- 3) Same-accelerator orphan isolation + active_power_on.session_stopped linkage ---
    d_iso = tmp_path / "iso_case"
    h_iso = FakeColabHarness(d_iso, balance=600.00)
    _write_cfg(
        d_iso,
        {
            "h3_dir": str(h_iso.h3_dir),
            "dev_overrides": True,
            "post_stop_usage_wait_sec": 0.03,
            "stop_verify_interval_sec": 0.02,
        },
    )

    def mixed_acc_fail(cmd_list, sname, gpu, cfg_path, attempt_idx):
        # Emit both a different-accelerator CPU orphan and a same-accelerator G4 orphan
        h_iso.add_server_session(None, "ep-cpu-innocent", "CPU", config_path=None)
        h_iso.add_server_session(None, "ep-g4-leak-target", "G4", config_path=None)
        return subprocess.CompletedProcess(cmd_list, 1, "", "500 mixed orphan fail")

    h_iso.new_handler = mixed_acc_fail
    app_iso = create_app(
        mode="real",
        adapter=h_iso.make_adapter(d_iso),
        data_dir=str(d_iso),
        seed_path=str(d_iso / "seed.json"),
        static_dir=str(d_iso / "static"),
        startup_usage=False,
    )
    with TestClient(app_iso, base_url=BASE_URL) as c_iso:
        r_fail = c_iso.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-mixed-reap",
                "watchdog": False,
                "max_retries": 1,
                "orphan_recheck_count": 1,
                "orphan_recheck_wait_sec": 0.01,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        po_fail = r_fail.json()["power_on"]
        assert "ep-g4-leak-target" in po_fail["reaped_endpoints"]
        assert "ep-cpu-innocent" not in po_fail["reaped_endpoints"]
        assert [s["endpoint"] for s in h_iso.server_sessions] == ["ep-cpu-innocent"]

        # Normal boot + stop verifies active_power_on.session_stopped == True
        h_iso.new_handler = None
        r_ok = c_iso.post(
            "/api/power/on",
            json={"accelerator": "CPU", "session_name": "cpu-link-g", "watchdog": False, "wait": True},
            headers=PANEL_HEADERS,
        )
        assert r_ok.status_code == 200
        assert not c_iso.get("/api/power/state").json()["active_power_on"].get("session_stopped")
        c_iso.post(
            "/api/sessions/cpu-link-g/stop",
            json={"wait": True, "usage_wait_sec": 0.03, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        st_after = c_iso.get("/api/power/state").json()
        assert st_after["active_power_on"]["session_name"] == "cpu-link-g"
        assert st_after["active_power_on"]["session_stopped"] is True


# ==============================================================================
# 7. Idempotent seed_ledger.json deduplication (empty DB vs existing panel row)
# ==============================================================================


def test_seed_ledger_idempotent_dedup_and_monthly_total(tmp_path):
    seed_src = os.path.join(APP_DIR, "panel", "seed_ledger.json")
    raw_seed = json.loads(Path(seed_src).read_text(encoding="utf-8"))
    entries_list = raw_seed["entries"] if isinstance(raw_seed, dict) else raw_seed
    assert len(entries_list) == 12
    l012 = next((e for e in entries_list if e.get("id") == "L012"), None)
    assert l012 is not None and l012["session"] == "g4-canvas-calibration-20261205" and l012["ccu"] == 1.64

    # A) Empty DB import
    app_empty = create_app(
        mode="mock",
        data_dir=str(tmp_path / "empty_db"),
        seed_path=seed_src,
        static_dir=str(tmp_path / "static_a"),
    )
    with TestClient(app_empty, base_url=BASE_URL) as c_a:
        led_a = c_a.get("/api/ledger?month=2026-12").json()
        assert len(led_a["entries"]) == 12
        assert round(led_a["month_total_ccu"], 2) == 24.44
        # Idempotent force re-import
        res2 = import_seed_ledger(app_empty.state.panel.db, seed_src, force=True)
        assert res2["imported"] is True and res2["skipped_duplicates"] == 0
        led_a2 = c_a.get("/api/ledger?month=2026-12").json()
        assert len(led_a2["entries"]) == 12 and round(led_a2["month_total_ccu"], 2) == 24.44

    # B) Existing panel-recorded row matches (session, ccu) -> deduplicated cleanly
    dup_dir = tmp_path / "with_panel_row"
    dup_db = DB(str(dup_dir / "panel_mock.db"))
    dup_db.insert_ledger_entry(
        entry_id="L-panel-20261205-094000-1",
        date="2026-12-05",
        project="Direct Panel Boot",
        machine="G4",
        session="g4-canvas-calibration-20261205",
        ccu=1.64,
        ccu_is_estimate=False,
        note="Existing panel measured ledger row",
        source="colab_usage_diff",
        count_in_total=True,
    )
    res_dup = import_seed_ledger(dup_db, seed_src, force=True)
    assert res_dup["imported"] is True
    assert res_dup["skipped_duplicates"] == 1
    assert res_dup["count"] == 11
    dup_db.close()

    app_dup = create_app(
        mode="mock",
        data_dir=str(dup_dir),
        seed_path=seed_src,
        static_dir=str(tmp_path / "static_b"),
    )
    with TestClient(app_dup, base_url=BASE_URL) as c_b:
        led_b = c_b.get("/api/ledger?month=2026-12").json()
        ids = {e["id"] for e in led_b["entries"]}
        assert "L-panel-20261205-094000-1" in ids
        assert "L012" not in ids
        assert len(led_b["entries"]) == 12
        assert round(led_b["month_total_ccu"], 2) == 24.44


# ==============================================================================
# 8. Tasks / task_runs DB CRUD & PowerManager Coordination Hooks
# ==============================================================================


def test_tasks_db_crud_and_power_manager_task_hooks(tmp_path):
    harness = FakeColabHarness(tmp_path, balance=900.00)
    _write_cfg(
        tmp_path,
        {
            "h3_dir": str(harness.h3_dir),
            "dev_overrides": True,
            "post_stop_usage_wait_sec": 0.04,
            "stop_verify_interval_sec": 0.02,
        },
    )
    app = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        db: DB = panel.db

        # 1) tasks CRUD
        t1 = db.create_task(
            {
                "id": "T-1",
                "title": "Storyboard Task One",
                "project_id": "proj1",
                "source_type": "existing",
                "config_path": str(harness.h3_dir / "template_project_config.json"),
                "status": "draft",
                "profile": "speed",
                "max_minutes": 60,
            }
        )
        t2 = db.create_task(
            {
                "id": "T-2",
                "title": "Storyboard Task Two",
                "source_type": "template",
                "config_path": str(harness.h3_dir / "template_project_config.json"),
                "status": "approved",
                "max_minutes": 30,
                "self_check_json": {"ok": True},
                "self_check_passed": True,
            }
        )
        assert t1["queue_order"] == 1 and t2["queue_order"] == 2
        assert db.get_task("T-1")["title"] == "Storyboard Task One"
        assert [t["id"] for t in db.list_tasks(status="approved")] == ["T-2"]

        db.reorder_tasks(["T-2", "T-1"])
        assert [t["id"] for t in db.list_tasks()] == ["T-2", "T-1"]

        db.update_task("T-1", status="approved", approval_json={"ccu_cap": 15.0})
        assert len(db.list_tasks(status="approved")) == 2

        # 2) task_runs CRUD
        r1 = db.create_task_run(
            {
                "id": "R-1",
                "task_id": "T-2",
                "mode": "real",
                "status": "running",
                "session_name": "task-sess-2",
                "shots_requested_json": ["S01", "S02"],
            }
        )
        assert r1["status"] == "running"
        assert len(db.active_task_runs()) == 1
        db.update_task_run("R-1", current_shot_id="S01", completed_shots_json=["S01"])
        assert db.get_task_run("R-1")["current_shot_id"] == "S01"
        assert len(db.list_task_runs("T-2")) == 1
        assert db.delete_task("T-1") is True and db.get_task("T-1") is None

        # 3) PowerManager.set_approved_tasks_provider / set_run_approved_tasks_callback hooks
        triggered_sessions: list[str] = []
        panel.power.set_approved_tasks_provider(lambda: db.list_tasks(status="approved"))
        panel.power.set_run_approved_tasks_callback(lambda sname: triggered_sessions.append(sname))

        # run_approved_tasks=True with watchdog=False is rejected with 422
        r_no_dog = c.post(
            "/api/power/on",
            json={
                "accelerator": "CPU",
                "session_name": "cpu-auto-task",
                "watchdog": False,
                "run_approved_tasks": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_no_dog.status_code == 422
        assert triggered_sessions == []

        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "CPU",
                "session_name": "cpu-auto-task",
                "watchdog": True,
                "run_approved_tasks": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200
        assert triggered_sessions == ["cpu-auto-task"]
        assert panel.power.has_active_sessions() is True

        # Clean up the booted machine
        c.post(
            "/api/sessions/cpu-auto-task/stop",
            json={"wait": True, "usage_wait_sec": 0.04, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        assert panel.power.has_active_sessions() is False

        # 4) register_task_session with isolated sessions_config_path avoids external_overlap + schedule_task_post_stop_ledger
        task_sess_cfg = tmp_path / "tasks" / "T-2" / "colab_sessions.json"
        harness.add_server_session("task-g4-run", "ep-task-g4-1", "G4", str(task_sess_cfg))
        c.portal.call(panel.poll_once)

        ms_task = panel.power.register_task_session(
            "task-g4-run",
            "G4",
            45.0,
            str(task_sess_cfg),
            900.00,
            "Storyboard Task Two",
        )
        assert ms_task["session_name"] == "task-g4-run"
        assert ms_task["had_external_overlap"] == 0
        assert panel.power.has_active_sessions() is True

        # Simulate task stopping session and scheduling post-stop reconciliation
        harness.server_sessions = [s for s in harness.server_sessions if s.get("name") != "task-g4-run"]
        harness.balance = 898.80
        sched = panel.power.schedule_task_post_stop_ledger(
            "task-g4-run",
            900.00,
            "Storyboard Task Two",
            "G4",
            "task_finished",
            wait_sec=0.04,
        )
        assert sched["check_id"] is not None

        hit = None
        for _ in range(50):
            matches = [e for e in c.get("/api/ledger").json()["entries"] if e.get("session") == "task-g4-run"]
            if matches:
                hit = matches[0]
                break
            time.sleep(0.05)
        assert hit is not None
        assert hit["project"] == "Storyboard Task Two"
        # wait_sec=0.04 < 180s marks estimate in real mode, while delta 1.20 is recorded without external_overlap
        assert round(hit["ccu"], 2) == 1.20
        assert "external concurrent" not in (hit["note"] or "").lower()
