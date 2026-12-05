"""Mobile routes, delayed post-stop reconciliation estimate rules, ledger pagination, and static compliance tests.

Uses FakeColabHarness / Mock adapters and isolated temp directories (0.00 CCU).
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROJECT_DIR = os.path.dirname(APP_DIR)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from panel.db import TZ, now_iso  # noqa: E402
from panel.main import create_app  # noqa: E402
from panel.power import DEFAULT_POWER_OPTIONS, DEFAULT_ZERO_LAG_RECHECK_WAIT_SEC  # noqa: E402
from tests.test_power import BASE_URL, PANEL_HEADERS, FakeColabHarness, _write_cfg  # noqa: E402


def _build_real_app(tmp_path: Path, *, balance: float = 200.0, extra_cfg: dict | None = None):
    harness = FakeColabHarness(tmp_path, balance=balance)
    cfg = {
        "h3_dir": str(harness.h3_dir),
        "dev_overrides": True,
        "post_stop_usage_wait_sec": 0.02,
        "stop_verify_interval_sec": 0.01,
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


def _create_pending_zero_lag_check(
    c: TestClient,
    panel,
    *,
    session_name: str,
    endpoint: str,
    baseline_balance: float,
    stopped_dt: datetime,
    completed_dt: datetime | None = None,
    force_estimate: bool = False,
    with_shutdown_job: bool = False,
) -> tuple[int, str | None]:
    db = panel.db
    started_s = (stopped_dt - timedelta(seconds=240)).isoformat(timespec="seconds")
    stopped_s = stopped_dt.isoformat(timespec="seconds")
    past_due = (datetime.now(TZ) - timedelta(seconds=1)).isoformat(timespec="milliseconds")

    sj_id: str | None = None
    if with_shutdown_job:
        sj = panel.power._make_shutdown_job(
            session_name=session_name,
            endpoint=endpoint,
            accelerator="G4",
            trigger="manual",
            wait_total_sec=180.0,
            before_balance_ccu=baseline_balance,
        )
        sj_id = sj["job_id"]
        panel.power._shutdown_jobs[sj_id] = sj
        db.save_shutdown_job(sj)

    chk_id = db.create_post_stop_check(
        shutdown_job_id=sj_id,
        session_name=session_name,
        endpoint=endpoint,
        accelerator="G4",
        started_at=started_s,
        stopped_at=stopped_s,
        verified_zero_at=stopped_s,
        due_at=past_due,
        wait_sec=180.0,
        baseline_balance_ccu=baseline_balance,
        force_estimate=force_estimate,
    )
    c.portal.call(panel.power._run_post_stop_check, chk_id)
    if completed_dt is not None:
        db.update_post_stop_check(chk_id, completed_at=completed_dt.isoformat(timespec="seconds"))
    chk = db.get_post_stop_check(chk_id)
    assert chk is not None and bool(chk["lag_pending"]) is True

    # Cancel auto-scheduled delayed recheck so tests trigger deterministically
    t_lag = panel.power._lag_recheck_tasks.pop(chk_id, None)
    if t_lag and not t_lag.done():
        t_lag.cancel()
    return chk_id, sj_id


# ==============================================================================
# 1. Delayed Zero-Lag Reconciliation Keeps Estimate Flag After Long Gap
# ==============================================================================


def test_zero_lag_default_900s_31min_recheck_keeps_estimate(tmp_path: Path):
    """With default zero_lag_recheck_wait_sec=900 (1800s threshold), a 31-min delayed recheck stays estimated."""
    app, harness = _build_real_app(tmp_path, balance=150.00)
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        db = panel.db
        assert panel.power._zero_lag_recheck_wait_sec() == DEFAULT_ZERO_LAG_RECHECK_WAIT_SEC == 900.0

        now = datetime.now(TZ)
        chk_id, sj_id = _create_pending_zero_lag_check(
            c,
            panel,
            session_name="g4-long-recheck",
            endpoint="ep-long-1",
            baseline_balance=150.00,
            stopped_dt=now - timedelta(minutes=34),
            completed_dt=now - timedelta(minutes=31),
            with_shutdown_job=True,
        )

        # Delayed deduction of 0.90 CCU settled via delayed recheck path
        harness.balance = 149.10
        past_due = (datetime.now(TZ) - timedelta(seconds=1)).isoformat(timespec="milliseconds")
        db.update_post_stop_check(chk_id, lag_recheck_due_at=past_due)
        c.portal.call(panel.power._run_zero_lag_recheck, chk_id)

        chk_after = db.get_post_stop_check(chk_id)
        assert chk_after is not None and bool(chk_after["lag_pending"]) is False
        assert chk_after["delta_ccu"] == pytest.approx(0.90, abs=1e-6)
        assert bool(chk_after["ccu_is_estimate"]) is True

        ledger_res = c.get("/api/ledger").json()
        assert ledger_res["month_total_ccu"] is None
        entry = next(e for e in ledger_res["entries"] if e["session"] == "g4-long-recheck")
        assert entry["ccu"] == pytest.approx(0.90, abs=1e-6)
        assert entry["ccu_is_estimate"] is True
        assert entry["source"] == "colab_usage_diff_long_delay_estimate"
        assert entry["note"].startswith("Est:")
        assert "interval too long; external usage may be mixed in" in entry["note"]
        assert entry["id"] in ledger_res["month_total_excluded_ids"]

        raw_row = db._one("SELECT raw FROM ledger WHERE id=?", (entry["id"],))
        raw_obj = json.loads(raw_row["raw"])
        assert raw_obj["lag_long_delay"] is True
        assert float(raw_obj["lag_elapsed_sec"]) > 1800.0

        sj = db.get_shutdown_job(sj_id)
        s3_detail = sj["steps"]["step3_usage_ledger"]["detail"]
        assert "estimated reconciliation" in s3_detail
        assert "interval too long; external usage may be mixed in" in s3_detail
        assert "verified reconciliation" not in s3_detail

        evts = [e for e in db.events(50) if e["kind"] == "zero_lag_ccu_recovered"]
        assert evts
        assert "estimated reconciliation" in evts[0]["text"]
        assert "interval too long; external usage may be mixed in" in evts[0]["text"]
        assert "verified reconciliation" not in evts[0]["text"]


def test_zero_lag_default_900s_31min_next_power_on_keeps_estimate(tmp_path: Path):
    """With default 900s wait, a 31-min gap reconciled before next power-on stays estimated and excluded from totals."""
    app, harness = _build_real_app(tmp_path, balance=200.00)
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        db = panel.db

        now = datetime.now(TZ)
        chk_id, _ = _create_pending_zero_lag_check(
            c,
            panel,
            session_name="g4-long-next-on",
            endpoint="ep-long-2",
            baseline_balance=200.00,
            stopped_dt=now - timedelta(minutes=34),
            completed_dt=now - timedelta(minutes=31),
        )

        # Balance drops by 1.25 CCU, triggering pre-boot reconciliation on next power-on
        harness.balance = 198.75
        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-next-start",
                "max_minutes": 30,
                "watchdog": False,
                "bootstrap_comfy": False,
                "run_approved_tasks": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200
        ms_next = db.get_managed_session("g4-next-start")
        assert ms_next is not None and ms_next["pre_balance_ccu"] == pytest.approx(198.75, abs=1e-6)

        chk_after = db.get_post_stop_check(chk_id)
        assert chk_after is not None and bool(chk_after["lag_pending"]) is False
        assert bool(chk_after["ccu_is_estimate"]) is True

        ledger_res = c.get("/api/ledger").json()
        assert ledger_res["month_total_ccu"] is None
        entry = next(e for e in ledger_res["entries"] if e["session"] == "g4-long-next-on")
        assert entry["ccu"] == pytest.approx(1.25, abs=1e-6)
        assert entry["ccu_is_estimate"] is True
        assert entry["source"] == "colab_usage_diff_long_delay_estimate"
        assert entry["note"].startswith("Est:")
        assert "interval too long; external usage may be mixed in" in entry["note"]

        evts = [e for e in db.events(50) if e["kind"] == "zero_lag_ccu_recovered"]
        assert evts and "estimated reconciliation" in evts[0]["text"] and "verified reconciliation" not in evts[0]["text"]


def test_zero_lag_default_900s_10min_is_measured(tmp_path: Path):
    """With default 900s (1800s threshold), 10-min reconciliation via both recheck and next boot is counted as measured."""
    app, harness = _build_real_app(tmp_path, balance=300.00)
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        db = panel.db

        # Path 1: delayed recheck after 10 minutes
        now1 = datetime.now(TZ)
        chk1, sj1_id = _create_pending_zero_lag_check(
            c,
            panel,
            session_name="g4-10m-recheck",
            endpoint="ep-10m-1",
            baseline_balance=300.00,
            stopped_dt=now1 - timedelta(minutes=13),
            completed_dt=now1 - timedelta(minutes=10),
            with_shutdown_job=True,
        )
        harness.balance = 299.20
        past_due = (datetime.now(TZ) - timedelta(seconds=1)).isoformat(timespec="milliseconds")
        db.update_post_stop_check(chk1, lag_recheck_due_at=past_due)
        c.portal.call(panel.power._run_zero_lag_recheck, chk1)

        ledger_mid = c.get("/api/ledger").json()
        e1 = next(e for e in ledger_mid["entries"] if e["session"] == "g4-10m-recheck")
        assert e1["ccu"] == pytest.approx(0.80, abs=1e-6)
        assert e1["ccu_is_estimate"] is False
        assert e1["source"] == "colab_usage_diff"
        assert ledger_mid["month_total_ccu"] == pytest.approx(0.80, abs=1e-6)
        sj1 = db.get_shutdown_job(sj1_id)
        assert "verified backfill" in sj1["steps"]["step3_usage_ledger"]["detail"]
        evts1 = [e for e in db.events(50) if e["kind"] == "zero_lag_ccu_recovered"]
        assert evts1 and "verified reconciliation" in evts1[0]["text"] and "estimated reconciliation" not in evts1[0]["text"]

        # Path 2: pre-boot check after 10 minutes
        now2 = datetime.now(TZ)
        chk2, _ = _create_pending_zero_lag_check(
            c,
            panel,
            session_name="g4-10m-next-on",
            endpoint="ep-10m-2",
            baseline_balance=299.20,
            stopped_dt=now2 - timedelta(minutes=13),
            completed_dt=now2 - timedelta(minutes=10),
        )
        harness.balance = 298.60
        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-after-10m",
                "max_minutes": 30,
                "watchdog": False,
                "bootstrap_comfy": False,
                "run_approved_tasks": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200
        assert bool(db.get_post_stop_check(chk2)["ccu_is_estimate"]) is False

        ledger_end = c.get("/api/ledger").json()
        e2 = next(e for e in ledger_end["entries"] if e["session"] == "g4-10m-next-on")
        assert e2["ccu"] == pytest.approx(0.60, abs=1e-6)
        assert e2["ccu_is_estimate"] is False
        assert ledger_end["month_total_ccu"] == pytest.approx(1.40, abs=1e-6)


def test_zero_lag_custom_300s_threshold_11min_est_9min_measured(tmp_path: Path):
    """Custom zero_lag_recheck_wait_sec=300 (600s threshold): 11m is estimated, 9m is measured; force_estimate preserves source."""
    app, harness = _build_real_app(
        tmp_path,
        balance=500.00,
        extra_cfg={"zero_lag_recheck_wait_sec": 300.0},
    )
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        db = panel.db

        base_stop = datetime.now(TZ).replace(microsecond=0)

        # 1) 11-min gap (660s > 600s) -> estimated
        chk_11m, _ = _create_pending_zero_lag_check(
            c,
            panel,
            session_name="g4-300s-11m",
            endpoint="ep-300-1",
            baseline_balance=500.00,
            stopped_dt=base_stop - timedelta(seconds=180),
            completed_dt=base_stop,
        )
        res_11 = panel.power.settle_pending_zero_lag_with_balance(
            498.50,
            trigger="test_11min_reconcile",
            only_check_id=chk_11m,
            now_dt=base_stop + timedelta(minutes=11),
        )
        assert len(res_11) == 1
        assert res_11[0]["ccu_is_estimate"] is True
        assert res_11[0]["lag_long_delay"] is True

        ledger1 = c.get("/api/ledger").json()
        e11 = next(e for e in ledger1["entries"] if e["session"] == "g4-300s-11m")
        assert e11["ccu"] == pytest.approx(1.50, abs=1e-6)
        assert e11["ccu_is_estimate"] is True
        assert e11["source"] == "colab_usage_diff_long_delay_estimate"
        assert "interval too long; external usage may be mixed in" in e11["note"]
        assert ledger1["month_total_ccu"] is None

        # 2) 9-min gap (540s <= 600s) -> measured
        harness.balance = 498.50
        chk_9m, _ = _create_pending_zero_lag_check(
            c,
            panel,
            session_name="g4-300s-9m",
            endpoint="ep-300-2",
            baseline_balance=498.50,
            stopped_dt=base_stop - timedelta(seconds=180),
            completed_dt=base_stop,
        )
        res_9 = panel.power.settle_pending_zero_lag_with_balance(
            497.90,
            trigger="test_9min_reconcile",
            only_check_id=chk_9m,
            now_dt=base_stop + timedelta(minutes=9),
        )
        assert len(res_9) == 1
        assert res_9[0]["ccu_is_estimate"] is False
        assert res_9[0]["lag_long_delay"] is False

        ledger2 = c.get("/api/ledger").json()
        e9 = next(e for e in ledger2["entries"] if e["session"] == "g4-300s-9m")
        assert e9["ccu"] == pytest.approx(0.60, abs=1e-6)
        assert e9["ccu_is_estimate"] is False
        assert e9["source"] == "colab_usage_diff"
        assert ledger2["month_total_ccu"] == pytest.approx(0.60, abs=1e-6)

        # 3) force_estimate=True with 11-min gap -> preserves panel_forced_estimate and adds long-gap warning
        harness.balance = 497.90
        chk_force, _ = _create_pending_zero_lag_check(
            c,
            panel,
            session_name="g4-300s-force",
            endpoint="ep-300-3",
            baseline_balance=497.90,
            stopped_dt=base_stop - timedelta(seconds=180),
            completed_dt=base_stop,
            force_estimate=True,
        )
        panel.power.settle_pending_zero_lag_with_balance(
            497.00,
            trigger="test_force_est_long_gap",
            only_check_id=chk_force,
            now_dt=base_stop + timedelta(minutes=11),
        )
        ledger3 = c.get("/api/ledger").json()
        ef = next(e for e in ledger3["entries"] if e["session"] == "g4-300s-force")
        assert ef["ccu_is_estimate"] is True
        assert ef["source"] == "panel_forced_estimate"
        assert "interval too long; external usage may be mixed in" in ef["note"]
        assert ledger3["month_total_ccu"] == pytest.approx(0.60, abs=1e-6)
        assert db.get_post_stop_check(chk_force)["lag_settled_at"] is not None


def test_fix_061_zero_lag_recheck_wait_under_180s_on_time_is_measured(tmp_path: Path):
    """Long-delay threshold starts from initial post-stop check completed_at; on-time recheck with wait<180s counts as measured."""
    assert DEFAULT_ZERO_LAG_RECHECK_WAIT_SEC == 900.0

    app, harness = _build_real_app(
        tmp_path,
        balance=400.00,
        extra_cfg={"zero_lag_recheck_wait_sec": 60.0},
    )
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        assert panel.power._zero_lag_recheck_wait_sec() == 60.0

        t0 = (datetime.now(TZ) - timedelta(minutes=10)).replace(microsecond=0)
        t1 = t0 + timedelta(seconds=183)
        t2 = t1 + timedelta(seconds=60)

        # 1) Stopped at t0, initial zero-delta check completed at t1=t0+183s, on-time recheck at t2=t1+60s -> measured
        chk_on_time, _ = _create_pending_zero_lag_check(
            c,
            panel,
            session_name="g4-061-ontime",
            endpoint="ep-061-1",
            baseline_balance=400.00,
            stopped_dt=t0,
            completed_dt=t1,
        )
        res_on_time = panel.power.settle_pending_zero_lag_with_balance(
            399.15,
            trigger="test_ontime_recheck",
            only_check_id=chk_on_time,
            now_dt=t2,
        )
        assert len(res_on_time) == 1
        assert res_on_time[0]["ccu_is_estimate"] is False
        assert res_on_time[0]["lag_long_delay"] is False

        ledger1 = c.get("/api/ledger").json()
        e_on_time = next(e for e in ledger1["entries"] if e["session"] == "g4-061-ontime")
        assert e_on_time["ccu"] == pytest.approx(0.85, abs=1e-6)
        assert e_on_time["ccu_is_estimate"] is False
        assert e_on_time["source"] == "colab_usage_diff"
        assert ledger1["month_total_ccu"] == pytest.approx(0.85, abs=1e-6)

        # 2) Control: recheck at t1+130s (exceeding 120s threshold) -> estimated
        harness.balance = 399.15
        chk_late, _ = _create_pending_zero_lag_check(
            c,
            panel,
            session_name="g4-061-late",
            endpoint="ep-061-2",
            baseline_balance=399.15,
            stopped_dt=t0,
            completed_dt=t1,
        )
        res_late = panel.power.settle_pending_zero_lag_with_balance(
            398.55,
            trigger="test_late_recheck",
            only_check_id=chk_late,
            now_dt=t1 + timedelta(seconds=130),
        )
        assert len(res_late) == 1
        assert res_late[0]["ccu_is_estimate"] is True
        assert res_late[0]["lag_long_delay"] is True

        ledger2 = c.get("/api/ledger").json()
        e_late = next(e for e in ledger2["entries"] if e["session"] == "g4-061-late")
        assert e_late["ccu"] == pytest.approx(0.60, abs=1e-6)
        assert e_late["ccu_is_estimate"] is True
        assert e_late["source"] == "colab_usage_diff_long_delay_estimate"
        assert e_late["note"].startswith("Est:")
        assert "130s after stop reconciliation" in e_late["note"]
        assert e_late["id"] in ledger2["month_total_excluded_ids"]
        assert ledger2["month_total_ccu"] == pytest.approx(0.85, abs=1e-6)


# ==============================================================================
# 2. /api/ledger Pagination & Backward Compatibility
# ==============================================================================


def test_ledger_pagination_backward_compatible_and_month_total_invariant(tmp_path: Path):
    """Omitting pagination params preserves legacy full list; passing page/page_size sorts newest-first without truncating monthly totals."""
    app, _ = _build_real_app(tmp_path, balance=100.0)
    with TestClient(app, base_url=BASE_URL) as c:
        db = app.state.panel.db
        cur_month = datetime.now(TZ).strftime("%Y-%m")
        prev_month = "2026-01" if cur_month != "2026-01" else "2025-12"

        # Seed 19 entries covering natural numeric IDs (L-1, L-2, L-10), measured, estimated, excluded, null, and prior month
        specs = [
            ("L-1", f"{cur_month}-16", 1.25, False, True),
            ("L-10", f"{cur_month}-16", 2.50, False, True),
            ("L-2", f"{cur_month}-16", 0.75, True, True),
            ("L-11", f"{cur_month}-15", 3.00, False, True),
            ("L-3", f"{cur_month}-15", 4.00, False, False),   # measured but excluded -> other
            ("L-4", f"{cur_month}-14", None, None, True),    # null ccu -> other
            ("L-5", f"{cur_month}-13", 1.10, True, True),    # estimated -> est
            ("L-6", f"{cur_month}-12", 0.50, False, True),
            ("L-7", f"{cur_month}-11", 0.60, False, True),
            ("L-8", f"{cur_month}-10", 0.70, False, True),
            ("L-9", f"{cur_month}-09", 0.80, False, True),
            ("L-12", f"{cur_month}-08", 0.90, False, True),
            ("L-13", f"{cur_month}-07", 1.00, False, True),
            ("L-14", f"{cur_month}-06", 1.10, True, False),  # estimated & excluded -> est
            ("L-15", f"{cur_month}-05", 1.20, False, True),
            ("L-16", f"{cur_month}-04", 1.30, False, True),
            ("L-17", f"{cur_month}-03", 1.40, False, True),
            ("L-18", f"{prev_month}-28", 5.00, False, True), # prior month measured
            ("L-19", f"{prev_month}-27", 2.00, None, True),  # unspecified estimate -> other
        ]
        for eid, dstr, ccu, is_est, cnt in specs:
            db.insert_ledger_entry(
                entry_id=eid,
                date=dstr,
                project="Pagination Test",
                machine="G4",
                session=f"s-{eid}",
                ccu=ccu,
                ccu_is_estimate=bool(is_est) if is_est is not None else False,
                note="test entry",
                source="mock_usage_diff",
                count_in_total=cnt,
            )
            if is_est is None:
                with db._lock:
                    db.conn.execute("UPDATE ledger SET ccu_is_estimate=NULL WHERE id=?", (eid,))
                    db.conn.commit()

        expected_month_total = round(1.25 + 2.50 + 3.00 + 0.50 + 0.60 + 0.70 + 0.80 + 0.90 + 1.00 + 1.20 + 1.30 + 1.40, 4)
        expected_all_measured = round(expected_month_total + 5.00, 4)

        # 1) No pagination params: full list, pagination=None
        full = c.get("/api/ledger").json()
        assert full["pagination"] is None
        assert len(full["entries"]) == 19
        assert full["month_total_ccu"] == pytest.approx(expected_month_total, abs=1e-6)
        assert set(full["month_total_excluded_ids"]) == {"L-2", "L-3", "L-5", "L-14"}

        # 2) Page 1: 8 items, natural descending order (L-10 before L-2 before L-1)
        page1 = c.get("/api/ledger?page=1&page_size=8").json()
        assert len(page1["entries"]) == 8
        assert [e["id"] for e in page1["entries"][:5]] == ["L-10", "L-2", "L-1", "L-11", "L-3"]
        assert page1["month_total_ccu"] == pytest.approx(expected_month_total, abs=1e-6)
        assert set(page1["month_total_excluded_ids"]) == set(full["month_total_excluded_ids"])
        pg1 = page1["pagination"]
        assert pg1 == {
            "page": 1,
            "page_size": 8,
            "total_entries": 19,
            "total_pages": 3,
            "counted_rows": 13,
            "measured_sum_ccu": expected_all_measured,
            "est_rows": 3,
            "other_rows": 3,
        }

        # 3) Pages 2 & 3 cover all 19 rows; month_total_ccu remains invariant
        page2 = c.get("/api/ledger?page=2&page_size=8").json()
        page3 = c.get("/api/ledger?page=3&page_size=8").json()
        assert len(page2["entries"]) == 8
        assert len(page3["entries"]) == 3
        assert page2["month_total_ccu"] == pytest.approx(expected_month_total, abs=1e-6)
        assert page3["month_total_ccu"] == pytest.approx(expected_month_total, abs=1e-6)
        combined_ids = [e["id"] for e in page1["entries"] + page2["entries"] + page3["entries"]]
        assert len(combined_ids) == 19 and len(set(combined_ids)) == 19

        # 4) Boundary validation
        assert c.get("/api/ledger?page=0").status_code == 422
        assert c.get("/api/ledger?page_size=201").status_code == 422


# ==============================================================================
# 3. Mobile Routes, Non-Loopback Host 403 Blocking & run.py 127.0.0.1 Lock
# ==============================================================================


def test_phone_routes_reachable_host_403_and_run_py_loopback(tmp_path: Path):
    """Verify /m routes, non-loopback Host 403 rejection, and app/run.py fixed 127.0.0.1 binding (no --host)."""
    # A. Isolated fake static directory verifies route mapping
    fake_static = tmp_path / "static_phone"
    fake_static.mkdir(parents=True)
    for fname in ("phone_home.html", "phone_approve.html", "phone_review.html"):
        (fake_static / fname).write_text(f"<html><body>{fname}</body></html>", encoding="utf-8")

    app_fake = create_app(
        mode="mock",
        data_dir=str(tmp_path / "d1"),
        seed_path=str(tmp_path / "seed1.json"),
        static_dir=str(fake_static),
        startup_usage=False,
    )
    route_expect = {
        "/m": "phone_home.html",
        "/m/power": "phone_home.html",
        "/m/approve": "phone_approve.html",
        "/m/tasks/task-demo-1/approve": "phone_approve.html",
        "/m/review": "phone_review.html",
        "/m/tasks/task-demo-1/review": "phone_review.html",
    }
    with TestClient(app_fake, base_url=BASE_URL) as c:
        for path, expected_fname in route_expect.items():
            r = c.get(path)
            assert r.status_code == 200, f"{path} returned {r.status_code}"
            assert expected_fname in r.text

        # Loopback hosts allowed
        for ok_base in ("http://127.0.0.1:8710", "http://localhost:8710", "http://[::1]:8710"):
            with TestClient(app_fake, base_url=ok_base) as c_ok:
                assert c_ok.get("/m").status_code == 200

        # Non-loopback hosts rejected with 403
        for bad_base in ("http://evil.host.local:8710", "http://192.168.1.50:8710"):
            with TestClient(app_fake, base_url=bad_base) as c_bad:
                for path in list(route_expect.keys()) + ["/api/ledger?page=1&page_size=8"]:
                    r_bad = c_bad.get(path)
                    assert r_bad.status_code == 403, f"Non-loopback {bad_base}{path} must be blocked with 403"
                    assert r_bad.json().get("reason") == "invalid_host"

    # B. Verify real app/panel/static mobile routes (200 when present, 503 if absent, never 404)
    real_static = Path(APP_DIR) / "panel" / "static"
    app_real_static = create_app(
        mode="mock",
        data_dir=str(tmp_path / "d2"),
        seed_path=str(tmp_path / "seed2.json"),
        static_dir=str(real_static),
        startup_usage=False,
    )
    with TestClient(app_real_static, base_url=BASE_URL) as c_real:
        for path, expected_fname in route_expect.items():
            r = c_real.get(path)
            expected_code = 200 if (real_static / expected_fname).is_file() else 503
            assert r.status_code == expected_code

    # C. Verify app/run.py exposes no --host flag and binds strictly to host="127.0.0.1"
    run_py = Path(APP_DIR) / "run.py"
    run_src = run_py.read_text(encoding="utf-8")
    tree = ast.parse(run_src, filename=str(run_py))
    uvicorn_hosts: list[str] = []
    cli_flags: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute) and fn.attr == "run":
                for kw in node.keywords:
                    if kw.arg == "host" and isinstance(kw.value, ast.Constant):
                        uvicorn_hosts.append(str(kw.value.value))
            elif isinstance(fn, ast.Attribute) and fn.attr == "add_argument":
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        cli_flags.append(arg.value)
    assert "--host" not in cli_flags
    assert uvicorn_hosts == ["127.0.0.1"]

    help_proc = subprocess.run(
        [sys.executable, str(run_py), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    assert help_proc.returncode == 0
    assert "--host" not in help_proc.stdout + help_proc.stderr


# ==============================================================================
# 4. Static Compliance Checks
# ==============================================================================


def test_phone_and_panel_static_compliance():
    """Verify app/panel has no UTF-8 BOM, no hardcoded colors in HTML/JS, unchecked run_approved, and empty ccu_cap defaults."""
    panel_root = Path(APP_DIR) / "panel"
    static_root = panel_root / "static"

    # 1) No UTF-8 BOM on .py/.html/.js/.css
    bom_hits: list[str] = []
    for p in sorted(panel_root.rglob("*")):
        if p.is_file() and p.suffix.lower() in (".py", ".html", ".js", ".css"):
            if p.read_bytes().startswith(b"\xef\xbb\xbf"):
                bom_hits.append(str(p.relative_to(PROJECT_DIR)))
    assert bom_hits == [], f"Found UTF-8 BOM files: {bom_hits}"

    # 2) No hardcoded color literals (#xxx, rgb(), hsl()) in .html/.js
    hex_color_re = re.compile(
        r"(?<![&0-9a-zA-Z_])#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})(?![0-9a-zA-Z_-])"
    )
    fn_color_re = re.compile(r"\b(?:rgba?|hsla?)\s*\(", re.IGNORECASE)
    color_hits: list[str] = []
    for p in sorted(panel_root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in (".html", ".js"):
            continue
        text = p.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            if hex_color_re.search(line) or fn_color_re.search(line):
                color_hits.append(f"{p.relative_to(PROJECT_DIR)}:{lineno}: {line.strip()}")
    assert color_hits == [], f"Found hardcoded color literals: {color_hits}"

    # 3) No default checked run_approved_tasks (backend default + frontend html/js)
    assert DEFAULT_POWER_OPTIONS.get("run_approved_tasks") is False
    input_tag_re = re.compile(r"<input\b[^>]*>", re.IGNORECASE)
    checked_attr_re = re.compile(r"\bchecked\b", re.IGNORECASE)
    value_attr_re = re.compile(r'\bvalue\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', re.IGNORECASE)

    for p in sorted(static_root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in (".html", ".js"):
            continue
        rel = str(p.relative_to(PROJECT_DIR))
        text = p.read_text(encoding="utf-8")

        if p.suffix.lower() == ".html":
            for tag in input_tag_re.findall(text):
                low_tag = tag.lower()
                # run_approved / po-run checkbox must not default to checked
                if "po-run" in low_tag or "run_approved" in low_tag or "run-approved" in low_tag:
                    assert not checked_attr_re.search(tag), f"{rel} has default checked run_approved: {tag}"
                # Approval / rerun ccu_cap inputs must default to empty value
                if any(tok in low_tag for tok in ("ccu-cap", "ccu_cap", "ap-ccu-cap", "pa-cap", "pr-rr-cap")):
                    m_val = value_attr_re.search(tag)
                    if m_val:
                        val = (m_val.group(1) if m_val.group(1) is not None else m_val.group(2)) or ""
                        assert val.strip() == "", f"{rel} has non-empty default ccu_cap value: {tag}"
        else:
            # JS must not default run_approved_tasks to true or pre-check #po-run
            assert not re.search(r"run_approved_tasks\s*:\s*true\b", text, re.IGNORECASE), (
                f"{rel} defaults run_approved_tasks to true"
            )
            assert not re.search(r"po-run['\"]?\)\.checked\s*=\s*true\b", text, re.IGNORECASE), (
                f"{rel} defaults po-run checked=true"
            )
