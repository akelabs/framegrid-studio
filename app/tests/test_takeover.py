"""Takeover mode and remote pipeline regression tests (0-CCU local checks + FakeColab subprocess harness)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from panel.config import resolve_h3_dir, resolve_media_bin, resolve_sample_demo_config  # noqa: E402


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _sha256_canonical_json(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _locate_pipeline_files() -> dict[str, Path]:
    """Locate optional remote orchestration scripts and sample workflow configs without hardcoded paths."""
    h3_dir = Path(resolve_h3_dir()).resolve()
    orch_path = h3_dir / "orchestrate_g4.py"
    runner_path = h3_dir / "run_video_pipeline.py"
    skyline_cfg = h3_dir / "neon_skyline_config.json"
    demo_cfg = Path(resolve_sample_demo_config()).resolve()

    return {
        "h3_dir": h3_dir,
        "orchestrate": orch_path,
        "runner": runner_path,
        "skyline_cfg": skyline_cfg,
        "demo_cfg": demo_cfg,
    }


def _build_minimal_project(tmp_path: Path, src_cfg_path: Path, src_h3_dir: Path) -> tuple[Path, Path]:
    """Build a minimal isolated single-shot (S6) project copy in tmp_path without touching the workspace."""
    proj_dir = tmp_path / "proj"
    assets_dir = proj_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    for fn in ("g4_bootstrap_and_comfy.py", "run_video_pipeline.py"):
        src = src_h3_dir / fn
        if src.is_file():
            (proj_dir / fn).write_bytes(src.read_bytes())

    if src_cfg_path.is_file():
        cfg = json.loads(src_cfg_path.read_text(encoding="utf-8-sig"))
        cfg["shots"] = [s for s in cfg.get("shots", []) if s.get("shot_id") == "S6"]
        if cfg["shots"]:
            cfg["shots"][0]["ref_audios"] = []
    else:
        cfg = {
            "project_id": "takeover-minimal-s6",
            "title": "Minimal Single-Shot S6 Project",
            "pipeline_mode": "dialogue_1p_photorealistic_ref2va",
            "generation_defaults": {"width": 768, "height": 1344, "fps": 24, "steps": 12},
            "input_assets": {"images": {}, "voice_seeds": {}},
            "shots": [
                {
                    "shot_id": "S6",
                    "frames": 73,
                    "seeds": [2026010101],
                    "ref_images": [],
                    "ref_audios": [],
                    "prompt": "Shot framing: MS. <d>[English]Go now.</d>",
                }
            ],
        }
    cfg_path = proj_dir / "test_project_config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return proj_dir, cfg_path


def _create_dummy_shot_tar(tar_path: Path, shot_run_id: str = "S6_2026010101", frames: int = 5) -> None:
    """Create a valid S6 output tar.gz archive (5 frames 1080x1920 metadata; real MP4 when ffmpeg is installed)."""
    work_dir = tar_path.parent / f"_tar_src_{shot_run_id}"
    shot_dir = work_dir / shot_run_id
    shot_dir.mkdir(parents=True, exist_ok=True)

    mp4_path = shot_dir / f"{shot_run_id}_9x16_1080x1920.mp4"
    wav_path = shot_dir / f"{shot_run_id}_audio.wav"
    meta_path = shot_dir / f"{shot_run_id}_meta.json"

    ffmpeg_bin = resolve_media_bin("ffmpeg")
    if ffmpeg_bin:
        subprocess.run(
            [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=1080x1920:r=24",
                "-f", "lavfi", "-i", "anullsrc=r=32000:cl=stereo",
                "-frames:v", str(frames),
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest",
                str(mp4_path),
            ],
            check=True,
            timeout=30,
        )
        subprocess.run(
            [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "anullsrc=r=32000:cl=stereo",
                "-t", "0.25",
                str(wav_path),
            ],
            check=True,
            timeout=30,
        )
    else:
        mp4_path.write_bytes(b"FAKE_MP4")
        wav_path.write_bytes(b"RIFF" + b"\x00" * 64)

    meta_obj = {
        "shot_run_id": shot_run_id,
        "shot_id": "S6",
        "frames": frames,
        "ffprobe_9x16_video": {
            "width": 1080,
            "height": 1920,
            "r_frame_rate": "24/1",
            "nb_frames": frames,
            "duration_sec": round(frames / 24.0, 3),
        },
    }
    meta_path.write_text(json.dumps(meta_obj, ensure_ascii=False, indent=2), encoding="utf-8")

    with tarfile.open(tar_path, "w:gz") as tf:
        for fn in (mp4_path, wav_path, meta_path):
            tf.add(fn, arcname=f"{shot_run_id}/{fn.name}")


def _setup_fake_colab_harness(tmp_path: Path, scenario: dict[str, Any]) -> dict[str, Path]:
    """Build a cross-platform FakeColab CLI and colab_cli.common stub in tmp_path for subprocess interception."""
    harness_dir = tmp_path / "fake_colab_harness"
    harness_dir.mkdir(parents=True, exist_ok=True)
    calls_log = harness_dir / "calls.jsonl"
    state_file = harness_dir / "state.json"

    artifacts_tar = harness_dir / "artifacts.tar.gz"
    with tarfile.open(artifacts_tar, "w:gz") as tf:
        info = tarfile.TarInfo("marker.txt")
        data = b"ok\n"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    shot_tar = harness_dir / "shot_S6.tar.gz"
    _create_dummy_shot_tar(shot_tar)

    init_state = {
        "balances": scenario.get("balances", [2466.13, 2463.45]),
        "usage_idx": 0,
        "sessions": dict(scenario.get("initial_sessions", {})),
        "assignments": list(scenario.get("initial_assignments", [])),
        "gpu_name": scenario.get("gpu_name", "NVIDIA RTX PRO 6000 Blackwell Server Edition, 97887 MiB"),
        "gpu_error": scenario.get("gpu_error"),
        "heartbeat_exists": scenario.get("heartbeat_exists", True),
        "heartbeat_value": scenario.get("heartbeat_value", 1763200000.0),
        "watchdog_running": scenario.get("watchdog_running", True),
        "stale_runner_pids": scenario.get("stale_runner_pids", []),
        "comfy_running": scenario.get("comfy_running", True),
        "queue_running_len": scenario.get("queue_running_len", 0),
        "queue_pending_len": scenario.get("queue_pending_len", 0),
        "comfy_queue_clean": scenario.get("comfy_queue_clean", True),
        "comfy_error": scenario.get("comfy_error"),
        "shot_tar": str(shot_tar),
        "artifacts_tar": str(artifacts_tar),
        "ccu_sleep_sec": float(scenario.get("ccu_sleep_sec", 0.0)),
        "poll_runner_running_polls": int(scenario.get("poll_runner_running_polls", 0)),
        "poll_runner_calls": 0,
        "poll_runner_error": scenario.get("poll_runner_error"),
    }
    state_file.write_text(json.dumps(init_state, ensure_ascii=False, indent=2), encoding="utf-8")

    fake_colab_py = harness_dir / "fake_colab.py"
    fake_colab_py.write_text(
        '''import json, os, shutil, sys, time

state_path = os.environ["FAKE_COLAB_STATE"]
calls_path = os.environ["FAKE_COLAB_CALLS"]

def load_state():
    with open(state_path, "r", encoding="utf-8") as f:
        return json.load(f)

def save_state(st):
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)

def record(action, **extra):
    entry = {"action": action, **extra}
    with open(calls_path, "a", encoding="utf-8", newline="\\n") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\\n")

args = sys.argv[1:]
cfg_path = None
if len(args) >= 2 and args[0] == "--config":
    cfg_path = args[1]
    sub = args[2:]
else:
    sub = args

cmd = sub[0] if sub else ""
st = load_state()

if cmd == "usage":
    idx = st["usage_idx"]
    bals = st["balances"]
    bal = bals[min(idx, len(bals) - 1)]
    st["usage_idx"] = idx + 1
    save_state(st)
    record("usage", balance=bal, cfg=cfg_path)
    print(f"Current balance: {bal:.2f} compute units")
    print("Usage rate: 10.05/hr")
    print(f"Active assignments: {len(st['sessions'])}")
    sys.exit(0)

if cmd == "sessions":
    record("sessions")
    if not st["sessions"]:
        print("[colab] No active sessions found on server.")
    else:
        for sname, sinfo in st["sessions"].items():
            ep = sinfo.get("endpoint", "gpu-g4-s-fake-1")
            hw = sinfo.get("hardware", "G4")
            print(f"[{sname}] {ep} | Hardware: {hw} | Shape: n1 | Variant: default")
    sys.exit(0)

if cmd == "new":
    sname = sub[sub.index("-s") + 1]
    gpu = sub[sub.index("--gpu") + 1] if "--gpu" in sub else "CPU"
    ep = f"{gpu.lower()}-fake-ep-{len(st['sessions']) + 1}"
    st["sessions"][sname] = {"endpoint": ep, "hardware": gpu}
    if ep not in st["assignments"]:
        st["assignments"].append(ep)
    save_state(st)
    if cfg_path:
        cur_cfg = {}
        if os.path.isfile(cfg_path):
            cur_cfg = json.load(open(cfg_path, "r", encoding="utf-8"))
        cur_cfg[sname] = {"endpoint": ep}
        json.dump(cur_cfg, open(cfg_path, "w", encoding="utf-8"), indent=2)
    record("new", session=sname, gpu=gpu, endpoint=ep)
    print(f"[{sname}] {ep} | Hardware: {gpu}")
    sys.exit(0)

if cmd == "status":
    sname = sub[sub.index("-s") + 1]
    record("status", session=sname)
    print(f"Status: {sname} running")
    sys.exit(0)

if cmd == "stop":
    sname = sub[sub.index("-s") + 1]
    info = st["sessions"].pop(sname, None)
    if info and info.get("endpoint") in st["assignments"]:
        st["assignments"].remove(info["endpoint"])
    save_state(st)
    record("stop", session=sname)
    print(f"Stopped {sname}")
    sys.exit(0)

if cmd == "upload":
    sname = sub[sub.index("-s") + 1]
    dst = sub[-1]
    record("upload", session=sname, dst=dst)
    print(f"Uploaded to {dst}")
    sys.exit(0)

if cmd == "download":
    sname = sub[sub.index("-s") + 1]
    remote_p = sub[-2]
    local_p = sub[-1]
    record("download", session=sname, remote=remote_p)
    os.makedirs(os.path.dirname(os.path.abspath(local_p)), exist_ok=True)
    if "h3_shot_" in remote_p:
        shutil.copyfile(st["shot_tar"], local_p)
    else:
        shutil.copyfile(st["artifacts_tar"], local_p)
    print(f"Downloaded {remote_p}")
    sys.exit(0)

if cmd == "exec":
    sname = sub[sub.index("-s") + 1]
    f_path = sub[sub.index("-f") + 1]
    f_base = os.path.basename(f_path)
    if "takeover_preflight" in f_base:
        record("takeover_preflight", session=sname, script=f_base)
        payload = {
            "gpu_name": st["gpu_name"],
            "gpu_error": st["gpu_error"],
            "heartbeat_exists": st["heartbeat_exists"],
            "heartbeat_value": st["heartbeat_value"],
            "watchdog_pids": [202] if st["watchdog_running"] else [],
            "watchdog_running": st["watchdog_running"],
            "stale_runner_pids": st["stale_runner_pids"],
            "comfy_running": st["comfy_running"],
            "queue_running_len": st["queue_running_len"],
            "queue_pending_len": st["queue_pending_len"],
            "comfy_queue_clean": st["comfy_queue_clean"],
            "comfy_error": st["comfy_error"],
        }
        print("TAKEOVER_PREFLIGHT_JSON:" + json.dumps(payload, ensure_ascii=False))
        sys.exit(0)
    if "start_watchdog" in f_base:
        record("start_watchdog", session=sname)
        print("WATCHDOG_STARTED pid=101 hb_timeout=900s q_timeout=1200s max_uptime=6300s")
        sys.exit(0)
    if "touch_hb" in f_base:
        record("touch_hb", session=sname)
        print("HB_TOUCHED")
        sys.exit(0)
    if "start_bootstrap" in f_base:
        record("start_bootstrap", session=sname)
        print("BOOTSTRAP_SPAWNED pid=102 poll=None mode=ref2va")
        sys.exit(0)
    if "poll_bootstrap" in f_base:
        record("poll_bootstrap", session=sname)
        print("BOOT_STATUS_JSON:" + json.dumps({
            "status": "ready",
            "elapsed_sec": 1.1,
            "gpu_info": st["gpu_name"],
            "reused_comfyui_env": True,
        }))
        sys.exit(0)
    if "start_runner" in f_base:
        record("start_runner", session=sname)
        print("RUNNER_SPAWNED pid=103 shots=S6 profile=speed")
        sys.exit(0)
    if "poll_runner" in f_base:
        st["poll_runner_calls"] = st.get("poll_runner_calls", 0) + 1
        save_state(st)
        record("poll_runner", session=sname, cfg=cfg_path)
        if st.get("ccu_sleep_sec", 0) > 0:
            time.sleep(st["ccu_sleep_sec"])
        if st["poll_runner_calls"] <= st.get("poll_runner_running_polls", 0):
            print("RUN_STATUS_JSON:" + json.dumps({
                "status": "running",
                "current_run": "S6_2026010101",
                "completed": [],
            }))
            sys.exit(0)
        if st.get("poll_runner_error"):
            print("RUN_STATUS_JSON:" + json.dumps({
                "status": "failed",
                "error": st["poll_runner_error"],
                "completed": [],
            }))
            sys.exit(0)
        print("RUN_STATUS_JSON:" + json.dumps({
            "status": "completed",
            "completed_count": 1,
            "completed": [{
                "shot_run_id": "S6_2026010101",
                "shot_id": "S6",
                "elapsed_sec": 3.0,
                "content_shot_tar": "/content/h3_shot_batch_S6_2026010101.tar.gz",
                "raw_mp4": "/content/raw.mp4",
            }],
            "bundle_content": "/content/h3_artifacts_batch.tar.gz",
        }))
        sys.exit(0)
    if "stop_active" in f_base:
        record("interrupt_runner", session=sname)
        print("REMOTE_ACTIVE_TASKS_INTERRUPTED")
        sys.exit(0)
    record("exec_other", session=sname, script=f_base)
    sys.exit(0)

record("unknown_" + cmd)
sys.exit(1)
''',
        encoding="utf-8",
    )

    # Lightweight colab_cli.common stub capturing list_assignments and client.unassign calls
    pkg_dir = harness_dir / "colab_cli"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "common.py").write_text(
        '''import json, os

class _Assignment:
    def __init__(self, endpoint):
        self.endpoint = endpoint

class _Client:
    def _log(self, action, **extra):
        cp = os.environ.get("FAKE_COLAB_CALLS")
        if cp:
            with open(cp, "a", encoding="utf-8", newline="\\n") as f:
                f.write(json.dumps({"action": action, **extra}, ensure_ascii=False) + "\\n")

    def list_assignments(self):
        self._log("list_assignments")
        sp = os.environ.get("FAKE_COLAB_STATE")
        if not sp or not os.path.isfile(sp):
            return []
        st = json.load(open(sp, "r", encoding="utf-8"))
        return [_Assignment(ep) for ep in st.get("assignments", [])]

    def unassign(self, endpoint):
        self._log("unassign", endpoint=endpoint)
        sp = os.environ.get("FAKE_COLAB_STATE")
        if sp and os.path.isfile(sp):
            st = json.load(open(sp, "r", encoding="utf-8"))
            st["assignments"] = [e for e in st.get("assignments", []) if e != endpoint]
            json.dump(st, open(sp, "w", encoding="utf-8"), indent=2)

class _Store:
    def remove(self, name):
        pass

class _State:
    def __init__(self):
        self.config_path = ""
        self.client = _Client()
        self.store = _Store()

state = _State()
''',
        encoding="utf-8",
    )

    if os.name == "nt":
        colab_exe = harness_dir / "colab.cmd"
        colab_exe.write_text(
            f'@echo off\r\n"{sys.executable}" "{fake_colab_py}" %*\r\n',
            encoding="utf-8",
        )
    else:
        colab_exe = harness_dir / "colab"
        colab_exe.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{fake_colab_py}" "$@"\n',
            encoding="utf-8",
        )
        os.chmod(colab_exe, 0o755)

    return {
        "harness_dir": harness_dir,
        "colab_exe": colab_exe,
        "calls_log": calls_log,
        "state_file": state_file,
    }


def _read_calls(calls_log: Path) -> list[dict]:
    if not calls_log.is_file():
        return []
    return [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]


def _run_orchestrator(
    orch_path: Path,
    harness: dict[str, Path],
    extra_args: list[str],
    cwd: Path,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["FAKE_COLAB_STATE"] = str(harness["state_file"])
    env["FAKE_COLAB_CALLS"] = str(harness["calls_log"])
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(harness["harness_dir"]) + (os.pathsep + existing_pp if existing_pp else "")
    cmd = [
        sys.executable,
        str(orch_path),
        "--colab-exe",
        str(harness["colab_exe"]),
    ] + extra_args
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def _require_orchestrator(paths: dict[str, Path]) -> Path:
    orch = paths["orchestrate"]
    if not orch.is_file():
        pytest.skip(f"Optional remote orchestrator script not bundled in standalone checkout: {orch}")
    return orch


# ==============================================================================
# 0. Standalone harness & canonical JSON helper self-test (always runs)
# ==============================================================================


def test_fake_colab_harness_and_canonical_json_helpers(tmp_path: Path) -> None:
    harness = _setup_fake_colab_harness(
        tmp_path,
        {"balances": [250.0, 248.5]},
    )
    env = os.environ.copy()
    env["FAKE_COLAB_STATE"] = str(harness["state_file"])
    env["FAKE_COLAB_CALLS"] = str(harness["calls_log"])

    cfg_file = tmp_path / "sessions.json"
    r_new = subprocess.run(
        [str(harness["colab_exe"]), "--config", str(cfg_file), "new", "-s", "g4-unit-01", "--gpu", "G4"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    assert "g4-unit-01" in r_new.stdout

    r_usage = subprocess.run(
        [str(harness["colab_exe"]), "--config", str(cfg_file), "usage"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    assert "250.00" in r_usage.stdout

    r_stop = subprocess.run(
        [str(harness["colab_exe"]), "--config", str(cfg_file), "stop", "-s", "g4-unit-01"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    assert "Stopped g4-unit-01" in r_stop.stdout

    actions = [c["action"] for c in _read_calls(harness["calls_log"])]
    assert actions == ["new", "usage", "stop"]

    # Verify canonical JSON hash is invariant across key ordering and CRLF/LF line endings
    a_file = tmp_path / "a.json"
    b_file = tmp_path / "b.json"
    a_file.write_bytes(b'{"b": 2, "a": 1}\n')
    b_file.write_bytes(b'{\r\n  "a": 1,\r\n  "b": 2\r\n}\r\n')
    assert _sha256_canonical_json(a_file) == _sha256_canonical_json(b_file)


# ==============================================================================
# 1. CLI flags surface and absence of unsafe leave-session-open flag
# ==============================================================================


def test_cli_flags_and_no_leave_session_open():
    paths = _locate_pipeline_files()
    orch = _require_orchestrator(paths)

    src_text = orch.read_text(encoding="utf-8")
    assert "--leave-session-open" not in src_text

    res = subprocess.run(
        [sys.executable, str(orch), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res.returncode == 0
    assert "--reuse-session" in res.stdout
    assert "--sessions-config" in res.stdout
    assert "--leave-session-open" not in res.stdout


# ==============================================================================
# 2. Zero-regression verification: sample workflow configs --dry-run determinism
# ==============================================================================


def test_dry_run_deterministic_workflow_hashes(tmp_path):
    paths = _locate_pipeline_files()
    runner = paths["runner"]
    if not runner.is_file():
        pytest.skip(f"Optional run_video_pipeline.py script not bundled in standalone checkout: {runner}")

    available_cfgs = [
        (label, paths[key])
        for label, key in (("skyline", "skyline_cfg"), ("demo", "demo_cfg"))
        if paths[key].is_file()
    ]
    if not available_cfgs:
        pytest.skip("Optional sample workflow configs not bundled in standalone checkout")

    for label, cfg_path in available_cfgs:
        hashes_by_run = []
        for run_idx in (1, 2):
            out_root = tmp_path / f"dry_{label}_{run_idx}"
            res = subprocess.run(
                [
                    sys.executable,
                    str(runner),
                    "--config",
                    str(cfg_path),
                    "--shots",
                    "ALL",
                    "--profile",
                    "speed",
                    "--batch-name",
                    "dry_verify",
                    "--output-root",
                    str(out_root),
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            assert res.returncode == 0, f"{label} --dry-run failed: {res.stdout}\n{res.stderr}"

            batch_dir = out_root / "dry_verify"
            actual_hashes = {}
            for wf in sorted(batch_dir.rglob("*_workflow.json")):
                rel = wf.relative_to(batch_dir).as_posix()
                actual_hashes[rel] = _sha256_canonical_json(wf)
            assert actual_hashes, f"{label} --dry-run produced no *_workflow.json files"
            hashes_by_run.append(actual_hashes)

        assert hashes_by_run[0] == hashes_by_run[1], f"{label} canonical workflow JSON hashes drifted across runs"


# ==============================================================================
# 3. Default mode colab call sequence matches expected lifecycle order
# ==============================================================================


def test_default_mode_colab_sequence_matches_baseline(tmp_path, monkeypatch):
    paths = _locate_pipeline_files()
    orch = _require_orchestrator(paths)
    proj_dir, cfg_path = _build_minimal_project(tmp_path, paths["skyline_cfg"], paths["h3_dir"])
    harness = _setup_fake_colab_harness(tmp_path, {})

    monkeypatch.setenv("PYTHONUNBUFFERED", "1")
    # Speed up polling sleeps without altering orchestrator logic or call ordering
    wrapper = tmp_path / "run_fast_default.py"
    wrapper.write_text(
        f'''import os, sys, time
_orig_sleep = time.sleep
time.sleep = lambda s: None
sys.argv = [
    {str(orch)!r},
    "--config", {str(cfg_path)!r},
    "--shots", "S6",
    "--profile", "speed",
    "--session-name", "g4-default-seq",
    "--batch-name", "default_seq_01",
    "--post-stop-usage-wait-sec", "0",
    "--colab-exe", {str(harness["colab_exe"])!r},
]
import runpy
sys.exit(runpy.run_path({str(orch)!r}, run_name="__main__"))
''',
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["FAKE_COLAB_STATE"] = str(harness["state_file"])
    env["FAKE_COLAB_CALLS"] = str(harness["calls_log"])
    env["PYTHONPATH"] = str(harness["harness_dir"]) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    res = subprocess.run(
        [sys.executable, str(wrapper)],
        cwd=str(proj_dir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert res.returncode == 0, f"Default mode failed:\n{res.stdout}\n{res.stderr}"
    assert "TAKEOVER_USAGE" not in res.stdout

    actions = [c["action"] for c in _read_calls(harness["calls_log"])]
    assert actions == [
        "usage",
        "sessions",
        "list_assignments",
        "new",
        "status",
        "usage",
        "upload",
        "start_watchdog",
        "upload",
        "start_bootstrap",
        "poll_bootstrap",
        "start_runner",
        "poll_runner",
        "download",
        "download",
        "stop",
        "sessions",
        "list_assignments",
        "usage",
    ]


# ==============================================================================
# 4. Takeover mode: 0 new / 0 stop / 0 unassign + read-only sessions file + TAKEOVER_USAGE
# ==============================================================================


def test_takeover_mode_success_zero_lifecycle_calls_and_usage_line(tmp_path):
    paths = _locate_pipeline_files()
    orch = _require_orchestrator(paths)
    proj_dir, cfg_path = _build_minimal_project(tmp_path, paths["skyline_cfg"], paths["h3_dir"])

    sessions_cfg = tmp_path / "panel_colab_sessions.json"
    sessions_cfg_content = json.dumps(
        {"g4-managed-01": {"endpoint": "gpu-g4-s-managed-1", "token": "opaque"}},
        ensure_ascii=False,
        indent=2,
    )
    sessions_cfg.write_text(sessions_cfg_content, encoding="utf-8")
    sessions_cfg_sha_before = _sha256_file(sessions_cfg)

    harness = _setup_fake_colab_harness(
        tmp_path,
        {
            "initial_sessions": {"g4-managed-01": {"endpoint": "gpu-g4-s-managed-1", "hardware": "G4"}},
            "initial_assignments": ["gpu-g4-s-managed-1"],
            "balances": [2466.13, 2463.45],
        },
    )

    wrapper = tmp_path / "run_fast_takeover.py"
    wrapper.write_text(
        f'''import runpy, sys, time
time.sleep = lambda s: None
sys.argv = [
    {str(orch)!r},
    "--config", {str(cfg_path)!r},
    "--shots", "S6",
    "--profile", "speed",
    "--batch-name", "takeover_ok_01",
    "--reuse-session", "g4-managed-01",
    "--sessions-config", {str(sessions_cfg)!r},
    "--colab-exe", {str(harness["colab_exe"])!r},
]
sys.exit(runpy.run_path({str(orch)!r}, run_name="__main__"))
''',
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["FAKE_COLAB_STATE"] = str(harness["state_file"])
    env["FAKE_COLAB_CALLS"] = str(harness["calls_log"])
    env["PYTHONPATH"] = str(harness["harness_dir"]) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    res = subprocess.run(
        [sys.executable, str(wrapper)],
        cwd=str(proj_dir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert res.returncode == 0, f"Takeover mode failed:\n{res.stdout}\n{res.stderr}"

    calls = _read_calls(harness["calls_log"])
    actions = [c["action"] for c in calls]
    assert "new" not in actions
    assert "stop" not in actions
    assert "unassign" not in actions
    assert "list_assignments" not in actions
    assert "start_watchdog" not in actions
    assert "takeover_preflight" in actions
    assert "touch_hb" in actions
    assert "start_bootstrap" in actions
    assert "start_runner" in actions
    for c in calls:
        if "cfg" in c:
            assert os.path.abspath(c["cfg"]) == os.path.abspath(sessions_cfg)

    # Sessions config file must remain 100% read-only and unmodified
    assert _sha256_file(sessions_cfg) == sessions_cfg_sha_before
    assert sessions_cfg.read_text(encoding="utf-8") == sessions_cfg_content

    # Verify TAKEOVER_USAGE stdout format and UTF-8 without BOM log file
    takeover_lines = [ln for ln in res.stdout.splitlines() if ln.startswith("TAKEOVER_USAGE ")]
    assert len(takeover_lines) == 1, f"Expected exactly 1 TAKEOVER_USAGE line, got: {res.stdout}"
    usage_obj = json.loads(takeover_lines[0][len("TAKEOVER_USAGE "):])
    assert usage_obj["pre_balance"] == 2466.13
    assert usage_obj["post_balance"] == 2463.45
    assert usage_obj["delta_est"] == pytest.approx(2.68, abs=1e-4)
    assert usage_obj["session_name"] == "g4-managed-01"
    assert usage_obj["batch_name"] == "takeover_ok_01"

    log_file = proj_dir / "logs" / "orchestrator_takeover_ok_01.log"
    assert log_file.is_file()
    raw_log = log_file.read_bytes()
    assert not raw_log.startswith(b"\xef\xbb\xbf")
    assert takeover_lines[0] in raw_log.decode("utf-8")


# ==============================================================================
# 5. Takeover preflight failures immediately exit non-zero without new/stop
# ==============================================================================


@pytest.mark.parametrize(
    "case_name, scenario_override, cfg_sessions, missing_cfg_file",
    [
        (
            "sessions_file_missing",
            {"initial_sessions": {"g4-managed-01": {"endpoint": "ep1", "hardware": "G4"}}},
            None,
            True,
        ),
        (
            "session_missing_in_config_file",
            {"initial_sessions": {"g4-managed-01": {"endpoint": "ep1", "hardware": "G4"}}},
            {"other-session": {"endpoint": "ep2"}},
            False,
        ),
        (
            "session_offline_in_colab_sessions",
            {"initial_sessions": {}},
            {"g4-managed-01": {"endpoint": "ep1"}},
            False,
        ),
        (
            "non_g4_gpu_t4",
            {
                "initial_sessions": {"g4-managed-01": {"endpoint": "ep1", "hardware": "G4"}},
                "gpu_name": "Tesla T4, 15360 MiB",
            },
            {"g4-managed-01": {"endpoint": "ep1"}},
            False,
        ),
        (
            "watchdog_heartbeat_missing",
            {
                "initial_sessions": {"g4-managed-01": {"endpoint": "ep1", "hardware": "G4"}},
                "heartbeat_exists": False,
            },
            {"g4-managed-01": {"endpoint": "ep1"}},
            False,
        ),
        (
            "watchdog_process_dead",
            {
                "initial_sessions": {"g4-managed-01": {"endpoint": "ep1", "hardware": "G4"}},
                "watchdog_running": False,
            },
            {"g4-managed-01": {"endpoint": "ep1"}},
            False,
        ),
        (
            "remote_stale_runner_active",
            {
                "initial_sessions": {"g4-managed-01": {"endpoint": "ep1", "hardware": "G4"}},
                "stale_runner_pids": [9988],
            },
            {"g4-managed-01": {"endpoint": "ep1"}},
            False,
        ),
        (
            "remote_comfyui_queue_busy",
            {
                "initial_sessions": {"g4-managed-01": {"endpoint": "ep1", "hardware": "G4"}},
                "comfy_running": True,
                "queue_running_len": 1,
                "queue_pending_len": 0,
                "comfy_queue_clean": False,
            },
            {"g4-managed-01": {"endpoint": "ep1"}},
            False,
        ),
    ],
)
def test_takeover_preflight_failures_exit_nonzero_without_new_or_stop(
    tmp_path, case_name, scenario_override, cfg_sessions, missing_cfg_file
):
    paths = _locate_pipeline_files()
    orch = _require_orchestrator(paths)
    proj_dir, cfg_path = _build_minimal_project(tmp_path, paths["skyline_cfg"], paths["h3_dir"])
    harness = _setup_fake_colab_harness(tmp_path, scenario_override)

    sessions_cfg = tmp_path / "sessions.json"
    if not missing_cfg_file:
        sessions_cfg.write_text(json.dumps(cfg_sessions, ensure_ascii=False), encoding="utf-8")

    res = _run_orchestrator(
        orch,
        harness,
        [
            "--config", str(cfg_path),
            "--shots", "S6",
            "--batch-name", f"fail_{case_name}",
            "--reuse-session", "g4-managed-01",
            "--sessions-config", str(sessions_cfg),
        ],
        cwd=proj_dir,
    )
    assert res.returncode != 0, f"{case_name} expected non-zero exit, got 0:\n{res.stdout}"

    actions = [c["action"] for c in _read_calls(harness["calls_log"])]
    assert "new" not in actions
    assert "stop" not in actions
    assert "unassign" not in actions
    assert "start_bootstrap" not in actions
    assert "start_runner" not in actions


def test_takeover_duplicate_batch_name_rejected(tmp_path):
    paths = _locate_pipeline_files()
    orch = _require_orchestrator(paths)
    proj_dir, cfg_path = _build_minimal_project(tmp_path, paths["skyline_cfg"], paths["h3_dir"])
    harness = _setup_fake_colab_harness(
        tmp_path,
        {"initial_sessions": {"g4-managed-01": {"endpoint": "ep1", "hardware": "G4"}}},
    )
    sessions_cfg = tmp_path / "sessions.json"
    sessions_cfg.write_text(json.dumps({"g4-managed-01": {"endpoint": "ep1"}}), encoding="utf-8")

    # Pre-create completed summary file for the same batch_name to simulate accidental reuse
    old_out = proj_dir / "outputs" / "dup_batch_01"
    old_out.mkdir(parents=True, exist_ok=True)
    (old_out / "qc_and_preview_summary.json").write_text("{}", encoding="utf-8")

    res = _run_orchestrator(
        orch,
        harness,
        [
            "--config", str(cfg_path),
            "--shots", "S6",
            "--batch-name", "dup_batch_01",
            "--reuse-session", "g4-managed-01",
            "--sessions-config", str(sessions_cfg),
        ],
        cwd=proj_dir,
    )
    assert res.returncode != 0
    actions = [c["action"] for c in _read_calls(harness["calls_log"])]
    assert "new" not in actions
    assert "stop" not in actions
    assert "unassign" not in actions


def test_takeover_ccu_cap_breach_exits_nonzero_leaves_machine_open_and_logs_usage(tmp_path):
    paths = _locate_pipeline_files()
    orch = _require_orchestrator(paths)
    proj_dir, cfg_path = _build_minimal_project(tmp_path, paths["skyline_cfg"], paths["h3_dir"])

    sessions_cfg = tmp_path / "sessions.json"
    sessions_cfg.write_text(json.dumps({"g4-managed-01": {"endpoint": "ep1"}}), encoding="utf-8")

    harness = _setup_fake_colab_harness(
        tmp_path,
        {
            "initial_sessions": {"g4-managed-01": {"endpoint": "ep1", "hardware": "G4"}},
            "balances": [2466.13, 2466.01],
            "ccu_sleep_sec": 0.8,
            "poll_runner_running_polls": 2,
        },
    )

    wrapper = tmp_path / "run_ccu_breach.py"
    wrapper.write_text(
        f'''import runpy, sys, time
_orig_sleep = time.sleep
# Fast-forward earlier waits; 1st poll_runner sleeps 0.8s returning running, 2nd loop triggers CCU cap circuit breaker
time.sleep = lambda s: _orig_sleep(0.01) if s >= 1 else _orig_sleep(s)
sys.argv = [
    {str(orch)!r},
    "--config", {str(cfg_path)!r},
    "--shots", "S6",
    "--ccu-cap", "0.0020",
    "--batch-name", "takeover_cap_breach",
    "--reuse-session", "g4-managed-01",
    "--sessions-config", {str(sessions_cfg)!r},
    "--colab-exe", {str(harness["colab_exe"])!r},
]
sys.exit(runpy.run_path({str(orch)!r}, run_name="__main__"))
''',
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["FAKE_COLAB_STATE"] = str(harness["state_file"])
    env["FAKE_COLAB_CALLS"] = str(harness["calls_log"])
    env["PYTHONPATH"] = str(harness["harness_dir"]) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    res = subprocess.run(
        [sys.executable, str(wrapper)],
        cwd=str(proj_dir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert res.returncode != 0
    actions = [c["action"] for c in _read_calls(harness["calls_log"])]
    assert "new" not in actions
    assert "stop" not in actions
    assert "unassign" not in actions
    assert "interrupt_runner" in actions
    assert any(ln.startswith("TAKEOVER_USAGE ") for ln in res.stdout.splitlines())
