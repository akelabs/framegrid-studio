"""Task engine edge-case guardrails and process isolation tests (0-CCU)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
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

from panel import tasks as tasks_mod  # noqa: E402
from panel.config import resolve_h3_dir  # noqa: E402
from panel.db import DB  # noqa: E402
from panel.main import create_app  # noqa: E402
from panel.tasks import TaskManager  # noqa: E402
from tests.test_power import BASE_URL, FakeColabHarness, PANEL_HEADERS, _write_cfg  # noqa: E402
from tests.test_qc_prereq import _build_local_app, _create_ready_task  # noqa: E402
from tests.test_takeover import (  # noqa: E402
    _build_minimal_project,
    _locate_pipeline_files,
    _read_calls,
    _run_orchestrator,
    _setup_fake_colab_harness,
    _sha256_canonical_json,
)


def _write_fake_proc_entry(
    proc_root: Path,
    pid: int,
    *,
    comm: str = "python3",
    state: str = "S",
    starttime_ticks: int = 1000,
    cmdline_args: list[str] | None = None,
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    fields_after_state = ["1"] * 18 + [str(starttime_ticks)] + ["0"] * 5
    (pdir / "stat").write_text(
        f"{pid} ({comm}) {state} " + " ".join(fields_after_state) + "\n",
        encoding="utf-8",
    )
    if cmdline_args:
        (pdir / "cmdline").write_bytes(b"\x00".join(a.encode("utf-8") for a in cmdline_args) + b"\x00")
    else:
        (pdir / "cmdline").write_bytes(b"")


def _wait_proc_cmdline_ready(pid: int, timeout: float = 2.0) -> None:
    """Wait on POSIX /proc for a newly spawned child process to populate cmdline after execve."""
    if not Path("/proc").is_dir():
        return
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if proc_cmdline.read_bytes().strip(b"\x00 "):
                return
        except OSError:
            return
        time.sleep(0.01)


# ==============================================================================
# PID identity verification, cross-platform safe kill, and POSIX session isolation
# ==============================================================================


def test_pid_identity_guards_against_innocent_and_reused_process(tmp_path: Path) -> None:
    """Non-orchestrator processes, self PID, zombies, and older reused PIDs must never be killed."""
    assert TaskManager._inspect_pid_identity(0)[0] is False
    assert TaskManager._inspect_pid_identity(-5)[0] is False
    assert TaskManager._inspect_pid_identity(os.getpid())[0] is False

    innocent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    matching_start = round(time.time(), 3)
    popen_extra: dict[str, Any] = {"start_new_session": True} if os.name != "nt" else {}
    matching = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "orchestrate_g4.py"],
        **popen_extra,
    )
    try:
        _wait_proc_cmdline_ready(innocent.pid)
        _wait_proc_cmdline_ready(matching.pid)

        # Unrelated process: fails identity check, _kill_pid_tree skips it, process stays alive
        ok_inn, reason_inn = TaskManager._inspect_pid_identity(innocent.pid)
        assert ok_inn is False
        assert "cmdline_mismatch" in reason_inn or "pid_not_found" in reason_inn
        assert TaskManager._kill_pid_tree(innocent.pid) is False
        assert innocent.poll() is None

        # Matching cmdline whose expected_started_epoch is far newer -> flagged as reused PID and skipped
        ok_reused, reason_reused = TaskManager._inspect_pid_identity(
            matching.pid,
            expected_started_epoch=matching_start + 120.0,
        )
        assert ok_reused is False
        assert "pid_reused_older_start" in reason_reused
        assert TaskManager._kill_pid_tree(matching.pid, expected_started_epoch=matching_start + 120.0) is False
        assert matching.poll() is None

        # recover_on_startup encountering a stale DB PID pointing to an innocent process releases lock without killing it
        data_dir = tmp_path / "data"
        harness = FakeColabHarness(tmp_path, balance=200.0)
        _write_cfg(
            data_dir,
            {
                "colab_exe": str(harness.colab_exe),
                "h3_dir": str(harness.h3_dir),
                "host_alias": "TestHost",
                "dev_overrides": True,
                "post_stop_usage_wait_sec": 0.02,
                "stop_verify_interval_sec": 0.01,
            },
        )
        db = DB(str(data_dir / "panel.db"))
        mgr = TaskManager(
            db,
            None,
            panel_config={"h3_dir": str(harness.h3_dir)},
            data_dir=data_dir,
            repo_root=REPO_ROOT,
            h3_dir=harness.h3_dir,
            runner_mode="mock",
        )
        task, _, _ = _create_ready_task(mgr, tmp_path / "t_inn", title="Innocent PID Protection Test")
        db.update_task(task["id"], status="running")
        db.create_task_run(
            {
                "id": "RUN-INNOCENT-PID",
                "task_id": task["id"],
                "mode": "real",
                "status": "running",
                "phase": "running",
                "session_name": "sess-inn",
                "is_takeover": 0,
                "data_json": {"pid": innocent.pid, "proc_started_epoch": matching_start},
            }
        )
        db.conn.close()

        app = create_app(
            mode="real",
            adapter=harness.make_adapter(tmp_path),
            data_dir=str(data_dir),
            seed_path=str(tmp_path / "seed.json"),
            static_dir=str(APP_DIR / "panel" / "static"),
            startup_usage=False,
        )
        with TestClient(app, base_url=BASE_URL):
            detail = app.state.panel.tasks.get_task_detail(task["id"])["task"]
            assert detail["status"] == "interrupted"
            assert innocent.poll() is None

        # Genuine matching orchestrate_g4.py process passes identity check and is terminated cleanly
        ok_match, reason_match = TaskManager._inspect_pid_identity(
            matching.pid,
            expected_started_epoch=matching_start,
        )
        assert ok_match is True, reason_match
        assert TaskManager._kill_pid_tree(matching.pid, expected_started_epoch=matching_start) is True
        assert matching.wait(timeout=5) is not None
    finally:
        for p in (innocent, matching):
            if p.poll() is None:
                p.kill()
                p.wait(timeout=3)


def test_posix_proc_inspection_and_kill_pgid_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """POSIX /proc check identifies zombies, mismatched commands, and PID reuse; _kill_pid_tree never kills shared pgid."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    (proc_root / "stat").write_text("cpu 0 0 0 0\nbtime 1700000000\n", encoding="utf-8")

    # 1) Zombie process (including comm with spaces and parentheses)
    _write_fake_proc_entry(
        proc_root,
        4011,
        comm="python (wd)",
        state="Z",
        starttime_ticks=5000,
        cmdline_args=["python3", "/h3/orchestrate_g4.py"],
    )
    # 2) Unrelated live process
    _write_fake_proc_entry(
        proc_root,
        4012,
        comm="pytest",
        state="R",
        starttime_ticks=5000,
        cmdline_args=["pytest", "-v"],
    )
    # 3) Matching command started before expected - 5.0 (1700000000 + 100 = 1700000100 < 1700000200 - 5)
    _write_fake_proc_entry(
        proc_root,
        4013,
        comm="python3",
        state="S",
        starttime_ticks=10000,  # 100s after btime at 100 Hz
        cmdline_args=["python3", "/h3/orchestrate_g4.py", "--shots", "S1"],
    )
    # 4) Valid matching process (1700000000 + 210 = 1700000210 >= 1700000200 - 5)
    _write_fake_proc_entry(
        proc_root,
        4014,
        comm="python3",
        state="S",
        starttime_ticks=21000,
        cmdline_args=["python3", "/h3/orchestrate_g4.py", "--shots", "S1"],
    )

    monkeypatch.setattr(tasks_mod, "_PROC_ROOT", proc_root)
    monkeypatch.setattr(tasks_mod, "_is_posix", lambda: True)
    monkeypatch.setattr(tasks_mod.os, "sysconf", lambda _name: 100, raising=False)

    ok_z, r_z = TaskManager._inspect_pid_identity(4011)
    assert ok_z is False and r_z == "zombie_process"

    ok_o, r_o = TaskManager._inspect_pid_identity(4012)
    assert ok_o is False and "cmdline_mismatch" in r_o

    ok_r, r_r = TaskManager._inspect_pid_identity(4013, expected_started_epoch=1700000200.0)
    assert ok_r is False and "pid_reused_older_start" in r_r

    ok_g, r_g = TaskManager._inspect_pid_identity(4014, expected_started_epoch=1700000200.0)
    assert ok_g is True, r_g

    # Verify POSIX process-group guard inside _kill_pid_tree
    expected_sigkill = getattr(signal, "SIGKILL", 9)
    killpg_calls: list[tuple[int, int]] = []
    kill_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(tasks_mod.os, "getpgrp", lambda: 9000, raising=False)
    monkeypatch.setattr(tasks_mod.os, "killpg", lambda pg, sig: killpg_calls.append((pg, sig)), raising=False)
    monkeypatch.setattr(tasks_mod.os, "kill", lambda pid, sig: kill_calls.append((pid, sig)), raising=False)

    # Case A: child shares process group with test runner (pgid == self_pgrp == 9000 != pid) -> only os.kill(pid)
    monkeypatch.setattr(tasks_mod.os, "getpgid", lambda _pid: 9000, raising=False)
    assert TaskManager._kill_pid_tree(4014, expected_started_epoch=1700000200.0) is True
    assert killpg_calls == []
    assert kill_calls == [(4014, expected_sigkill)]

    # Case B: child has its own isolated session (pgid == pid != self_pgrp) -> killpg on that isolated group only
    kill_calls.clear()
    monkeypatch.setattr(tasks_mod.os, "getpgid", lambda pid: pid, raising=False)
    assert TaskManager._kill_pid_tree(4014, expected_started_epoch=1700000200.0) is True
    assert killpg_calls == [(4014, expected_sigkill)]
    assert kill_calls == []


def test_posix_proc_cmdline_empty_retries_before_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient empty /proc cmdline (fork->execve window) retries twice and stops early if zombie."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    (proc_root / "stat").write_text("cpu 0 0 0 0\nbtime 1700000000\n", encoding="utf-8")

    monkeypatch.setattr(tasks_mod, "_PROC_ROOT", proc_root)
    monkeypatch.setattr(tasks_mod, "_is_posix", lambda: True)
    monkeypatch.setattr(tasks_mod.os, "sysconf", lambda _name: 100, raising=False)

    # 1) Empty cmdline initially, populated after 1st sleep -> retry succeeds
    _write_fake_proc_entry(proc_root, 5001, comm="python3", state="S", starttime_ticks=21000, cmdline_args=[])
    sleeps: list[float] = []

    def _sleep_populate(sec: float) -> None:
        sleeps.append(sec)
        _write_fake_proc_entry(
            proc_root,
            5001,
            comm="python3",
            state="S",
            starttime_ticks=21000,
            cmdline_args=["python3", "/h3/orchestrate_g4.py", "--shots", "S1"],
        )

    monkeypatch.setattr(tasks_mod.time, "sleep", _sleep_populate)
    ok1, reason1 = TaskManager._inspect_pid_identity(5001, expected_started_epoch=1700000200.0)
    assert ok1 is True, reason1
    assert sleeps == [0.03]

    # 2) Persistently empty cmdline on live non-zombie -> returns cmdline_mismatch: after 2 retries
    _write_fake_proc_entry(proc_root, 5002, comm="kthread", state="S", starttime_ticks=21000, cmdline_args=[])
    sleeps.clear()
    monkeypatch.setattr(tasks_mod.time, "sleep", lambda sec: sleeps.append(sec))
    ok2, reason2 = TaskManager._inspect_pid_identity(5002)
    assert ok2 is False
    assert reason2 == "cmdline_mismatch:"
    assert sleeps == [0.03, 0.03]

    # 3) Empty cmdline turns into zombie 'Z' during retry -> immediately rejected as zombie_process
    _write_fake_proc_entry(proc_root, 5003, comm="python3", state="S", starttime_ticks=21000, cmdline_args=[])
    sleeps.clear()

    def _sleep_become_zombie(sec: float) -> None:
        sleeps.append(sec)
        _write_fake_proc_entry(proc_root, 5003, comm="python3", state="Z", starttime_ticks=21000, cmdline_args=[])

    monkeypatch.setattr(tasks_mod.time, "sleep", _sleep_become_zombie)
    ok3, reason3 = TaskManager._inspect_pid_identity(5003)
    assert ok3 is False
    assert reason3 == "zombie_process"
    assert sleeps == [0.03]


def test_execute_real_run_passes_start_new_session_on_posix_and_records_proc_meta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POSIX spawns pass start_new_session=True, degrading safely for strict factories while recording process metadata."""
    harness = FakeColabHarness(tmp_path, balance=100.0)
    app, _data_dir, _adapter = _build_local_app(tmp_path, harness)

    with TestClient(app, base_url=BASE_URL):
        panel = app.state.panel
        panel.tasks._runner_mode = "real"
        panel.tasks._post_stop_wait_sec = 0.02
        panel.tasks._verify_interval_sec = 0.01

        monkeypatch.setattr(tasks_mod, "_is_posix", lambda: True)

        # 1) Factory accepting **kwargs receives start_new_session=True
        seen_kwargs: list[dict[str, Any]] = []

        class _KwProc:
            def __init__(self, cmd: list[str], **kwargs: Any) -> None:
                seen_kwargs.append(kwargs)
                self.pid = 55001
                sess = cmd[cmd.index("--session-name") + 1]
                self.stdout = iter(
                    [
                        f"Creating G4 Colab session [{sess}] ...\n",
                        "Bootstrap READY in 0.2s\n",
                        "[ORCH] QC [S1_s1001]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n",
                    ]
                )

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            def wait(self, timeout: float | None = None) -> int:
                return 0

        panel.tasks._popen_factory = _KwProc
        t1, _, _ = _create_ready_task(panel.tasks, tmp_path / "t_kw", title="POSIX Session Isolation")
        panel.tasks.start_run(t1["id"], wait=True)
        assert seen_kwargs and seen_kwargs[0].get("start_new_session") is True

        run1 = panel.db.list_task_runs(t1["id"])[0]
        djson = json.loads(run1["data_json"]) if isinstance(run1["data_json"], str) else run1["data_json"]
        assert djson["pid"] == 55001
        assert djson["script"] == "orchestrate_g4.py"
        assert isinstance(djson["proc_started_epoch"], (int, float))

        # 2) Restricted factory without start_new_session parameter still succeeds cleanly
        def _strict_factory(
            cmd: list[str],
            cwd: str | None = None,
            env: dict[str, str] | None = None,
            stdout: Any = None,
            stderr: Any = None,
            text: bool = False,
            encoding: str | None = None,
            errors: str | None = None,
            bufsize: int = -1,
        ) -> _KwProc:
            _ = (cwd, env, stdout, stderr, text, encoding, errors, bufsize)
            return _KwProc(cmd)

        panel.tasks._popen_factory = _strict_factory
        t2, _, _ = _create_ready_task(panel.tasks, tmp_path / "t_strict", title="Strict Factory Compat")
        panel.tasks.start_run(t2["id"], wait=True)
        assert panel.tasks.get_task_detail(t2["id"])["task"]["status"] == "completed"


# ==============================================================================
# Canonical JSON hashing across CRLF and LF line endings
# ==============================================================================


def test_canonical_json_hash_invariant_across_crlf_and_lf(tmp_path: Path) -> None:
    obj = {"project_id": "demo", "shots": [{"shot_id": "S1", "frames": 73, "prompt": "Sample dialogue line"}]}
    lf_path = tmp_path / "lf_workflow.json"
    crlf_path = tmp_path / "crlf_workflow.json"

    lf_bytes = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    crlf_bytes = lf_bytes.replace(b"\n", b"\r\n")
    lf_path.write_bytes(lf_bytes)
    crlf_path.write_bytes(crlf_bytes)

    assert lf_bytes != crlf_bytes
    assert _sha256_canonical_json(lf_path) == _sha256_canonical_json(crlf_path)


# ==============================================================================
# Remote orchestrator watchdog preflight zombie and stale-heartbeat rejection
# ==============================================================================


def test_orchestrate_preflight_remote_script_rejects_zombie_and_empty_cmdline(tmp_path: Path) -> None:
    """Execute embedded remote preflight script: reject empty cmdline, zombie 'Z', wrong command, and compute heartbeat age."""
    orch = _locate_pipeline_files()["orchestrate"]
    if not orch.is_file():
        pytest.skip(f"Optional remote orchestrator script not bundled in standalone checkout: {orch}")
    src_text = orch.read_text(encoding="utf-8")

    # Extract embedded preflight_py template and run it locally against synthetic /proc trees
    m = re.search(
        r'preflight_py = os\.path\.join\(self\.log_dir, f"remote_00_takeover_preflight_\{self\.batch_name\}\.py"\)\s+'
        r'with open\(preflight_py, "w", encoding="utf-8", newline="\\n"\) as f:\s+'
        r'f\.write\(\s+"""(.*?)"""\s+\)',
        src_text,
        re.DOTALL,
    )
    assert m is not None, "Could not extract embedded remote preflight script from orchestrate_g4.py"
    remote_tpl = m.group(1).replace("\\\\x00", "\\x00")
    assert "or not cmd_raw.strip()" not in remote_tpl
    assert "heartbeat_age_sec" in remote_tpl

    def _run_preflight_probe(case_dir: Path, setup_fn: Any) -> dict[str, Any]:
        proc_dir = case_dir / "proc"
        proc_dir.mkdir(parents=True, exist_ok=True)
        hb_file = case_dir / "hb.txt"
        wd_pid_file = case_dir / "wd.pid"
        run_pid_file = case_dir / "run.pid"
        setup_fn(proc_dir, hb_file, wd_pid_file)

        # Remap remote paths to temp test directory without touching host paths
        proc_posix = proc_dir.as_posix()
        patched = (
            remote_tpl
            .replace('"/tmp/h3_watchdog_heartbeat.txt"', repr(str(hb_file)))
            .replace('"/tmp/h3_watchdog.pid"', repr(str(wd_pid_file)))
            .replace('"/tmp/h3_run.pid"', repr(str(run_pid_file)))
            .replace('"/tmp/h3_runner_bg.pid"', repr(str(case_dir / "missing_bg.pid")))
            .replace('"/tmp/h3_runner.pid"', repr(str(case_dir / "missing_r.pid")))
            .replace('"/proc"', repr(proc_posix))
            .replace('f"/proc/', f'f"{proc_posix}/')
            .replace("http://127.0.0.1:8188/queue", "http://127.0.0.1:1/queue")
        )
        probe_py = case_dir / "probe_preflight.py"
        probe_py.write_text(patched, encoding="utf-8")
        res = subprocess.run(
            [sys.executable, str(probe_py)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=True,
        )
        for line in res.stdout.splitlines():
            if line.startswith("TAKEOVER_PREFLIGHT_JSON:"):
                return json.loads(line[len("TAKEOVER_PREFLIGHT_JSON:") :])
        raise AssertionError(f"missing TAKEOVER_PREFLIGHT_JSON in: {res.stdout}")

    # Scenario 1: Zombie process ('Z') with empty cmdline -> rejected
    def _case_zombie(proc_dir: Path, hb_file: Path, wd_pid_file: Path) -> None:
        hb_file.write_text(str(time.time()), encoding="utf-8")
        wd_pid_file.write_text("2001", encoding="utf-8")
        _write_fake_proc_entry(proc_dir, 2001, comm="python3", state="Z", cmdline_args=[])

    out_zombie = _run_preflight_probe(tmp_path / "case_zombie", _case_zombie)
    assert out_zombie["watchdog_running"] is False
    assert out_zombie["watchdog_pids"] == []
    assert out_zombie["watchdog_zombie_pids"] == [2001]

    # Scenario 2: PID file points to non-watchdog or empty-cmdline live process -> rejected
    def _case_wrong_cmd(proc_dir: Path, hb_file: Path, wd_pid_file: Path) -> None:
        hb_file.write_text(str(time.time()), encoding="utf-8")
        wd_pid_file.write_text("2002", encoding="utf-8")
        _write_fake_proc_entry(proc_dir, 2002, comm="sleep", state="S", cmdline_args=["sleep", "60"])
        _write_fake_proc_entry(proc_dir, 2003, comm="empty", state="S", cmdline_args=[])

    out_wrong = _run_preflight_probe(tmp_path / "case_wrong", _case_wrong_cmd)
    assert out_wrong["watchdog_running"] is False
    assert out_wrong["watchdog_pids"] == []
    assert len(out_wrong["watchdog_invalid_cmds"]) == 1

    # Scenario 3: Healthy watchdog + 20s-old heartbeat -> accepted with heartbeat_age_sec computed
    def _case_healthy(proc_dir: Path, hb_file: Path, wd_pid_file: Path) -> None:
        now_ts = time.time()
        hb_file.write_text(str(now_ts - 20.0), encoding="utf-8")
        os.utime(hb_file, (now_ts - 20.0, now_ts - 20.0))
        wd_pid_file.write_text("2004", encoding="utf-8")
        _write_fake_proc_entry(
            proc_dir,
            2004,
            comm="python3",
            state="S",
            cmdline_args=["python3", "/content/g4_bootstrap_and_comfy.py", "--mode", "watchdog"],
        )

    out_ok = _run_preflight_probe(tmp_path / "case_ok", _case_healthy)
    assert out_ok["watchdog_running"] is True
    assert out_ok["watchdog_pids"] == [2004]
    assert 15.0 <= float(out_ok["heartbeat_age_sec"]) <= 60.0


@pytest.mark.parametrize(
    "case_name, extra_preflight_fields",
    [
        ("heartbeat_stale_over_600s", {"heartbeat_age_sec": 605.0}),
        ("watchdog_zombie_detected", {"watchdog_running": False, "watchdog_pids": [], "watchdog_zombie_pids": [303]}),
        ("watchdog_cmdline_invalid", {"watchdog_running": True, "watchdog_pids": [], "watchdog_invalid_cmds": [{"pid": 304, "cmd": "sleep 99"}]}),
    ],
)
def test_orchestrate_host_preflight_rejects_stale_heartbeat_and_unhealthy_watchdog(
    tmp_path: Path,
    case_name: str,
    extra_preflight_fields: dict[str, Any],
) -> None:
    """Host-side takeover preflight rejects stale heartbeats (>600s), zombie watchdogs, and invalid commands."""
    paths = _locate_pipeline_files()
    orch = paths["orchestrate"]
    if not orch.is_file():
        pytest.skip(f"Optional remote orchestrator script not bundled in standalone checkout: {orch}")
    proj_dir, cfg_path = _build_minimal_project(tmp_path, paths["skyline_cfg"], paths["h3_dir"])
    harness = _setup_fake_colab_harness(
        tmp_path,
        {"initial_sessions": {"g4-managed-01": {"endpoint": "ep1", "hardware": "G4"}}},
    )

    # Extend FakeColab exec stub to inject specified extra preflight fields
    fake_py = harness["harness_dir"] / "fake_colab.py"
    orig_txt = fake_py.read_text(encoding="utf-8")
    inject = json.dumps(extra_preflight_fields, ensure_ascii=False)
    patched_txt = orig_txt.replace(
        '"comfy_error": st["comfy_error"],\n        }',
        f'"comfy_error": st["comfy_error"],\n        }}\n        payload.update({inject})',
    )
    assert patched_txt != orig_txt
    fake_py.write_text(patched_txt, encoding="utf-8")

    sessions_cfg = tmp_path / "sessions.json"
    sessions_cfg.write_text(json.dumps({"g4-managed-01": {"endpoint": "ep1"}}), encoding="utf-8")

    res = _run_orchestrator(
        orch,
        harness,
        [
            "--config", str(cfg_path),
            "--shots", "S6",
            "--batch-name", f"edge_{case_name}",
            "--reuse-session", "g4-managed-01",
            "--sessions-config", str(sessions_cfg),
        ],
        cwd=proj_dir,
    )
    assert res.returncode != 0, f"{case_name} expected takeover rejection but exited 0:\n{res.stdout}"
    actions = [c["action"] for c in _read_calls(harness["calls_log"])]
    assert "new" not in actions
    assert "stop" not in actions
    assert "start_bootstrap" not in actions
    assert "start_runner" not in actions


# ==============================================================================
# Idle-notice propagation on skipped auto-trigger + static hygiene checks
# ==============================================================================


def test_idle_notice_propagates_from_power_to_tasks_and_clears_on_stop(tmp_path: Path) -> None:
    """When run_approved_tasks skips queued tasks, tasks API and keepalive summary propagate auto_trigger_skipped and idle_notice."""
    harness = FakeColabHarness(tmp_path, balance=300.0)
    app, _data_dir, _adapter = _build_local_app(tmp_path, harness)

    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        panel.tasks._post_stop_wait_sec = 0.02
        panel.tasks._verify_interval_sec = 0.01

        # Create an approved task (max_minutes=20 satisfies 30-6=24 >= 20 boot gate), then simulate skip via callback returning []
        _create_ready_task(panel.tasks, tmp_path / "t_long", title="Skipped Task Candidate", max_minutes=20)
        panel.power.set_run_approved_tasks_callback(lambda _s, **_kw: [])

        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-idle-check",
                "watchdog": True,
                "bootstrap_comfy": True,
                "max_minutes": 30,
                "run_approved_tasks": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200, r_on.text

        pwr_state = c.get("/api/power/state").json()
        assert pwr_state["takeover"]["auto_trigger_skipped"] is True
        assert pwr_state["takeover"]["idle_notice"]

        keepalive = panel.tasks._get_machine_keepalive_info("g4-idle-check")
        assert keepalive is not None
        assert keepalive["auto_trigger_skipped"] is True
        assert keepalive["idle_notice"] == pwr_state["takeover"]["idle_notice"]

        tasks_res = c.get("/api/tasks").json()
        assert tasks_res["machine_keepalive"]["auto_trigger_skipped"] is True
        assert tasks_res["machine_keepalive"]["idle_notice"] == pwr_state["takeover"]["idle_notice"]

        summary = panel.tasks.tasks_summary_payload()
        assert summary["machine_keepalive"]["auto_trigger_skipped"] is True

        # Stopping clears machine_keepalive and idle_notice
        r_stop = c.post("/api/sessions/g4-idle-check/stop", json={"wait": True}, headers=PANEL_HEADERS)
        assert r_stop.status_code == 200
        tasks_after = c.get("/api/tasks").json()
        assert tasks_after["machine_keepalive"] is None


def test_task_proc_files_have_no_utf8_bom_and_no_hardcoded_colors() -> None:
    """Verify task engine and frontend files contain zero UTF-8 BOMs and zero hardcoded colors in tasks.html / tasks.js."""
    files = [
        REPO_ROOT / "app" / "panel" / "tasks.py",
        REPO_ROOT / "app" / "panel" / "static" / "tasks.html",
        REPO_ROOT / "app" / "panel" / "static" / "js" / "tasks.js",
        REPO_ROOT / "app" / "tests" / "test_qc_prereq.py",
        REPO_ROOT / "app" / "tests" / "test_takeover.py",
        Path(__file__),
    ]
    orch_path = Path(resolve_h3_dir(project_dir=str(REPO_ROOT))) / "orchestrate_g4.py"
    if orch_path.is_file():
        files.append(orch_path)
    for fp in files:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in: {fp}"

    color_re = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\s*\(|hsla?\s*\(", re.IGNORECASE)
    for fp in (
        REPO_ROOT / "app" / "panel" / "static" / "tasks.html",
        REPO_ROOT / "app" / "panel" / "static" / "js" / "tasks.js",
    ):
        txt = fp.read_text(encoding="utf-8")
        assert color_re.search(txt) is None, f"Hardcoded color literal found in: {fp}"
