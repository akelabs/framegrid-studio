"""Automated tests for shot QC scanning, safe Range media streaming, human finalization pruning,
single-shot reruns, BT.709 delivery assembly, and billing metrics (0 CCU).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import pytest

APP_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = APP_DIR.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from panel import db as db_mod
from panel.config import load_panel_config, resolve_media_bin
from panel.main import create_app
from panel.qc import create_qc_router
from panel.tasks import TaskError, save_json_utf8_no_bom


def _resolve_test_media_cfg() -> dict[str, Any]:
    """Resolve full local ffmpeg / ffprobe binaries (panel_config.json first, then WinGet/PATH fallback)."""
    cfg = load_panel_config(str(REPO_ROOT / "data"))
    ff_bin = resolve_media_bin("ffmpeg", cfg)
    fp_bin = resolve_media_bin("ffprobe", cfg)
    if ff_bin and fp_bin:
        cfg["ffmpeg_exe"] = ff_bin
        cfg["ffprobe_exe"] = fp_bin
        return cfg

    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        winget_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        if winget_root.is_dir():
            for ff in winget_root.glob("Gyan.FFmpeg*/**/bin/ffmpeg.exe"):
                fp = ff.with_name("ffprobe.exe")
                if ff.is_file() and fp.is_file():
                    cfg["ffmpeg_exe"] = str(ff)
                    cfg["ffprobe_exe"] = str(fp)
                    return cfg
    return cfg


def _make_wav_with_trailing_silence(
    wav_path: Path, *, speech_sec: float = 1.1, silence_sec: float = 0.55, sr: int = 32000
) -> None:
    """Generate a real WAV file with leading tone followed by trailing silence for silencedetect testing."""
    import math
    import struct

    wav_path.parent.mkdir(parents=True, exist_ok=True)
    n_speech = int(sr * speech_sec)
    n_sil = int(sr * silence_sec)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames_bytes = bytearray()
        for i in range(n_speech):
            val = int(12000 * math.sin(2 * math.pi * 440 * i / sr))
            frames_bytes.extend(struct.pack("<hh", val, val))
        for _ in range(n_sil):
            frames_bytes.extend(struct.pack("<hh", 0, 0))
        wf.writeframes(bytes(frames_bytes))


def _make_test_mp4(
    ffmpeg_bin: str,
    out_mp4: Path,
    *,
    width: int = 1080,
    height: int = 1920,
    frames: int = 39,
    color: str = "blue",
    wav_path: Path | None = None,
) -> None:
    """Synthesize a compact 24fps test MP4 with exact dimensions, frame count, and audio stream via ffmpeg."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    dur = frames / 24.0
    if wav_path is None:
        wav_path = out_mp4.with_suffix(".tmp.wav")
        _make_wav_with_trailing_silence(wav_path, speech_sec=max(0.4, dur - 0.5), silence_sec=0.5)
        cleanup_wav = True
    else:
        cleanup_wav = False

    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s={width}x{height}:r=24:d={dur:.4f}",
        "-i",
        str(wav_path),
        "-frames:v",
        str(frames),
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ar",
        "32000",
        "-ac",
        "2",
        "-shortest",
        str(out_mp4),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if cleanup_wav and wav_path.is_file():
        wav_path.unlink(missing_ok=True)
    assert res.returncode == 0, f"ffmpeg make test mp4 failed: {res.stderr}"


def _make_jpg(path: Path, rgb: tuple[int, int, int], size: tuple[int, int] = (180, 320)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, rgb)
    im.save(path, "JPEG", quality=90)


class _StubTasks:
    """Minimal TaskManager stub paired with a real DB for isolated QC router tests."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.reroll_calls: list[dict[str, Any]] = []
        self.reroll_error: TaskError | None = None

    def estimate_task_resources(
        self,
        cfg: dict[str, Any],
        profile: str,
        shots_selection: str = "ALL",
        *,
        rate_per_hour: float = 10.05,
        takeover: bool = False,
    ) -> dict[str, Any]:
        n = len(cfg.get("shots") or [])
        return {
            "shot_count": n,
            "est_minutes": round(5.0 + n * 4.0, 2) if not takeover else round(n * 4.0, 2),
            "est_ccu": round((0.8 + n * 0.6) if not takeover else (n * 0.6), 4),
            "takeover": takeover,
            "is_estimate": True,
        }

    def estimate_single_shot(
        self, task_id: str, shot_id: str, *, takeover: bool | None = None, profile: str | None = None
    ) -> dict[str, Any]:
        return {
            "task_id": task_id,
            "shot_id": shot_id,
            "est_minutes": 4.2 if takeover else 9.5,
            "est_ccu": 0.7 if takeover else 1.6,
            "takeover": bool(takeover),
            "is_estimate": True,
        }

    def execute_shot_reroll(
        self,
        task_id: str,
        shot_id: str,
        ccu_cap: float,
        confirmed_over_30: bool = False,
        reroll_id: str | None = None,
        *,
        config_path: str | None = None,
        new_seed: int | None = None,
        wait: bool = False,
    ) -> dict[str, Any]:
        if self.reroll_error is not None:
            raise self.reroll_error
        call = {
            "task_id": task_id,
            "shot_id": shot_id,
            "ccu_cap": ccu_cap,
            "confirmed_over_30": confirmed_over_30,
            "reroll_id": reroll_id,
            "config_path": config_path,
            "new_seed": new_seed,
        }
        self.reroll_calls.append(call)
        return {"ok": True, "run_id": f"run_rr_{len(self.reroll_calls)}", "status": "running"}


class _StubPower:
    def __init__(self, takeover_active: bool = False) -> None:
        self._takeover_active = takeover_active

    def status(self) -> dict[str, Any]:
        if not self._takeover_active:
            return {"takeover": {"takeover_active": False}}
        return {
            "takeover": {
                "takeover_active": True,
                "session_name": "g4_takeover_1",
                "keep_alive_until": "2026-11-15T23:55:00+08:00",
                "keep_alive_hhmm": "23:55",
                "notice": "Machine is still running; auto-stop at 23:55",
            }
        }


def _seed_task_and_config(
    db: db_mod.DB,
    data_dir: Path,
    task_id: str,
    *,
    profile: str = "speed",
    shots_selection: str = "ALL",
    status: str = "done",
    shots_defs: list[dict[str, Any]] | None = None,
) -> Path:
    task_dir = data_dir / "tasks" / task_id
    assets_dir = task_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    (assets_dir / "ref_a.jpg").write_bytes(b"\xff\xd8\xff\xe0fakejpg")

    if shots_defs is None:
        shots_defs = [
            {
                "shot_id": "S6",
                "speaker": "B",
                "frames": 39,
                "seeds": [2026110607],
                "ref_images": ["ref_a.jpg"],
                "binding_notes": "<Picture 1>=ref_a.jpg (<Subject 1>)",
                "prompt": "Host [en] First test line.",
            },
            {
                "shot_id": "S7",
                "speaker": "A",
                "frames": 39,
                "seeds": [2026110608],
                "ref_images": ["ref_a.jpg"],
                "binding_notes": "<Picture 1>=ref_a.jpg (<Subject 1>)",
                "prompt": "Guest [en] Second test line.",
            },
        ]

    cfg_path = task_dir / "project_config.json"
    cfg_data = {
        "project_id": f"proj_{task_id}",
        "title": f"Test Task {task_id}",
        "profile": profile,
        "runtime_limits": {"default_ccu_cap": 8.0},
        "input_assets": {
            "images": {
                "A": {"filename": "ref_a.jpg", "sha256": hashlib.sha256(b"\xff\xd8\xff\xe0fakejpg").hexdigest()}
            }
        },
        "shots": shots_defs,
    }
    save_json_utf8_no_bom(cfg_path, cfg_data)

    db.create_task(
        {
            "id": task_id,
            "title": f"Test Task {task_id}",
            "project_id": f"proj_{task_id}",
            "source_type": "config",
            "config_path": str(cfg_path),
            "assets_dir": str(assets_dir),
            "status": status,
            "profile": profile,
            "shots_selection": shots_selection,
        }
    )
    return cfg_path


def _build_env(tmp_path: Path, *, takeover_active: bool = False):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db = db_mod.DB(str(data_dir / "panel.db"))
    tasks = _StubTasks(data_dir)
    power = _StubPower(takeover_active=takeover_active)
    cfg = _resolve_test_media_cfg()
    app = FastAPI()
    app.include_router(create_qc_router(db, tasks, power, lambda: cfg))
    client = TestClient(app)
    return data_dir, db, tasks, power, cfg, client


def test_scan_dedup_partial_batch_color_drift_and_audio_truncation(tmp_path: Path):
    """Verify live output scanning, nested duplicate deduplication, read-only local color_drift calculation,
    and trailing-silence audio truncation detection.
    """
    data_dir, db, _, _, cfg, client = _build_env(tmp_path)
    ffmpeg_bin = resolve_media_bin("ffmpeg", cfg)
    assert ffmpeg_bin, "Full ffmpeg binary is required to run this test"

    _seed_task_and_config(
        db,
        data_dir,
        "t_scan",
        shots_defs=[
            {"shot_id": "S6", "speaker": "B", "frames": 39, "seeds": [101], "ref_images": ["ref_a.jpg"], "prompt": "B [en] Line one."},
            {"shot_id": "S7", "speaker": "A", "frames": 39, "seeds": [202], "ref_images": ["ref_a.jpg"], "prompt": "A [en] Line two."},
            {"shot_id": "S8", "speaker": "A", "frames": 39, "seeds": [303], "ref_images": ["ref_a.jpg"], "prompt": "A [en] Line three cut."},
        ],
    )

    batch_dir = data_dir / "tasks" / "t_scan" / "outputs" / "speed_20261115-100000"
    # S6_100: present in summary with skipped color_drift and stark start/end color contrast (dark vs bright red).
    s6_dir = batch_dir / "S6_100"
    _make_test_mp4(ffmpeg_bin, s6_dir / "S6_100_9x16_1080x1920.mp4", width=1080, height=1920, frames=39, color="blue")
    _make_jpg(s6_dir / "qc_frames" / "S6_100_start.jpg", (25, 25, 25))
    _make_jpg(s6_dir / "qc_frames" / "S6_100_mid.jpg", (120, 80, 60))
    _make_jpg(s6_dir / "qc_frames" / "S6_100_end.jpg", (235, 35, 35))
    save_json_utf8_no_bom(
        s6_dir / "S6_100_meta.json",
        {
            "shot_run_id": "S6_100",
            "shot_id": "S6",
            "seed": 101,
            "frames": 39,
            "fps": 24,
            "elapsed_sec": 45.5,
            "completed_at_utc": "2026-11-15T01:00:00Z",
        },
    )

    # Create a nested duplicate directory from tarball extraction and confirm it is not double-counted.
    dup_s6_dir = batch_dir / "speed_20261115-100000" / "S6_100"
    dup_s6_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(s6_dir / "S6_100_9x16_1080x1920.mp4", dup_s6_dir / "S6_100_9x16_1080x1920.mp4")

    # S8_300: silence_end stops at 0.45s while clip duration is 1.625s -> should flag suspected truncation.
    s8_dir = batch_dir / "S8_300"
    _make_test_mp4(ffmpeg_bin, s8_dir / "S8_300_9x16_1080x1920.mp4", width=1080, height=1920, frames=39, color="green")
    save_json_utf8_no_bom(
        s8_dir / "S8_300_meta.json",
        {
            "shot_run_id": "S8_300",
            "shot_id": "S8",
            "seed": 303,
            "frames": 39,
            "fps": 24,
            "elapsed_sec": 41.0,
            "completed_at_utc": "2026-11-15T01:02:00Z",
        },
    )

    summary_path = batch_dir / "qc_and_preview_summary.json"
    save_json_utf8_no_bom(
        summary_path,
        {
            "batch_name": "speed_20261115-100000",
            "phase_timings_sec": {"bootstrap_wall_sec": 300.0},
            "estimated_used_ccu": 2.4,
            "qc_reports": [
                {
                    "shot_run_id": "S6_100",
                    "shot_id": "S6",
                    "expected_frames": 39,
                    "actual_frames": 39,
                    "frames_17k_plus_5_ok": True,
                    "resolution": "1080x1920",
                    "resolution_ok": True,
                    "silencedetect_lines": ["silence_start: 1.1", "silence_end: 1.625 | silence_duration: 0.525"],
                    "color_drift": {"status": "skipped", "reason": "pillow_not_installed", "start_frame_idx": 1, "end_frame_idx": 37},
                },
                {
                    "shot_run_id": "S8_300",
                    "shot_id": "S8",
                    "expected_frames": 39,
                    "actual_frames": 39,
                    "frames_17k_plus_5_ok": True,
                    "resolution": "1080x1920",
                    "resolution_ok": True,
                    "silencedetect_lines": ["silence_start: 0.1", "silence_end: 0.45 | silence_duration: 0.35"],
                    "color_drift": {"status": "measured", "delta_y": 1.2, "chroma_shift_l2": 0.8, "drift_warn": False},
                },
            ],
        },
    )
    summary_sha_before = hashlib.sha256(summary_path.read_bytes()).hexdigest()

    # Second in-flight batch without a summary yet: S7_200 has only a freshly downloaded MP4 (no summary/meta).
    s7_dir = data_dir / "tasks" / "t_scan" / "outputs" / "speed_20261115-110000" / "S7_200"
    _make_test_mp4(ffmpeg_bin, s7_dir / "S7_200_9x16_1080x1920.mp4", width=1080, height=1920, frames=39, color="red")

    resp = client.get("/api/tasks/t_scan/qc")
    assert resp.status_code == 200
    payload = resp.json()

    shots_by_id = {s["shot_id"]: s for s in payload["shots"]}
    # S6 deduplicates to 1 take, computes color_drift locally in read-only mode, and leaves summary file untouched.
    assert len(shots_by_id["S6"]["takes"]) == 1
    t_s6 = shots_by_id["S6"]["takes"][0]
    assert t_s6["qc_checks"]["frames_res"]["ok"] is True
    assert t_s6["qc_checks"]["audio_truncation"]["ok"] is True
    assert t_s6["color_drift"]["status"] == "measured"
    assert t_s6["color_drift"]["computed_locally"] is True
    assert t_s6["color_drift"]["drift_warn"] is True
    assert t_s6["color_drift"]["label"] == "High start/end color drift; composition likely shifted"
    assert hashlib.sha256(summary_path.read_bytes()).hexdigest() == summary_sha_before

    # S7 without summary is probed live via ffprobe/ffmpeg.
    assert len(shots_by_id["S7"]["takes"]) == 1
    t_s7 = shots_by_id["S7"]["takes"][0]
    assert t_s7["qc_checks"]["frames_res"]["ok"] is True
    assert t_s7["qc_checks"]["frames_res"]["actual_frames"] == 39
    assert t_s7["qc_checks"]["audio_truncation"]["ok"] is True

    # S8 lacks trailing silence and is flagged as suspected truncation.
    t_s8 = shots_by_id["S8"]["takes"][0]
    assert t_s8["qc_checks"]["audio_truncation"]["ok"] is False
    assert t_s8["qc_checks"]["audio_truncation"]["label"] == "Suspected truncation"

    # Review overview aggregates shot progress accurately.
    ov = client.get("/api/review/overview")
    assert ov.status_code == 200
    ov_items = ov.json()["items"]
    assert len(ov_items) == 1
    assert ov_items[0]["task_id"] == "t_scan"
    assert ov_items[0]["finished_shots"] == 3
    assert ov_items[0]["total_shots"] == 3


def test_range_streaming_download_and_path_traversal_guard(tmp_path: Path):
    """Verify HTTP Range 206 seeking, suffix ranges, 416 out-of-bounds, ?download=1 headers, and traversal guards."""
    data_dir, db, _, _, cfg, client = _build_env(tmp_path)
    ffmpeg_bin = resolve_media_bin("ffmpeg", cfg)
    _seed_task_and_config(db, data_dir, "t_media")

    mp4_path = data_dir / "tasks" / "t_media" / "outputs" / "b1" / "S6_100" / "S6_100_9x16_1080x1920.mp4"
    _make_test_mp4(ffmpeg_bin, mp4_path, frames=39, color="navy")
    raw_bytes = mp4_path.read_bytes()
    total = len(raw_bytes)
    assert total > 2048

    # Partial byte range 206.
    r_part = client.get("/api/tasks/t_media/media/S6_100/9x16", headers={"Range": "bytes=0-511"})
    assert r_part.status_code == 206
    assert r_part.headers["accept-ranges"] == "bytes"
    assert r_part.headers["content-range"] == f"bytes 0-511/{total}"
    assert int(r_part.headers["content-length"]) == 512
    assert r_part.content == raw_bytes[:512]

    # Suffix range.
    r_suf = client.get("/api/tasks/t_media/media/S6_100/9x16", headers={"Range": "bytes=-256"})
    assert r_suf.status_code == 206
    assert r_suf.content == raw_bytes[-256:]

    # Out-of-range 416.
    r_oob = client.get("/api/tasks/t_media/media/S6_100/9x16", headers={"Range": f"bytes={total + 100}-"})
    assert r_oob.status_code == 416

    # Attachment download header.
    r_dl = client.get("/api/tasks/t_media/media/S6_100/9x16?download=1")
    assert r_dl.status_code == 200
    assert "attachment;" in r_dl.headers.get("content-disposition", "")
    assert r_dl.content == raw_bytes

    # Path traversal protection (must never escape outputs/ to project_config.json or assets/).
    for bad in ("..", "..%2fproject_config.json", "S6_100/../../project_config.json", "../assets/ref_a.jpg"):
        r_bad = client.get(f"/api/tasks/t_media/media/{bad}/9x16")
        assert r_bad.status_code in (400, 403, 404)


def test_human_checks_and_finalize_prunes_only_unselected_same_shot(tmp_path: Path):
    """Verify 3-check human finalization gate, newest-first version ordering, and safe pruning of only
    unselected takes from the same shot.
    """
    data_dir, db, _, _, cfg, client = _build_env(tmp_path)
    ffmpeg_bin = resolve_media_bin("ffmpeg", cfg)
    _seed_task_and_config(db, data_dir, "t_fin")

    batch1 = data_dir / "tasks" / "t_fin" / "outputs" / "b1"
    batch2 = data_dir / "tasks" / "t_fin" / "outputs" / "b2"

    # Two takes for S6 (S6_old in b1, S6_new in b2) plus an unrelated shot S7_keep in b1.
    s6_old = batch1 / "S6_old"
    s6_new = batch2 / "S6_new"
    s7_keep = batch1 / "S7_keep"

    _make_test_mp4(ffmpeg_bin, s6_old / "S6_old_9x16_1080x1920.mp4", frames=39, color="black")
    save_json_utf8_no_bom(
        s6_old / "S6_old_meta.json",
        {"shot_run_id": "S6_old", "shot_id": "S6", "seed": 111, "frames": 39, "completed_at_utc": "2026-11-15T01:00:00Z"},
    )
    (batch1 / "h3_shot_b1_S6_old.tar.gz").write_bytes(b"oldtar")

    _make_test_mp4(ffmpeg_bin, s6_new / "S6_new_9x16_1080x1920.mp4", frames=39, color="white")
    save_json_utf8_no_bom(
        s6_new / "S6_new_meta.json",
        {"shot_run_id": "S6_new", "shot_id": "S6", "seed": 222, "frames": 39, "completed_at_utc": "2026-11-15T02:00:00Z"},
    )

    _make_test_mp4(ffmpeg_bin, s7_keep / "S7_keep_9x16_1080x1920.mp4", frames=39, color="gray")
    save_json_utf8_no_bom(
        s7_keep / "S7_keep_meta.json",
        {"shot_run_id": "S7_keep", "shot_id": "S7", "seed": 333, "frames": 39, "completed_at_utc": "2026-11-15T01:30:00Z"},
    )

    qc1 = client.get("/api/tasks/t_fin/qc").json()
    s6_takes = next(s["takes"] for s in qc1["shots"] if s["shot_id"] == "S6")
    # Sorted newest to oldest.
    assert [t["shot_run_id"] for t in s6_takes] == ["S6_new", "S6_old"]
    assert s6_takes[0]["version"] == 2 and s6_takes[0]["is_latest"] is True
    assert s6_takes[1]["version"] == 1

    # Attempting to finalize with fewer than 3 checks -> 422.
    r_chk2 = client.put(
        "/api/tasks/t_fin/shots/S6/checks",
        json={"selected_shot_run_id": "S6_new", "lip_sync": True, "tone_emotion": True, "motion_feel": False},
    )
    assert r_chk2.status_code == 200
    r_fail = client.post("/api/tasks/t_fin/shots/S6/finalize", json={})
    assert r_fail.status_code == 422
    assert r_fail.json()["reason"] == "human_checks_incomplete"
    assert s6_old.is_dir()

    # Complete the 3rd check and finalize.
    client.put(
        "/api/tasks/t_fin/shots/S6/checks",
        json={"selected_shot_run_id": "S6_new", "lip_sync": True, "tone_emotion": True, "motion_feel": True},
    )
    r_ok = client.post("/api/tasks/t_fin/shots/S6/finalize", json={})
    assert r_ok.status_code == 200
    data_ok = r_ok.json()
    assert data_ok["finalized"] is True
    assert data_ok["selected_shot_run_id"] == "S6_new"
    assert data_ok["pruned_run_ids"] == ["S6_old"]

    # Confirm only S6_old and its tarball were pruned; selected S6_new and cross-shot S7_keep remain intact.
    assert not s6_old.exists()
    assert not (batch1 / "h3_shot_b1_S6_old.tar.gz").exists()
    assert (s6_new / "S6_new_9x16_1080x1920.mp4").is_file()
    assert (s7_keep / "S7_keep_9x16_1080x1920.mp4").is_file()

    # Unchecking or re-selecting after finalization is blocked.
    r_uncheck = client.put(
        "/api/tasks/t_fin/shots/S6/checks",
        json={"lip_sync": False},
    )
    assert r_uncheck.status_code == 422
    assert r_uncheck.json()["reason"] == "shot_already_finalized"


def test_reroll_limits_budget_cap_upload_ref_and_rollback(tmp_path: Path):
    """Verify profile rerun limits (speed/quality=1, standard=2), CCU cap enforcement, reference upload, and rollback."""
    data_dir, db, tasks_stub, _, _, client = _build_env(tmp_path, takeover_active=True)

    # 1. speed profile allows at most 1 rerun.
    cfg_speed = _seed_task_and_config(db, data_dir, "t_rr_spd", profile="speed")
    # Missing/zero ccu_cap is rejected.
    r_no_cap = client.post(
        "/api/tasks/t_rr_spd/shots/S6/reroll",
        json={"reason_type": "seed_only", "defect_class": "qc_false_positive", "ccu_cap": 0},
    )
    assert r_no_cap.status_code == 422

    # >30 CCU without confirmed_over_30 is rejected.
    r_over = client.post(
        "/api/tasks/t_rr_spd/shots/S6/reroll",
        json={"reason_type": "seed_only", "defect_class": "hard_defect", "ccu_cap": 35, "confirmed_over_30": False},
    )
    assert r_over.status_code == 422
    assert r_over.json()["reason"] == "confirm_over_30_required"

    # Pre-execution failure does not consume rerun quota and restores original project_config.json.
    tasks_stub.reroll_error = TaskError("takeover_insufficient_time", "Insufficient remaining time", 422)
    r_pre_err = client.post(
        "/api/tasks/t_rr_spd/shots/S6/reroll",
        json={"reason_type": "prompt_ambiguity", "defect_class": "hard_defect", "new_prompt": "Updated prompt", "ccu_cap": 5},
    )
    assert r_pre_err.status_code == 422
    assert json.loads(cfg_speed.read_text("utf-8"))["shots"][0]["seeds"] == [2026110607]
    tasks_stub.reroll_error = None

    # Uploading a new reference image via multipart/form-data succeeds on the 1st rerun.
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (10, 200, 10)).save(buf, format="PNG")
    r_up = client.post(
        "/api/tasks/t_rr_spd/shots/S6/reroll",
        data={
            "reason_type": "bad_ref_image",
            "defect_class": "hard_defect",
            "ccu_cap": "35",
            "confirmed_over_30": "true",
        },
        files={"ref_image_file": ("new_actor_b.png", buf.getvalue(), "image/png")},
    )
    assert r_up.status_code == 200
    rr_res = r_up.json()
    assert rr_res["rerolls_remaining"] == 0
    assert rr_res["new_seed"] != rr_res["old_seed"]
    saved_ref_name = rr_res.get("ref_image_name") or ""
    assert saved_ref_name.startswith("reroll_S6_") and saved_ref_name.endswith("_new_actor_b.png")
    assert (data_dir / "tasks" / "t_rr_spd" / "assets" / saved_ref_name).is_file()
    assert not (data_dir / "tasks" / "t_rr_spd" / "assets" / "new_actor_b.png").exists()

    new_cfg = json.loads(cfg_speed.read_text("utf-8"))
    s6_cfg = new_cfg["shots"][0]
    assert s6_cfg["ref_images"][0] == saved_ref_name
    assert s6_cfg["seeds"] == [rr_res["new_seed"]]
    assert any(v.get("filename") == saved_ref_name for v in new_cfg["input_assets"]["images"].values())

    # Second rerun on speed profile is blocked by limit.
    r_exceed = client.post(
        "/api/tasks/t_rr_spd/shots/S6/reroll",
        json={"reason_type": "seed_only", "defect_class": "hard_defect", "ccu_cap": 5},
    )
    assert r_exceed.status_code == 422
    assert r_exceed.json()["reason"] == "reroll_limit_exceeded"

    # 2. quality profile shares the 1-rerun cap with speed.
    _seed_task_and_config(db, data_dir, "t_rr_qual", profile="quality")
    assert (
        client.post(
            "/api/tasks/t_rr_qual/shots/S6/reroll",
            json={"reason_type": "seed_only", "defect_class": "hard_defect", "ccu_cap": 5},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/tasks/t_rr_qual/shots/S6/reroll",
            json={"reason_type": "seed_only", "defect_class": "hard_defect", "ccu_cap": 5},
        ).json()["reason"]
        == "reroll_limit_exceeded"
    )

    # 3. standard profile allows up to 2 reruns.
    _seed_task_and_config(db, data_dir, "t_rr_std", profile="standard")
    r_s1 = client.post(
        "/api/tasks/t_rr_std/shots/S6/reroll",
        json={"reason_type": "seed_only", "defect_class": "hard_defect", "ccu_cap": 5},
    )
    assert r_s1.status_code == 200 and r_s1.json()["rerolls_remaining"] == 1
    r_s2 = client.post(
        "/api/tasks/t_rr_std/shots/S6/reroll",
        json={"reason_type": "seed_only", "defect_class": "qc_false_positive", "ccu_cap": 5},
    )
    assert r_s2.status_code == 200 and r_s2.json()["rerolls_remaining"] == 0
    r_s3 = client.post(
        "/api/tasks/t_rr_std/shots/S6/reroll",
        json={"reason_type": "seed_only", "defect_class": "hard_defect", "ccu_cap": 5},
    )
    assert r_s3.status_code == 422 and r_s3.json()["reason"] == "reroll_limit_exceeded"


def test_deliver_concat_bt709_ffprobe_and_bill_metrics(tmp_path: Path):
    """Verify unfinalized delivery blocking, real ffmpeg concat/upscale (768x1344->1080x1920),
    real ffprobe BT.709 color verification, contact sheet rendering, and billing summary fields.
    """
    data_dir, db, _, _, cfg, client = _build_env(tmp_path)
    ffmpeg_bin = resolve_media_bin("ffmpeg", cfg)
    ffprobe_bin = resolve_media_bin("ffprobe", cfg)
    assert ffmpeg_bin and ffprobe_bin

    _seed_task_and_config(db, data_dir, "t_deliv", profile="standard")

    # Seed run billing record and categorized shot reruns.
    db.create_task_run(
        {
            "id": "run_main_1",
            "task_id": "t_deliv",
            "mode": "real",
            "status": "done",
            "phase": "done",
            "ccu_cap": 10.0,
            "is_takeover": 0,
            "actual_ccu": 3.6,
            "actual_ccu_is_estimate": 0,
        }
    )
    db.create_shot_reroll(
        {"task_id": "t_deliv", "shot_id": "S6", "reason_type": "seed_only", "defect_class": "hard_defect", "status": "done"}
    )
    db.create_shot_reroll(
        {"task_id": "t_deliv", "shot_id": "S7", "reason_type": "seed_only", "defect_class": "qc_false_positive", "status": "done"}
    )

    batch_dir = data_dir / "tasks" / "t_deliv" / "outputs" / "standard_batch"
    for sid, srid, color in (("S6", "S6_101", "teal"), ("S7", "S7_202", "orange")):
        sdir = batch_dir / srid
        # Generate both raw_768x1344 and 9x16_1080x1920 so final delivery prefers raw for 9:16 crop/upscale.
        _make_test_mp4(ffmpeg_bin, sdir / f"{srid}_raw_768x1344.mp4", width=768, height=1344, frames=39, color=color)
        _make_test_mp4(ffmpeg_bin, sdir / f"{srid}_9x16_1080x1920.mp4", width=1080, height=1920, frames=39, color=color)
        save_json_utf8_no_bom(
            sdir / f"{srid}_meta.json",
            {"shot_run_id": srid, "shot_id": sid, "seed": 111, "frames": 39, "fps": 24, "elapsed_sec": 42.0},
        )

    save_json_utf8_no_bom(
        batch_dir / "qc_and_preview_summary.json",
        {"batch_name": "standard_batch", "phase_timings_sec": {"bootstrap_wall_sec": 310.0}},
    )

    # Finalize only S6 first; delivery must reject until all shots are finalized.
    client.put(
        "/api/tasks/t_deliv/shots/S6/checks",
        json={"selected_shot_run_id": "S6_101", "lip_sync": True, "tone_emotion": True, "motion_feel": True},
    )
    assert client.post("/api/tasks/t_deliv/shots/S6/finalize", json={}).status_code == 200
    r_half = client.post("/api/tasks/t_deliv/deliver", json={})
    assert r_half.status_code == 422
    assert r_half.json()["reason"] == "shots_not_all_finalized"

    # Finalize S7 as well.
    client.put(
        "/api/tasks/t_deliv/shots/S7/checks",
        json={"selected_shot_run_id": "S7_202", "lip_sync": True, "tone_emotion": True, "motion_feel": True},
    )
    assert client.post("/api/tasks/t_deliv/shots/S7/finalize", json={}).status_code == 200

    # Assemble delivery.
    r_deliv = client.post("/api/tasks/t_deliv/deliver", json={})
    assert r_deliv.status_code == 200, r_deliv.text
    deliv = r_deliv.json()["delivery"]
    assert deliv["delivered"] is True
    assert deliv["bt709_verified"] is True
    assert deliv["preview_sha256"]
    assert deliv["final_9x16_sha256"]
    assert deliv["contact_sheet_url"] == "/api/tasks/t_deliv/delivery-media/contact_sheet"

    # Probe actual output with ffprobe to confirm 1080x1920, 24fps, and BT.709 color tags.
    final_mp4 = data_dir / "tasks" / "t_deliv" / "outputs" / "delivery" / "final_delivery_9x16_1080x1920.mp4"
    probe_out = json.loads(
        subprocess.check_output(
            [ffprobe_bin, "-v", "quiet", "-print_format", "json", "-show_streams", str(final_mp4)],
            text=True,
        )
    )
    vstream = next(s for s in probe_out["streams"] if s["codec_type"] == "video")
    assert vstream["width"] == 1080 and vstream["height"] == 1920
    assert vstream["r_frame_rate"] == "24/1"
    assert vstream["color_space"] == "bt709"
    assert vstream["color_primaries"] == "bt709"
    assert vstream["color_transfer"] == "bt709"

    # Verify delivery media streaming (Range 206) and contact sheet JPEG dimensions.
    r_dl = client.get("/api/tasks/t_deliv/delivery-media/final_9x16", headers={"Range": "bytes=0-255"})
    assert r_dl.status_code == 206
    assert len(r_dl.content) == 256

    r_sheet = client.get("/api/tasks/t_deliv/delivery-media/contact_sheet")
    assert r_sheet.status_code == 200
    with Image.open(io.BytesIO(r_sheet.content)) as im:
        assert im.width > 1000 and im.height > 300

    # Verify bill breakdown accuracy.
    qc_after = client.get("/api/tasks/t_deliv/qc").json()
    bill = qc_after["bill"]
    assert bill["ccu_cap"] == 10.0
    assert bill["prep_duration_sec"] == 310.0
    assert len(bill["shot_durations"]) == 2
    assert bill["rerolls_hard_defect"] == 1
    assert bill["rerolls_qc_false_positive"] == 1
    assert bill["bill_pending_stop"] is False
    assert bill["actual_ccu"] == 3.6
    assert bill["actual_ccu_is_estimate"] is False
    assert bill["finalized_shot_count"] == 2
    assert bill["unit_cost_per_shot"] == 1.8
    assert bill["unit_cost_is_estimate"] is False


def test_bill_pending_stop_and_takeover_estimate(tmp_path: Path):
    """Verify bill_pending_stop=True while running/awaiting settlement, takeover estimate tagging,
    and settled historical reconciliation lookups.
    """
    data_dir, db, _, _, _, client = _build_env(tmp_path)
    _seed_task_and_config(db, data_dir, "t_bill_wait", status="running")
    db.create_task_run(
        {
            "id": "run_wait",
            "task_id": "t_bill_wait",
            "mode": "real",
            "status": "running",
            "phase": "running",
            "ccu_cap": 8.0,
            "is_takeover": 0,
            "actual_ccu": None,
        }
    )
    qc_wait = client.get("/api/tasks/t_bill_wait/qc").json()
    assert qc_wait["bill"]["bill_pending_stop"] is True
    assert qc_wait["bill"]["actual_ccu"] is None

    # Completed takeover run marks actual_ccu_is_estimate=1 and zero prep time.
    _seed_task_and_config(db, data_dir, "t_bill_tk", status="done")
    db.create_task_run(
        {
            "id": "run_tk",
            "task_id": "t_bill_tk",
            "mode": "real",
            "status": "done",
            "phase": "done",
            "ccu_cap": 8.0,
            "is_takeover": 1,
            "actual_ccu": 2.68,
            "actual_ccu_is_estimate": 1,
        }
    )
    qc_tk = client.get("/api/tasks/t_bill_tk/qc").json()
    assert qc_tk["bill"]["bill_pending_stop"] is False
    assert qc_tk["bill"]["actual_ccu"] == 2.68
    assert qc_tk["bill"]["actual_ccu_is_estimate"] is True
    assert qc_tk["bill"]["prep_duration_sec"] == 0.0

    # Historical task with residual phase='stopping' and actual_ccu=None, but completed post_stop_checks
    # and ledger entry -> must not misreport bill_pending_stop=True and must return reconciled CCU.
    _seed_task_and_config(db, data_dir, "t_bill_hist", status="completed")
    db.create_task_run(
        {
            "id": "run_hist_1",
            "task_id": "t_bill_hist",
            "mode": "real",
            "status": "completed",
            "phase": "stopping",
            "session_name": "h3-hist-001",
            "ccu_cap": 8.0,
            "is_takeover": 0,
            "actual_ccu": None,
        }
    )
    chk_id = db.create_post_stop_check(
        shutdown_job_id="sj_hist_1",
        session_name="h3-hist-001",
        endpoint="ep-1",
        accelerator="G4",
        started_at="2026-11-15T09:00:00+08:00",
        stopped_at="2026-11-15T09:18:00+08:00",
        verified_zero_at="2026-11-15T09:18:30+08:00",
        due_at="2026-11-15T09:21:30+08:00",
        wait_sec=180.0,
        baseline_balance_ccu=500.0,
    )
    db.update_post_stop_check(
        chk_id,
        status="completed",
        settled_balance_ccu=497.32,
        delta_ccu=2.68,
        ccu_is_estimate=0,
        force_estimate=0,
        ledger_id="L-hist-001",
    )
    db.insert_ledger_entry(
        entry_id="L-hist-001",
        date="2026-11-15",
        project="Historical Task",
        machine="G4",
        session="h3-hist-001",
        ccu=2.68,
        ccu_is_estimate=False,
    )
    qc_hist = client.get("/api/tasks/t_bill_hist/qc").json()
    assert qc_hist["bill"]["bill_pending_stop"] is False
    assert qc_hist["bill"]["actual_ccu"] == 2.68
    assert qc_hist["bill"]["actual_ccu_is_estimate"] is False

    # Single-session ledger entry alone (without post_stop_checks) also resolves without pending flag.
    _seed_task_and_config(db, data_dir, "t_bill_led", status="completed")
    db.create_task_run(
        {
            "id": "run_led_1",
            "task_id": "t_bill_led",
            "mode": "real",
            "status": "completed",
            "phase": "stopping",
            "session_name": "h3-led-002",
            "ccu_cap": 8.0,
            "is_takeover": 0,
            "actual_ccu": None,
        }
    )
    db.insert_ledger_entry(
        entry_id="L-hist-002",
        date="2026-11-15",
        project="Historical Ledger Task",
        machine="G4",
        session="h3-led-002",
        ccu=3.15,
        ccu_is_estimate=True,
    )
    qc_led = client.get("/api/tasks/t_bill_led/qc").json()
    assert qc_led["bill"]["bill_pending_stop"] is False
    assert qc_led["bill"]["actual_ccu"] == 3.15
    assert qc_led["bill"]["actual_ccu_is_estimate"] is True

    # Genuinely awaiting the 180s post-stop reconciliation window (post_stop_checks still pending) -> stays True.
    _seed_task_and_config(db, data_dir, "t_bill_chk_wait", status="completed")
    db.create_task_run(
        {
            "id": "run_chk_wait",
            "task_id": "t_bill_chk_wait",
            "mode": "real",
            "status": "completed",
            "phase": "waiting_post_stop",
            "session_name": "h3-wait-003",
            "ccu_cap": 8.0,
            "is_takeover": 0,
            "actual_ccu": None,
        }
    )
    db.create_post_stop_check(
        shutdown_job_id="sj_wait_3",
        session_name="h3-wait-003",
        endpoint="ep-3",
        accelerator="G4",
        started_at="2026-11-15T11:00:00+08:00",
        stopped_at="2026-11-15T11:10:00+08:00",
        verified_zero_at="2026-11-15T11:10:30+08:00",
        due_at="2026-11-15T11:13:30+08:00",
        wait_sec=180.0,
        baseline_balance_ccu=490.0,
    )
    qc_chk_wait = client.get("/api/tasks/t_bill_chk_wait/qc").json()
    assert qc_chk_wait["bill"]["bill_pending_stop"] is True
    assert qc_chk_wait["bill"]["actual_ccu"] is None


def test_create_app_real_taskmanager_reroll_and_review_route(tmp_path: Path) -> None:
    """End-to-end integration test covering create_app, TaskManager(mode='mock'), /review HTML,
    write-guard middleware, single-shot rerun, finalization pruning, and BT.709 delivery.
    """
    media_cfg = _resolve_test_media_cfg()
    ff_bin = resolve_media_bin("ffmpeg", media_cfg)
    assert ff_bin, "Full local ffmpeg binary is required for BT.709 delivery integration test"

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    fake_h3 = tmp_path / "fake_h3"
    fake_h3.mkdir(parents=True, exist_ok=True)
    (fake_h3 / "g4_bootstrap_and_comfy.py").write_text(
        "import sys\nprint('verify-config ok')\nsys.exit(0)\n",
        encoding="utf-8",
    )
    (fake_h3 / "run_video_pipeline.py").write_text(
        "import sys\nprint('dry-run ok')\nsys.exit(0)\n",
        encoding="utf-8",
    )

    save_json_utf8_no_bom(
        data_dir / "panel_config.json",
        {
            "host_alias": "test-node",
            "h3_dir": str(fake_h3),
            "ffmpeg_exe": media_cfg.get("ffmpeg_exe", ff_bin),
            "ffprobe_exe": media_cfg.get("ffprobe_exe", resolve_media_bin("ffprobe", media_cfg)),
        },
    )

    base_url = "http://127.0.0.1:8710"
    write_headers = {"Origin": base_url, "X-Colab-Panel": "1"}
    app = create_app(
        mode="mock",
        data_dir=str(data_dir),
        db_path=str(data_dir / "panel_mock.db"),
        seed_path=str(tmp_path / "missing_seed.json"),
        startup_usage=False,
    )

    shots_defs = [
        {
            "shot_id": "S6",
            "speaker": "B",
            "frames": 73,
            "seeds": [2026110607],
            "ref_images": ["ref_a.jpg"],
            "binding_notes": "<Picture 1>=ref_a.jpg (<Subject 1>)",
            "prompt": "Host: <d>[English]Look.</d>",
        },
        {
            "shot_id": "S7",
            "speaker": "A",
            "frames": 73,
            "seeds": [2026110608],
            "ref_images": ["ref_a.jpg"],
            "binding_notes": "<Picture 1>=ref_a.jpg (<Subject 1>)",
            "prompt": "Guest: <d>[English]Nice.</d>",
        },
    ]

    with TestClient(app, base_url=base_url) as client:
        panel = app.state.panel
        panel.tasks.mock_shot_delay_sec = 0.02

        # 1. /review HTML page is served.
        r_page = client.get("/review")
        assert r_page.status_code == 200
        assert "text/html" in r_page.headers.get("content-type", "")
        assert "review.js" in r_page.text

        # 2. Seed a completed task with real 73-frame test MP4 outputs.
        _seed_task_and_config(panel.db, data_dir, "t_e2e_app", status="completed", shots_defs=shots_defs)
        batch_dir = data_dir / "tasks" / "t_e2e_app" / "outputs" / "speed_20261115-120000"
        takes_meta = []
        for sid, run_id, color in (
            ("S6", "S6_2026110601", "blue"),
            ("S6", "S6_2026110602", "green"),
            ("S7", "S7_2026110601", "red"),
        ):
            r_dir = batch_dir / run_id
            _make_test_mp4(ff_bin, r_dir / "raw_768x1344.mp4", width=768, height=1344, frames=73, color=color)
            _make_test_mp4(
                ff_bin,
                r_dir / f"{run_id}_9x16_1080x1920.mp4",
                width=1080,
                height=1920,
                frames=73,
                color=color,
            )
            for tag, rgb in (("start", (30, 80, 160)), ("mid", (35, 85, 165)), ("end", (32, 82, 162))):
                _make_jpg(r_dir / "qc_frames" / f"{run_id}_{tag}.jpg", rgb)
            takes_meta.append(
                {
                    "shot_id": sid,
                    "shot_run_id": run_id,
                    "batch_name": "speed_20261115-120000",
                    "expected_frames": 73,
                    "actual_frames": 73,
                    "frames_ok": True,
                    "resolution": "1080x1920",
                    "fps": 24.0,
                    "burned_subtitle": False,
                    "silencedetect_lines": ["silence_start: 2.48 | silence_end: 3.04 | silence_duration: 0.56"],
                    "duration_sec": 3.04,
                }
            )
        save_json_utf8_no_bom(
            batch_dir / "qc_and_preview_summary.json",
            {"batch_name": "speed_20261115-120000", "shots": takes_meta},
        )

        # 3. Write-guard middleware rejects mutating requests missing Origin / X-Colab-Panel with 403.
        r_unauth = client.put(
            "/api/tasks/t_e2e_app/shots/S6/checks",
            json={"selected_shot_run_id": "S6_2026110602", "lip_sync": True, "tone_emotion": True, "motion_feel": True},
        )
        assert r_unauth.status_code == 403

        # 4. QC scan succeeds and computes estimated_ccu via the real TaskManager.
        r_qc = client.get("/api/tasks/t_e2e_app/qc")
        assert r_qc.status_code == 200
        qc_body = r_qc.json()
        assert len(qc_body["shots"]) == 2
        s6_entry = next(item for item in qc_body["shots"] if item["shot_id"] == "S6")
        assert len(s6_entry["takes"]) == 2
        assert qc_body["bill"]["estimated_ccu"] is not None and qc_body["bill"]["estimated_ccu"] > 0
        assert qc_body["bill"]["estimated_is_estimate"] is True

        # 5. Execute single-shot rerun through real TaskManager(mode="mock"): upload ref + self-check + budget approval.
        png_buf = io.BytesIO()
        Image.new("RGB", (64, 64), (20, 120, 210)).save(png_buf, format="PNG")
        r_rr = client.post(
            "/api/tasks/t_e2e_app/shots/S6/reroll",
            headers=write_headers,
            data={
                "reason_type": "bad_ref_image",
                "defect_class": "hard_defect",
                "ccu_cap": "8.0",
                "fix_note": "Replace with sharper front-facing reference image",
            },
            files={"ref_image_file": ("better_ref.png", png_buf.getvalue(), "image/png")},
        )
        assert r_rr.status_code == 200, r_rr.text
        rr_body = r_rr.json()
        assert rr_body["ok"] is True
        run_id = rr_body["run_id"]
        reroll_id = rr_body["reroll_id"]
        assert run_id

        deadline = time.monotonic() + 8.0
        final_run: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            final_run = panel.db.get_task_run(run_id)
            if final_run and final_run["status"] in ("completed", "failed", "aborted"):
                break
            time.sleep(0.05)

        assert final_run is not None
        assert final_run["status"] == "completed", f"mock reroll run ended abnormally: {final_run}"
        assert final_run["mode"] == "mock"
        assert final_run["shot_reroll_id"] == reroll_id
        assert panel.db.get_task("t_e2e_app")["status"] == "completed"

        updated_cfg = json.loads((data_dir / "tasks" / "t_e2e_app" / "project_config.json").read_text(encoding="utf-8"))
        s6_cfg = next(s for s in updated_cfg["shots"] if s["shot_id"] == "S6")
        assert len(s6_cfg["ref_images"]) == 1 and s6_cfg["ref_images"][0] != "ref_a.jpg"
        assert s6_cfg["seeds"] == [rr_body["new_seed"]]

        qc_after_rr = client.get("/api/tasks/t_e2e_app/qc").json()
        assert qc_after_rr["bill"]["estimated_ccu"] is not None and qc_after_rr["bill"]["estimated_ccu"] > 0
        assert qc_after_rr["bill"]["bill_pending_stop"] is False

        # 6. Complete human checks, finalize & prune unselected takes, assemble BT.709 delivery, check review overview.
        assert (
            client.put(
                "/api/tasks/t_e2e_app/shots/S6/checks",
                headers=write_headers,
                json={"selected_shot_run_id": "S6_2026110602", "lip_sync": True, "tone_emotion": True, "motion_feel": True},
            ).status_code
            == 200
        )
        r_fin_s6 = client.post("/api/tasks/t_e2e_app/shots/S6/finalize", headers=write_headers)
        assert r_fin_s6.status_code == 200
        assert "S6_2026110601" in r_fin_s6.json()["pruned_run_ids"]
        assert not (batch_dir / "S6_2026110601").exists()
        assert (batch_dir / "S6_2026110602").is_dir()

        assert (
            client.put(
                "/api/tasks/t_e2e_app/shots/S7/checks",
                headers=write_headers,
                json={"selected_shot_run_id": "S7_2026110601", "lip_sync": True, "tone_emotion": True, "motion_feel": True},
            ).status_code
            == 200
        )
        assert client.post("/api/tasks/t_e2e_app/shots/S7/finalize", headers=write_headers).status_code == 200

        r_deliv = client.post("/api/tasks/t_e2e_app/deliver", headers=write_headers)
        assert r_deliv.status_code == 200, r_deliv.text
        deliv_obj = r_deliv.json()["delivery"]
        assert deliv_obj["delivered"] is True
        assert deliv_obj["bt709_verified"] is True
        assert deliv_obj["final_9x16_sha256"]
        assert deliv_obj["preview_sha256"]

        r_media = client.get("/api/tasks/t_e2e_app/delivery-media/final_9x16")
        assert r_media.status_code == 200
        assert "video/mp4" in r_media.headers.get("content-type", "")

        r_ov = client.get("/api/review/overview")
        assert r_ov.status_code == 200
        ov_items = r_ov.json()["items"]
        e2e_item = next(item for item in ov_items if item["task_id"] == "t_e2e_app")
        assert e2e_item["delivery_ready"] is True
        assert e2e_item["delivered"] is True
        assert e2e_item["bt709_verified"] is True


def test_silent_shot_not_judged_as_dialogue_truncation(tmp_path: Path) -> None:
    """Shots without dialogue and empty silencedetect_lines must never be misclassified as truncated dialogue."""
    data_dir, db, _, _, cfg, client = _build_env(tmp_path)
    ffmpeg_bin = resolve_media_bin("ffmpeg", cfg)
    assert ffmpeg_bin, "Full ffmpeg binary is required to run this test"

    _seed_task_and_config(
        db,
        data_dir,
        "t_silent_qc",
        shots_defs=[
            {
                "shot_id": "S1",
                "speaker": "A",
                "frames": 39,
                "seeds": [101],
                "ref_images": ["ref_a.jpg"],
                "prompt": "Establishing shot: ocean waves rolling onto the shore with ambient sound.",
                "dialogue_text": "",
            }
        ],
    )

    batch_dir = data_dir / "tasks" / "t_silent_qc" / "outputs" / "speed_20261116-100000"
    s1_dir = batch_dir / "S1_100"
    _make_test_mp4(ffmpeg_bin, s1_dir / "S1_100_9x16_1080x1920.mp4", width=1080, height=1920, frames=39, color="blue")
    save_json_utf8_no_bom(
        s1_dir / "S1_100_meta.json",
        {
            "shot_run_id": "S1_100",
            "shot_id": "S1",
            "seed": 101,
            "frames": 39,
            "fps": 24,
            "elapsed_sec": 12.0,
            "completed_at_utc": "2026-11-16T01:00:00Z",
        },
    )
    save_json_utf8_no_bom(
        batch_dir / "qc_and_preview_summary.json",
        {
            "batch_name": "speed_20261116-100000",
            "qc_reports": [
                {
                    "shot_run_id": "S1_100",
                    "shot_id": "S1",
                    "expected_frames": 39,
                    "actual_frames": 39,
                    "frames_17k_plus_5_ok": True,
                    "resolution": "1080x1920",
                    "resolution_ok": True,
                    "silencedetect_lines": [],
                }
            ],
        },
    )

    resp = client.get("/api/tasks/t_silent_qc/qc")
    assert resp.status_code == 200, resp.text
    shots_by_id = {s["shot_id"]: s for s in resp.json()["shots"]}
    s1 = shots_by_id["S1"]
    assert s1["dialogue"] == ""
    assert len(s1["takes"]) == 1
    audio_check = s1["takes"][0]["qc_checks"]["audio_truncation"]
    assert audio_check["ok"] is True
    assert audio_check["status"] != "suspected"
    assert audio_check["label"] == "No dialogue or audio unmeasured"


def test_review_dialogue_unpacks_language_tag_and_clean_title(tmp_path: Path) -> None:
    """Review QC payload unpacks dialogue and dialogue_lang cleanly without leaking spoken lines into title or speaker."""
    data_dir, db, _, _, _, client = _build_env(tmp_path)
    _seed_task_and_config(
        db,
        data_dir,
        "t_dlg_unpack",
        shots_defs=[
            {
                "shot_id": "S1",
                "speaker": "A",
                "frames": 39,
                "seeds": [101],
                "ref_images": ["ref_a.jpg"],
                "prompt": "Actor A smiles at the camera: <d>[English]Hello</d>",
            },
            {
                "shot_id": "S2",
                "frames": 39,
                "seeds": [102],
                "ref_images": ["ref_a.jpg"],
                "prompt": "Unnamed narrator voiceover: <d>[English]Hello</d>",
            },
        ],
    )

    resp = client.get("/api/tasks/t_dlg_unpack/qc")
    assert resp.status_code == 200, resp.text
    shots_by_id = {s["shot_id"]: s for s in resp.json()["shots"]}

    s1 = shots_by_id["S1"]
    assert s1["dialogue"] == "Hello"
    assert s1["dialogue"] != "[English]"
    assert s1["dialogue_lang"] == "[English]"
    assert "Hello" not in s1["title"]
    assert s1["speaker"] == "A"
    assert s1["speaker"] != "Hello"

    s2 = shots_by_id["S2"]
    assert s2["dialogue"] == "Hello"
    assert s2["dialogue"] != "[English]"
    assert s2["dialogue_lang"] == "[English]"
    assert "Hello" not in s2["title"]
    assert s2["speaker"] is None
    assert s2["speaker"] != "Hello"
