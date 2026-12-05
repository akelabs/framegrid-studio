"""Power management edge-case tests: minimum duration guardrail, idle-skip
notice lifecycle, G4 zero-delta billing-lag reconciliation, Drive DB migration,
and atomic Drive ID backfill.

Runs exclusively against FakeColabHarness / Mock adapters (0.00 CCU); never
opens a real Colab session.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from panel.config import resolve_h3_dir  # noqa: E402
from panel.db import TZ, now_iso  # noqa: E402
from panel.main import create_app  # noqa: E402
from panel.power import DEFAULT_BOOTSTRAP_BUFFER_MINUTES  # noqa: E402
from tests.test_power import BASE_URL, PANEL_HEADERS, FakeColabHarness, _write_cfg  # noqa: E402


def _build_real_harness_app(tmp_path: Path, *, balance: float = 1000.0, extra_cfg: dict | None = None):
    harness = FakeColabHarness(tmp_path, balance=balance)
    cfg = {
        "h3_dir": str(harness.h3_dir),
        "dev_overrides": True,
        "post_stop_usage_wait_sec": 0.03,
        "stop_verify_interval_sec": 0.02,
        "bootstrap_poll_interval_sec": 0.01,
    }
    if extra_cfg:
        cfg.update(extra_cfg)
    _write_cfg(tmp_path, cfg)
    app = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    return app, harness


# ==============================================================================
# Pre-boot minimum duration guardrail (422 block, 0 CCU) and buffer config
# ==============================================================================


def test_bootstrap_buffer_defaults_and_422_guard_before_colab_new(tmp_path: Path):
    app, harness = _build_real_harness_app(tmp_path, balance=500.0)
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        # 1) defaults_payload and preflight both return bootstrap_buffer_minutes == 6.0
        st = c.get("/api/power/state").json()
        assert st["defaults"]["bootstrap_buffer_minutes"] == DEFAULT_BOOTSTRAP_BUFFER_MINUTES == 6.0

        pre = c.post("/api/power/preflight", headers=PANEL_HEADERS).json()
        assert pre["defaults"]["bootstrap_buffer_minutes"] == 6.0

        # 2) bootstrap_comfy=True with max_minutes <= 8.0 (e.g. 5.0, 8.0) -> 422 block and 0 colab new calls
        for bad_min in (5, 8, 8.0):
            r_bad = c.post(
                "/api/power/on",
                json={
                    "accelerator": "G4",
                    "session_name": f"g4-short-{int(bad_min)}",
                    "max_minutes": bad_min,
                    "watchdog": True,
                    "bootstrap_comfy": True,
                    "run_approved_tasks": False,
                    "wait": True,
                },
                headers=PANEL_HEADERS,
            )
            assert r_bad.status_code == 422, f"Expected 422 for max_minutes={bad_min}, got {r_bad.status_code}"
            err_msg = r_bad.json().get("error", "")
            assert "9" in err_msg and "ComfyUI" in err_msg
        assert harness.new_calls == 0

        # 3) run_approved_tasks=True with max_minutes=8.0 (even with approved task) -> 422 and 0 colab new calls
        panel.power.set_approved_tasks_provider(lambda: [{"id": "t1", "title": "demo"}])
        r_run_short = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-run-short",
                "max_minutes": 8,
                "watchdog": True,
                "bootstrap_comfy": False,
                "run_approved_tasks": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_run_short.status_code == 422
        assert harness.new_calls == 0

        # 4) Bare boot (bootstrap_comfy=False, run_approved_tasks=False) allows max_minutes=5
        r_bare = c.post(
            "/api/power/on",
            json={
                "accelerator": "CPU",
                "session_name": "cpu-short-bare",
                "max_minutes": 5,
                "watchdog": True,
                "bootstrap_comfy": False,
                "run_approved_tasks": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_bare.status_code == 200
        assert r_bare.json()["power_on"]["status"] == "ready"
        assert harness.new_calls == 1

        c.post("/api/sessions/cpu-short-bare/stop", json={"wait": True}, headers=PANEL_HEADERS)

        # 5) Valid duration (max_minutes=9 > 6+2) with bootstrap_comfy=True succeeds
        r_ok = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-valid-9m",
                "max_minutes": 9,
                "watchdog": True,
                "bootstrap_comfy": True,
                "run_approved_tasks": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["power_on"]["status"] == "ready"
        assert harness.new_calls == 2


def test_custom_bootstrap_buffer_from_config(tmp_path: Path):
    app, harness = _build_real_harness_app(tmp_path, extra_cfg={"bootstrap_buffer_minutes": 4.0})
    with TestClient(app, base_url=BASE_URL) as c:
        st = c.get("/api/power/state").json()
        assert st["defaults"]["bootstrap_buffer_minutes"] == 4.0

        # buffer=4.0 -> threshold is 6.0; 6.0 is rejected, 7.0 is allowed
        r_bad = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-cfg-short",
                "max_minutes": 6,
                "watchdog": True,
                "bootstrap_comfy": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_bad.status_code == 422
        assert "7" in r_bad.json().get("error", "")
        assert harness.new_calls == 0

        r_ok = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-cfg-ok",
                "max_minutes": 7,
                "watchdog": True,
                "bootstrap_comfy": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["power_on"]["status"] == "ready"
        assert harness.new_calls == 1


def test_run_approved_task_120m_power_90m_returns_422_zero_colab_new(tmp_path: Path):
    """When the head approved task requires 120m and boot requests 90m with
    run_approved_tasks=True, reject with 422 and 0 colab new calls; when boot
    duration is sufficient, allocate once and trigger the approved task.
    """
    app, harness = _build_real_harness_app(tmp_path, balance=500.0)
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        triggered: list[str] = []

        # Head approved task has max_minutes=120 (unspecified defaults to 120)
        panel.power.set_approved_tasks_provider(
            lambda: [{"id": "t-120", "title": "120-minute main trailer task", "max_minutes": 120}]
        )
        panel.power.set_run_approved_tasks_callback(lambda sname, **_kw: triggered.append(sname) or ["t-120"])

        # defaults and preflight expose first approved task max_minutes and minimum recommended boot duration (120 + 6 = 126)
        st = c.get("/api/power/state").json()
        assert st["defaults"]["bootstrap_buffer_minutes"] == 6.0
        assert st["defaults"]["first_approved_max_minutes"] == 120.0
        assert st["defaults"]["min_power_minutes_for_first_approved"] == 126

        # 1) Task max 120m, boot 90m, run_approved_tasks=True -> 422 and 0 colab new calls
        r_short = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-too-short-90m",
                "max_minutes": 90,
                "watchdog": True,
                "bootstrap_comfy": True,
                "run_approved_tasks": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_short.status_code == 422
        err_msg = r_short.json().get("error", "")
        assert "at least 126 minutes" in err_msg
        assert "under 84 minutes" in err_msg
        assert harness.new_calls == 0
        assert triggered == []

        # 2) Omitting max_minutes on the approved task still enforces default 120m guardrail
        panel.power.set_approved_tasks_provider(lambda: [{"id": "t-default", "title": "Default 120m task"}])
        r_def = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-default-120m-fail",
                "max_minutes": 90,
                "watchdog": True,
                "bootstrap_comfy": False,
                "run_approved_tasks": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_def.status_code == 422
        assert "126" in r_def.json().get("error", "")
        assert harness.new_calls == 0

        # 3) Sufficient duration (126 - 6 >= 120) boots one machine and starts approved task
        panel.power.set_approved_tasks_provider(
            lambda: [{"id": "t-120", "title": "120-minute main trailer task", "max_minutes": 120}]
        )
        r_ok = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-enough-126m",
                "max_minutes": 126,
                "watchdog": True,
                "bootstrap_comfy": True,
                "run_approved_tasks": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["power_on"]["status"] == "ready"
        assert harness.new_calls == 1
        assert triggered == ["g4-enough-126m"]


# ==============================================================================
# Idle-skip notice lifecycle when boot finishes with zero runnable tasks
# ==============================================================================


def test_idle_skip_notice_lifecycle_and_cleanup(tmp_path: Path):
    app, harness = _build_real_harness_app(tmp_path)
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel

        # 1) When idle with no takeover session, takeover exposes default empty flags
        tk_empty = c.get("/api/power/state").json()["takeover"]
        assert tk_empty["takeover_active"] is False
        assert tk_empty["auto_trigger_skipped"] is False
        assert tk_empty["idle_notice"] == ""

        # 2) Queue appears to have an approved task (max_minutes=10 passes 30-6>=10),
        #    but callback returns [] (e.g., skipped by precheck)
        panel.power.set_approved_tasks_provider(
            lambda: [{"id": "t-skip", "title": "Skipped task", "max_minutes": 10}]
        )
        panel.power.set_run_approved_tasks_callback(lambda _sname, **_kw: [])

        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-idle-skip",
                "max_minutes": 30,
                "watchdog": True,
                "bootstrap_comfy": True,
                "run_approved_tasks": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200
        assert r_on.json()["power_on"]["status"] == "ready"

        tk = c.get("/api/power/state").json()["takeover"]
        assert tk["takeover_active"] is True
        assert tk["session_name"] == "g4-idle-skip"
        assert tk["auto_trigger_skipped"] is True
        assert isinstance(tk["idle_notice"], str) and len(tk["idle_notice"]) > 0
        assert "ComfyUI" in tk["idle_notice"] and "stop" in tk["idle_notice"].lower()

        active_info = panel.power.get_active_takeover_session()
        assert active_info is not None
        assert active_info["auto_trigger_skipped"] is True
        assert active_info["idle_notice"] == tk["idle_notice"]

        # 3) Stopping the session clears _idle_skip_notices and resets takeover state
        r_stop = c.post("/api/sessions/g4-idle-skip/stop", json={"wait": True}, headers=PANEL_HEADERS)
        assert r_stop.status_code == 200
        assert "g4-idle-skip" not in panel.power._idle_skip_notices
        tk_after_stop = c.get("/api/power/state").json()["takeover"]
        assert tk_after_stop["takeover_active"] is False
        assert tk_after_stop["auto_trigger_skipped"] is False
        assert tk_after_stop["idle_notice"] == ""

        # 4) Re-booting the same session name clears any stale notice entry
        panel.power._idle_skip_notices["g4-idle-skip"] = "Stale residual notice"
        r_reopen = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-idle-skip",
                "max_minutes": 30,
                "watchdog": True,
                "bootstrap_comfy": False,
                "run_approved_tasks": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_reopen.status_code == 200
        tk_reopen = c.get("/api/power/state").json()["takeover"]
        assert tk_reopen["takeover_active"] is True
        assert tk_reopen["auto_trigger_skipped"] is False
        assert tk_reopen["idle_notice"] == ""
        c.post("/api/sessions/g4-idle-skip/stop", json={"wait": True}, headers=PANEL_HEADERS)

        # 5) When callback returns non-empty started list ["t-ok"], no idle notice is written
        panel.power.set_run_approved_tasks_callback(lambda _sname, **_kw: ["t-ok"])
        r_ok_task = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-task-started",
                "max_minutes": 30,
                "watchdog": True,
                "bootstrap_comfy": False,
                "run_approved_tasks": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_ok_task.status_code == 200
        tk_started = c.get("/api/power/state").json()["takeover"]
        assert tk_started["takeover_active"] is True
        assert tk_started["auto_trigger_skipped"] is False
        assert tk_started["idle_notice"] == ""


# ==============================================================================
# G4 >60s with diff_ccu == 0.0 zero-delta billing lag annotation & recovery
# ==============================================================================


def test_g4_zero_usage_lag_estimate_ledger(tmp_path: Path):
    app, harness = _build_real_harness_app(tmp_path, balance=200.00)
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        db = panel.db

        now_dt = datetime.now(TZ)
        past_due = (now_dt - timedelta(seconds=1)).isoformat(timespec="milliseconds")
        zero_at = now_dt.isoformat(timespec="seconds")
        started_150s_ago = (now_dt - timedelta(seconds=150)).isoformat(timespec="seconds")
        started_30s_ago = (now_dt - timedelta(seconds=30)).isoformat(timespec="seconds")

        # 1) G4 ran 150s (>60s), unchanged balance (diff_ccu=0.0), wait_sec >= 180s
        #    Must record as 0.0 estimate excluded from totals (source=colab_usage_zero_lag_estimate)
        chk_g4_lag = db.create_post_stop_check(
            shutdown_job_id=None,
            session_name="g4-zero-lag-150s",
            endpoint="ep-g4-lag",
            accelerator="G4",
            started_at=started_150s_ago,
            stopped_at=zero_at,
            verified_zero_at=zero_at,
            due_at=past_due,
            wait_sec=180.0,
            baseline_balance_ccu=200.00,
        )
        c.portal.call(panel.power._run_post_stop_check, chk_g4_lag)

        # 2) G4 ran only 30s (<=60s), diff_ccu=0.0 -> measured 0.0 (not zero_lag_estimate)
        chk_g4_short = db.create_post_stop_check(
            shutdown_job_id=None,
            session_name="g4-zero-30s",
            endpoint="ep-g4-short",
            accelerator="G4",
            started_at=started_30s_ago,
            stopped_at=zero_at,
            verified_zero_at=zero_at,
            due_at=past_due,
            wait_sec=180.0,
            baseline_balance_ccu=200.00,
        )
        c.portal.call(panel.power._run_post_stop_check, chk_g4_short)

        # 3) CPU ran 150s (>60s), diff_ccu=0.0 -> CPU does not trigger zero_lag_estimate
        chk_cpu_zero = db.create_post_stop_check(
            shutdown_job_id=None,
            session_name="cpu-zero-150s",
            endpoint="ep-cpu-zero",
            accelerator="CPU",
            started_at=started_150s_ago,
            stopped_at=zero_at,
            verified_zero_at=zero_at,
            due_at=past_due,
            wait_sec=180.0,
            baseline_balance_ccu=200.00,
        )
        c.portal.call(panel.power._run_post_stop_check, chk_cpu_zero)

        # 4) G4 ran 150s (>60s), balance dropped by 0.42 CCU -> measured colab_usage_diff
        harness.balance = 199.58
        chk_g4_real = db.create_post_stop_check(
            shutdown_job_id=None,
            session_name="g4-real-diff-150s",
            endpoint="ep-g4-real",
            accelerator="G4",
            started_at=started_150s_ago,
            stopped_at=zero_at,
            verified_zero_at=zero_at,
            due_at=past_due,
            wait_sec=180.0,
            baseline_balance_ccu=200.00,
        )
        c.portal.call(panel.power._run_post_stop_check, chk_g4_real)

        ledger_payload = c.get("/api/ledger").json()
        entries = {e["session"]: e for e in ledger_payload["entries"]}

        e_lag = entries["g4-zero-lag-150s"]
        expected_ref_ccu = round((150.0 / 3600.0) * float(panel.rates["G4"]), 4)
        assert e_lag["ccu"] == 0.0
        assert e_lag["ccu_is_estimate"] is True
        assert e_lag["count_in_total"] is False
        assert e_lag["source"] == "colab_usage_zero_lag_estimate"
        note_lag = e_lag.get("note") or ""
        assert "Est: G4 allocated 150s" in note_lag
        assert f"ref ~{expected_ref_ccu} CCU" in note_lag
        assert "balance delta 0.00 CCU pending reconciliation" in note_lag
        assert e_lag["id"] in ledger_payload["month_total_excluded_ids"]
        chk_lag_row = db.get_post_stop_check(chk_g4_lag)
        assert chk_lag_row is not None and bool(chk_lag_row.get("lag_pending")) is True

        e_short = entries["g4-zero-30s"]
        assert e_short["ccu"] == 0.0
        assert e_short["ccu_is_estimate"] is False
        assert e_short["source"] == "colab_usage_diff"

        e_cpu = entries["cpu-zero-150s"]
        assert e_cpu["ccu"] == 0.0
        assert e_cpu["ccu_is_estimate"] is False
        assert e_cpu["source"] == "colab_usage_diff"

        e_real = entries["g4-real-diff-150s"]
        assert round(e_real["ccu"], 2) == 0.42
        assert e_real["ccu_is_estimate"] is False
        assert e_real["source"] == "colab_usage_diff"


def test_zero_lag_two_entries_sum_equals_balance_diff(tmp_path: Path):
    """End-to-end sequence: first stop sees zero balance delta -> balance drops
    later -> second boot checks fresh baseline and backfills first entry ->
    second run settles. Both entries and month_total_ccu must sum exactly to
    (initial_balance - final_balance) with zero double counting.
    """
    initial_balance = 200.00
    between_runs_balance = 199.32  # Delayed deduction of 0.68 CCU from run 1
    final_balance = 198.85         # Run 2 settles another 0.47 CCU (total diff 1.15 CCU)
    expected_first_diff = round(initial_balance - between_runs_balance, 4)
    expected_second_diff = round(between_runs_balance - final_balance, 4)
    expected_total_diff = round(initial_balance - final_balance, 4)

    app, harness = _build_real_harness_app(
        tmp_path,
        balance=initial_balance,
        extra_cfg={"zero_lag_recheck_wait_sec": 3600.0},
    )
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        db = panel.db

        # 1) First boot records fresh starting balance 200.00
        r_on1 = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-lag-first",
                "max_minutes": 30,
                "watchdog": False,
                "bootstrap_comfy": False,
                "run_approved_tasks": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on1.status_code == 200, r_on1.text
        ms1 = db.get_managed_session("g4-lag-first")
        assert ms1 is not None and ms1["pre_balance_ccu"] == pytest.approx(initial_balance, abs=1e-6)

        # Simulate 180s run then stop; Colab billing lags so balance is still 200.00
        now_dt = datetime.now(TZ)
        started_180s_ago = (now_dt - timedelta(seconds=180)).isoformat(timespec="seconds")
        db.update_managed_session_fields("g4-lag-first", started_at=started_180s_ago)
        r_stop1 = c.post(
            "/api/sessions/g4-lag-first/stop",
            json={"wait": False, "usage_wait_sec": 3600.0},
            headers=PANEL_HEADERS,
        )
        assert r_stop1.status_code == 200, r_stop1.text
        sj1_id = r_stop1.json()["shutdown"]["job_id"]
        c.portal.call(asyncio.sleep, 0.15)
        chk1_id = None
        for _ in range(30):
            sj1 = db.get_shutdown_job(sj1_id)
            chk1_id = ((sj1 or {}).get("steps") or {}).get("step3_usage_ledger", {}).get("check_id")
            if chk1_id:
                break
            c.portal.call(asyncio.sleep, 0.05)
        assert chk1_id is not None
        panel.power._usage_check_tasks.pop(chk1_id, None)
        past_due = (datetime.now(TZ) - timedelta(seconds=1)).isoformat(timespec="milliseconds")
        db.update_post_stop_check(chk1_id, due_at=past_due, wait_sec=180.0, started_at=started_180s_ago)
        c.portal.call(panel.power._run_post_stop_check, chk1_id)

        # Initial post-stop check sees unchanged balance -> entry 1 pending reconciliation
        ledger_mid = {e["session"]: e for e in c.get("/api/ledger").json()["entries"]}
        assert ledger_mid["g4-lag-first"]["ccu"] == 0.0
        assert ledger_mid["g4-lag-first"]["ccu_is_estimate"] is True
        assert ledger_mid["g4-lag-first"]["count_in_total"] is False
        assert bool(db.get_post_stop_check(chk1_id)["lag_pending"]) is True

        # 2) Delayed billing settles between runs, dropping balance to 199.32
        harness.balance = between_runs_balance

        # 3) Second boot queries fresh balance (199.32) and backfills 0.68 CCU onto run 1
        r_on2 = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-lag-second-settle",
                "max_minutes": 30,
                "watchdog": False,
                "bootstrap_comfy": False,
                "run_approved_tasks": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on2.status_code == 200, r_on2.text
        ms2 = db.get_managed_session("g4-lag-second-settle")
        assert ms2 is not None
        assert ms2["pre_balance_ccu"] == pytest.approx(between_runs_balance, abs=1e-6)
        assert bool(db.get_post_stop_check(chk1_id)["lag_pending"]) is False

        # 4) Second run executes 180s and stops; balance drops to 198.85
        now_dt2 = datetime.now(TZ)
        started2_180s_ago = (now_dt2 - timedelta(seconds=180)).isoformat(timespec="seconds")
        db.update_managed_session_fields("g4-lag-second-settle", started_at=started2_180s_ago)
        r_stop2 = c.post(
            "/api/sessions/g4-lag-second-settle/stop",
            json={"wait": False, "usage_wait_sec": 3600.0},
            headers=PANEL_HEADERS,
        )
        assert r_stop2.status_code == 200, r_stop2.text
        sj2_id = r_stop2.json()["shutdown"]["job_id"]
        chk2_id = None
        for _ in range(30):
            sj2 = db.get_shutdown_job(sj2_id)
            chk2_id = ((sj2 or {}).get("steps") or {}).get("step3_usage_ledger", {}).get("check_id")
            if chk2_id:
                break
            c.portal.call(asyncio.sleep, 0.05)
        assert chk2_id is not None
        t2_chk = panel.power._usage_check_tasks.pop(chk2_id, None)
        if t2_chk and not t2_chk.done():
            t2_chk.cancel()
        harness.balance = final_balance
        past_due2 = (datetime.now(TZ) - timedelta(seconds=1)).isoformat(timespec="milliseconds")
        db.update_post_stop_check(chk2_id, due_at=past_due2, wait_sec=180.0, started_at=started2_180s_ago)
        c.portal.call(panel.power._run_post_stop_check, chk2_id)

        # 5) Verify final ledger totals strictly equal (initial_balance - final_balance)
        ledger_res = c.get("/api/ledger").json()
        entries = ledger_res["entries"]
        assert len(entries) == 2

        by_sess = {e["session"]: e for e in entries}
        e1 = by_sess["g4-lag-first"]
        e2 = by_sess["g4-lag-second-settle"]

        assert e1["ccu"] == pytest.approx(expected_first_diff, abs=1e-6)
        assert e1["ccu_is_estimate"] is False
        assert e1["count_in_total"] is True
        assert e1["source"] == "colab_usage_diff"

        assert e2["ccu"] == pytest.approx(expected_second_diff, abs=1e-6)
        assert e2["ccu_is_estimate"] is False
        assert e2["count_in_total"] is True
        assert e2["source"] == "colab_usage_diff"

        ledger_sum = round(sum(float(e["ccu"] or 0.0) for e in entries), 4)
        assert ledger_sum == pytest.approx(expected_total_diff, abs=1e-6)
        assert ledger_res["month_total_ccu"] == pytest.approx(expected_total_diff, abs=1e-6)


def test_zero_lag_periodic_recheck_recovers_and_no_double_count(tmp_path: Path):
    """Delayed recheck timer path: after run 1 lands in lag_pending, periodic
    recheck reconciles the delayed CCU deduction before run 2 starts; run 2
    then settles independently with zero double counting.
    """
    initial_balance = 150.00
    after_lag_balance = 149.10   # Delayed deduction of 0.90 CCU
    final_balance = 148.40       # Run 2 deducts 0.70 CCU (total diff 1.60 CCU)
    expected_total = round(initial_balance - final_balance, 4)

    app, harness = _build_real_harness_app(
        tmp_path,
        balance=initial_balance,
        extra_cfg={"zero_lag_recheck_wait_sec": 10.0},
    )
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        db = panel.db

        now_dt = datetime.now(TZ)
        past_due = (now_dt - timedelta(seconds=1)).isoformat(timespec="milliseconds")
        zero_at = now_dt.isoformat(timespec="seconds")
        started_180s_ago = (now_dt - timedelta(seconds=180)).isoformat(timespec="seconds")

        chk1 = db.create_post_stop_check(
            shutdown_job_id=None,
            session_name="g4-timer-lag-1",
            endpoint="ep-timer-1",
            accelerator="G4",
            started_at=started_180s_ago,
            stopped_at=zero_at,
            verified_zero_at=zero_at,
            due_at=past_due,
            wait_sec=180.0,
            baseline_balance_ccu=initial_balance,
        )
        c.portal.call(panel.power._run_post_stop_check, chk1)
        assert bool(db.get_post_stop_check(chk1)["lag_pending"]) is True

        # Balance drops later; advance due timestamp and execute delayed recheck coroutine
        harness.balance = after_lag_balance
        t_lag = panel.power._lag_recheck_tasks.pop(chk1, None)
        if t_lag and not t_lag.done():
            t_lag.cancel()
        db.update_post_stop_check(chk1, lag_recheck_due_at=past_due)
        c.portal.call(panel.power._run_zero_lag_recheck, chk1)

        assert bool(db.get_post_stop_check(chk1)["lag_pending"]) is False
        mid_ledger = c.get("/api/ledger").json()
        assert mid_ledger["month_total_ccu"] == pytest.approx(0.90, abs=1e-6)

        # Boot run 2: fresh baseline is 149.10; run 1 is already settled so never double-counted
        r_on2 = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-timer-lag-2",
                "max_minutes": 30,
                "watchdog": False,
                "bootstrap_comfy": False,
                "run_approved_tasks": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on2.status_code == 200
        ms2 = db.get_managed_session("g4-timer-lag-2")
        assert ms2 is not None and ms2["pre_balance_ccu"] == pytest.approx(after_lag_balance, abs=1e-6)
        db.update_managed_session_fields("g4-timer-lag-2", status="stopped", ended_at=now_iso())

        harness.balance = final_balance
        chk2 = db.create_post_stop_check(
            shutdown_job_id=None,
            session_name="g4-timer-lag-2",
            endpoint="ep-timer-2",
            accelerator="G4",
            started_at=started_180s_ago,
            stopped_at=zero_at,
            verified_zero_at=zero_at,
            due_at=past_due,
            wait_sec=180.0,
            baseline_balance_ccu=ms2["pre_balance_ccu"],
        )
        c.portal.call(panel.power._run_post_stop_check, chk2)

        final_ledger = c.get("/api/ledger").json()
        by_sess = {e["session"]: e for e in final_ledger["entries"]}
        assert by_sess["g4-timer-lag-1"]["ccu"] == pytest.approx(0.90, abs=1e-6)
        assert by_sess["g4-timer-lag-2"]["ccu"] == pytest.approx(0.70, abs=1e-6)
        total_sum = round(sum(float(e["ccu"] or 0.0) for e in final_ledger["entries"]), 4)
        assert total_sum == pytest.approx(expected_total, abs=1e-6)
        assert final_ledger["month_total_ccu"] == pytest.approx(expected_total, abs=1e-6)


# ==============================================================================
# Drive DB schema migration, redaction, startup recovery & atomic backfill
# ==============================================================================


def test_db_drive_schema_sanitization_and_recovery(tmp_path: Path):
    import sqlite3
    from panel.db import DB

    db_file = tmp_path / "legacy.db"
    # Create a legacy tasks table without Drive columns to verify idempotent schema migration
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        """CREATE TABLE tasks (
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
               created_at TEXT NOT NULL,
               updated_at TEXT NOT NULL
           )"""
    )
    conn.commit()
    conn.close()

    db = DB(str(db_file))
    try:
        tcols = {r[1] for r in db.conn.execute("PRAGMA table_info(tasks)").fetchall()}
        for col in ("drive_folder_id", "drive_folder_name", "drive_folder_year", "drive_folder_confirmed"):
            assert col in tcols

        # media_assets CRUD
        ma = db.upsert_media_asset(
            {
                "asset_id": "ma-1",
                "task_id": "task-1",
                "category": "portrait",
                "role_key": "A",
                "filename": "01-host-portrait.jpg",
                "local_path": str(tmp_path / "01.jpg"),
                "file_bytes": 1234,
                "local_sha256": "abc123",
                "spec_ok": True,
                "spec_level": "pass",
                "spec_issues_json": [],
                "sync_status": "uploading",
            }
        )
        assert ma["asset_id"] == "ma-1"
        assert db.list_media_assets(task_id="task-1", category="portrait")[0]["filename"] == "01-host-portrait.jpg"

        # drive_sync_jobs redaction contract: never expose resumable_session_uri publicly
        secret_uri = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=SECRET_123"
        job = db.create_drive_sync_job(
            {
                "job_id": "dj-1",
                "asset_id": "ma-1",
                "task_id": "task-1",
                "direction": "upload",
                "status": "running",
                "total_bytes": 1234,
                "resumable_session_uri": secret_uri,
            }
        )
        assert "resumable_session_uri" not in job
        assert job["has_resumable_session"] is True

        pub_one = db.get_drive_sync_job_public("dj-1")
        assert pub_one is not None and "resumable_session_uri" not in pub_one
        assert pub_one["has_resumable_session"] is True

        pub_list = db.list_drive_sync_jobs(task_id="task-1")
        assert len(pub_list) == 1
        assert "resumable_session_uri" not in pub_list[0]
        assert pub_list[0]["has_resumable_session"] is True

        assert db.get_drive_sync_job_secret_uri("dj-1") == secret_uri

        # Startup recovery: running/verifying jobs and uploading/verifying assets revert to paused
        recovered = db.recover_drive_jobs_on_startup()
        assert recovered == 1
        assert db.get_drive_sync_job_public("dj-1")["status"] == "paused"
        assert db.get_media_asset("ma-1")["sync_status"] == "paused"
    finally:
        db.close()


def test_tasks_atomic_save_and_backfill_four_states(tmp_path: Path):
    from panel.db import DB
    from panel.tasks import TaskManager, save_json_utf8_no_bom

    repo_root = Path(APP_DIR).parent
    syn_h3 = tmp_path / "h3"
    syn_h3.mkdir(parents=True, exist_ok=True)
    save_json_utf8_no_bom(
        syn_h3 / "template_project_config.json",
        {
            "project_id": "sample-template",
            "title": "Sample Template",
            "project_drive_folder_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
            "canvas": {"width": 768, "height": 1344},
            "input_assets": {
                "images": {
                    "A": {"filename": "01-host-portrait.jpg", "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>"},
                    "SCENE": {"filename": "02-studio-scene.jpg", "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>"},
                },
                "voice_seeds": {
                    "A": {"filename": "role_a_seed.wav", "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>"},
                },
            },
            "shots": [
                {"shot_id": "S01", "frames": 107, "seeds": [1001], "prompt": "Host: <d>[English]Ready.</d>"}
            ],
        },
    )
    db = DB(str(tmp_path / "panel.db"))
    try:
        mgr = TaskManager(
            db,
            data_dir=tmp_path,
            repo_root=repo_root,
            h3_dir=syn_h3,
            runner_mode="mock",
        )
        cfg_file = tmp_path / "sample.json"
        text, sha = save_json_utf8_no_bom(cfg_file, {"k": "v", "n": 1})
        raw_bytes = cfg_file.read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf")
        assert list(tmp_path.glob(".tmp_sample.json_*")) == []
        assert json.loads(text) == {"k": "v", "n": 1}
        assert len(sha) == 64

        t_res = mgr.create_task({"source_type": "template", "title": "Backfill test task"})
        tid = t_res["task"]["id"]
        cfg_p = Path(t_res["task"]["config_path"])

        # 1) unverified checksum and empty drive_file_id are skipped -> file untouched
        r_unv = mgr.backfill_drive_to_config(
            tid,
            asset_updates=[
                {"category": "portrait", "role_key": "A", "drive_file_id": "fid-bad", "checksum_algo": "unverified"},
                {"category": "scene", "role_key": "SCENE", "drive_file_id": "", "checksum_algo": "sha256"},
            ],
        )
        assert r_unv["written"] is False and r_unv["status"] == "unchanged"

        # 2) draft state atomically backfills project_drive_folder_id + input_assets and updates config_sha256
        r_draft = mgr.backfill_drive_to_config(
            tid,
            project_drive_folder_id="fld-proj-001",
            asset_updates=[
                {
                    "category": "portrait",
                    "role_key": "A",
                    "filename": "01-host-portrait.jpg",
                    "drive_file_id": "fid-img-a",
                    "sha256": "a" * 64,
                    "checksum_algo": "sha256",
                },
                {
                    "category": "voice",
                    "role_key": "A",
                    "filename": "role_a_seed.wav",
                    "drive_file_id": "fid-voice-a",
                    "local_sha256": "b" * 64,
                    "checksum_algo": "md5",
                },
            ],
        )
        assert r_draft["written"] is True and r_draft["status"] == "written"
        written_cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        assert written_cfg["project_drive_folder_id"] == "fld-proj-001"
        assert written_cfg["input_assets"]["images"]["A"]["drive_file_id"] == "fid-img-a"
        assert written_cfg["input_assets"]["images"]["A"]["sha256"] == "a" * 64
        assert written_cfg["input_assets"]["voice_seeds"]["A"]["drive_file_id"] == "fid-voice-a"
        assert written_cfg["input_assets"]["voice_seeds"]["A"]["sha256"] == "b" * 64
        assert not cfg_p.read_bytes().startswith(b"\xef\xbb\xbf")

        # 3) approved state: no-op -> unchanged; mutation -> requires_confirm; confirmed -> write & invalidate
        cur_sha = db.get_task(tid)["config_sha256"]
        db.update_task(
            tid,
            status="approved",
            self_check_passed=1,
            approval_json={"valid": True, "consumed": False, "ccu_cap": 15.0, "config_sha256": cur_sha},
        )
        r_same = mgr.backfill_drive_to_config(tid, project_drive_folder_id="fld-proj-001")
        assert r_same["written"] is False and r_same["status"] == "unchanged"

        r_need_confirm = mgr.backfill_drive_to_config(
            tid,
            asset_updates=[
                {
                    "category": "scene",
                    "role_key": "SCENE",
                    "filename": "02-studio-scene.jpg",
                    "drive_file_id": "fid-scene-1",
                    "sha256": "c" * 64,
                    "checksum_algo": "sha256",
                }
            ],
            confirm_invalidate_approval=False,
        )
        assert r_need_confirm["written"] is False
        assert r_need_confirm["status"] == "requires_confirm"
        assert r_need_confirm["requires_confirmation"] is True
        assert db.get_task(tid)["status"] == "approved"

        # If a running power-on job has run_approved_tasks=True while task is approved -> skipped_active
        db.save_power_job(
            {
                "job_id": "pon-backfill-1",
                "session_name": "g4-bf",
                "status": "running",
                "phase": "allocating",
                "started_at": now_iso(),
                "run_approved_tasks": True,
            }
        )
        r_power_skip = mgr.backfill_drive_to_config(
            tid,
            asset_updates=[
                {
                    "category": "scene",
                    "role_key": "SCENE",
                    "drive_file_id": "fid-scene-1",
                    "sha256": "c" * 64,
                    "checksum_algo": "sha256",
                }
            ],
            confirm_invalidate_approval=True,
        )
        assert r_power_skip["written"] is False and r_power_skip["status"] == "skipped_active"

        # Once power-on finishes, confirm_invalidate_approval=True writes and invalidates approval
        db.save_power_job(
            {
                "job_id": "pon-backfill-1",
                "session_name": "g4-bf",
                "status": "ready",
                "phase": "ready",
                "started_at": now_iso(),
                "run_approved_tasks": True,
            }
        )
        r_confirm = mgr.backfill_drive_to_config(
            tid,
            asset_updates=[
                {
                    "category": "scene",
                    "role_key": "SCENE",
                    "filename": "02-studio-scene.jpg",
                    "drive_file_id": "fid-scene-1",
                    "sha256": "c" * 64,
                    "checksum_algo": "sha256",
                }
            ],
            confirm_invalidate_approval=True,
        )
        assert r_confirm["written"] is True and r_confirm["status"] == "written_approval_invalidated"
        t_after = db.get_task(tid)
        assert t_after["status"] == "pending_approval"
        app_after = json.loads(t_after["approval_json"])
        assert app_after["valid"] is False
        assert "Config modified by Drive file ID backfill" in app_after["invalid_reason"]

        # 4) running status or active task_run -> skipped_active
        db.update_task(tid, status="running")
        r_running = mgr.backfill_drive_to_config(tid, project_drive_folder_id="fld-other")
        assert r_running["written"] is False and r_running["status"] == "skipped_active"

        db.update_task(tid, status="draft")
        db.create_task_run(
            {
                "id": "run-active-bf",
                "task_id": tid,
                "mode": "mock",
                "status": "running",
                "phase": "running_shots",
            }
        )
        r_run_active = mgr.backfill_drive_to_config(tid, project_drive_folder_id="fld-other")
        assert r_run_active["written"] is False and r_run_active["status"] == "skipped_active"
    finally:
        db.close()


# ==============================================================================
# Static compliance checks: zero BOM, zero hardcoded colors, frontend contracts
# ==============================================================================


def test_power_static_contract_no_bom_no_hardcoded_colors():
    root = Path(APP_DIR)
    target_files = [
        root / "panel" / "power.py",
        root / "panel" / "db.py",
        root / "panel" / "tasks.py",
        root / "panel" / "qc.py",
        root / "panel" / "static" / "js" / "power.js",
        root / "panel" / "static" / "overview.html",
        Path(__file__),
    ]
    orchestrate_fp = Path(resolve_h3_dir(project_dir=str(root.parent))) / "orchestrate_g4.py"
    if orchestrate_fp.is_file():
        target_files.append(orchestrate_fp)

    for fp in target_files:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{fp} must not contain UTF-8 BOM"

    color_re = re.compile(r"#[0-9a-fA-F]{3,8}\b|\brgba?\s*\(|\bhsla?\s*\(", re.IGNORECASE)
    for fe in (
        root / "panel" / "static" / "js" / "power.js",
        root / "panel" / "static" / "overview.html",
    ):
        txt = fe.read_text(encoding="utf-8")
        # Exclude valid URL hash links such as /tasks#create
        cleaned = txt.replace("/tasks#create", "")
        m = color_re.search(cleaned)
        assert m is None, f"{fe.name} contains forbidden hardcoded color literal: {m.group(0)}"

    ov_html = (root / "panel" / "static" / "overview.html").read_text(encoding="utf-8")
    pw_js = (root / "panel" / "static" / "js" / "power.js").read_text(encoding="utf-8")

    for marker in ("idle-skip-banner", "idle-skip-stop-btn", "po-buffer-hint"):
        assert marker in ov_html, f"overview.html missing marker {marker}"
        assert marker in pw_js, f"power.js missing marker {marker}"

    for js_marker in (
        "bootstrap_buffer_minutes",
        "auto_trigger_skipped",
        "idle_notice",
        "data-stop-session",
        "first_approved_max_minutes",
        "at least",
    ):
        assert js_marker in pw_js, f"power.js missing contract marker {js_marker}"
