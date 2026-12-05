"""Edge-case tests for QC locking, safe reference uploads, speed rerun policy,
48kHz audio normalization gate, seed display, and FFmpeg environment allowlists.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from panel import qc as qc_mod
from panel.config import resolve_media_bin
from panel.tasks import TaskError, save_json_utf8_no_bom
from tests import test_qc as qc_helpers


def _make_silent_video_mp4(
    ffmpeg_bin: str,
    out_mp4: Path,
    *,
    width: int = 1080,
    height: int = 1920,
    frames: int = 39,
    fps: int = 24,
    color: str = "green",
) -> None:
    """Generate a video-only MP4 (-an, 24fps) with real ffmpeg."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    dur = frames / float(fps)
    cmd = [
        ffmpeg_bin,
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s={width}x{height}:r={fps}:d={dur:.3f}",
        "-an",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(fps),
        "-frames:v",
        str(frames),
        str(out_mp4),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg silent mp4 failed: {res.stderr}")


def _make_32k_audio_mp4(
    ffmpeg_bin: str,
    out_mp4: Path,
    *,
    width: int = 1080,
    height: int = 1920,
    frames: int = 39,
    fps: int = 24,
    color: str = "blue",
) -> None:
    """Generate a 24fps test MP4 with a 32kHz mono audio track via real ffmpeg."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    dur = frames / float(fps)
    cmd = [
        ffmpeg_bin,
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s={width}x{height}:r={fps}:d={dur:.3f}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=32000:duration={dur:.3f}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(fps),
        "-frames:v",
        str(frames),
        "-c:a",
        "aac",
        "-ar",
        "32000",
        "-ac",
        "1",
        str(out_mp4),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg 32k mp4 failed: {res.stderr}")


def _probe_audio_stream(ffprobe_bin: str, media_path: Path) -> dict[str, Any]:
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=codec_name,sample_rate,channels,channel_layout",
        "-of",
        "json",
        str(media_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, f"ffprobe failed: {res.stderr}"
    payload = json.loads(res.stdout or "{}")
    streams = payload.get("streams") or []
    return streams[0] if streams else {}


def _seed_two_shot_outputs(
    media_cfg: dict[str, Any],
    data_dir: Path,
    task_id: str,
    *,
    s6_32k_audio: bool = False,
    s7_silent: bool = False,
    s6_seed: int | None = 12345,
    s7_seed: int | None = 67890,
) -> tuple[Path, Path]:
    """Seed S6_v1 and S7_v1 outputs under data/tasks/{tid}/outputs/standard_batch."""
    ffmpeg_bin = resolve_media_bin("ffmpeg", media_cfg)
    assert ffmpeg_bin, "No usable ffmpeg executable found"
    batch_dir = data_dir / "tasks" / task_id / "outputs" / "standard_batch"
    batch_dir.mkdir(parents=True, exist_ok=True)

    s6_dir = batch_dir / "S6_v1"
    s7_dir = batch_dir / "S7_v1"
    s6_mp4 = s6_dir / "S6_v1_9x16_1080x1920.mp4"
    s7_mp4 = s7_dir / "S7_v1_9x16_1080x1920.mp4"

    if s6_32k_audio:
        _make_32k_audio_mp4(ffmpeg_bin, s6_mp4, color="blue")
    else:
        qc_helpers._make_test_mp4(ffmpeg_bin, s6_mp4, width=1080, height=1920, frames=39, color="blue")

    if s7_silent:
        _make_silent_video_mp4(ffmpeg_bin, s7_mp4, color="green")
    else:
        qc_helpers._make_test_mp4(ffmpeg_bin, s7_mp4, width=1080, height=1920, frames=39, color="green")

    meta6: dict[str, Any] = {
        "shot_run_id": "S6_v1",
        "shot_id": "S6",
        "frames": 39,
        "fps": 24,
        "elapsed_sec": 12.0,
        "completed_at_utc": "2026-11-15T09:00:00Z",
    }
    if s6_seed is not None:
        meta6["seed"] = s6_seed
    save_json_utf8_no_bom(s6_dir / "S6_v1_meta.json", meta6)

    meta7: dict[str, Any] = {
        "shot_run_id": "S7_v1",
        "shot_id": "S7",
        "frames": 39,
        "fps": 24,
        "elapsed_sec": 11.0,
        "completed_at_utc": "2026-11-15T09:01:00Z",
    }
    if s7_seed is not None:
        meta7["seed"] = s7_seed
    save_json_utf8_no_bom(s7_dir / "S7_v1_meta.json", meta7)

    save_json_utf8_no_bom(
        batch_dir / "qc_and_preview_summary.json",
        {"batch_name": "standard_batch", "phase_timings_sec": {"bootstrap_wall_sec": 120.0}},
    )
    return s6_mp4, s7_mp4


def _pass_shot_checks(client: Any, task_id: str, shot_id: str, shot_run_id: str) -> None:
    r = client.put(
        f"/api/tasks/{task_id}/shots/{shot_id}/checks",
        json={
            "selected_shot_run_id": shot_run_id,
            "lip_sync": True,
            "tone_emotion": True,
            "motion_feel": True,
        },
    )
    assert r.status_code == 200, r.text


@pytest.mark.parametrize(
    "active_state",
    ["queued", "starting", "preparing", "running", "pausing", "stopping"],
)
def test_qc_active_run_blocks_finalize_and_deliver(
    tmp_path: Path, active_state: str
) -> None:
    """When any task_run is in an active state, finalize and deliver must reject with HTTP 409."""
    media_cfg = qc_helpers._resolve_test_media_cfg()
    data_dir, db, _tasks, _power, _cfg, client = qc_helpers._build_env(tmp_path)
    tid = f"t_lock_{active_state}"
    qc_helpers._seed_task_and_config(db, data_dir, tid, profile="standard", status="done")
    _seed_two_shot_outputs(media_cfg, data_dir, tid)
    _pass_shot_checks(client, tid, "S6", "S6_v1")
    _pass_shot_checks(client, tid, "S7", "S7_v1")

    run = db.create_task_run(
        {"task_id": tid, "mode": "real", "status": active_state, "phase": "running"}
    )
    assert run["status"] == active_state

    resp_fin = client.post(f"/api/tasks/{tid}/shots/S6/finalize", json={})
    assert resp_fin.status_code == 409
    fin_body = resp_fin.json()
    assert fin_body.get("reason") == "active_run_in_progress"
    assert (
        "Wait for the active task or rerun to finish or stop before finalizing or assembling delivery"
        in fin_body.get("error", "")
    )

    resp_deliv = client.post(f"/api/tasks/{tid}/deliver", json={})
    assert resp_deliv.status_code == 409
    deliv_body = resp_deliv.json()
    assert deliv_body.get("reason") == "active_run_in_progress"
    assert (
        "Wait for the active task or rerun to finish or stop before finalizing or assembling delivery"
        in deliv_body.get("error", "")
    )


def test_qc_task_status_lock_and_terminal_stopping_phase_allowed(
    tmp_path: Path,
) -> None:
    """Task-level running/stopping returns 409, while historical completed runs with phase='stopping' are allowed."""
    media_cfg = qc_helpers._resolve_test_media_cfg()
    data_dir, db, _tasks, _power, _cfg, client = qc_helpers._build_env(tmp_path)

    # 1) task.status="running" blocks both finalize and deliver with 409.
    tid_running = "t_task_running"
    qc_helpers._seed_task_and_config(
        db, data_dir, tid_running, profile="standard", status="running"
    )
    _seed_two_shot_outputs(media_cfg, data_dir, tid_running)
    _pass_shot_checks(client, tid_running, "S6", "S6_v1")
    r1 = client.post(f"/api/tasks/{tid_running}/shots/S6/finalize", json={})
    assert r1.status_code == 409
    assert r1.json().get("reason") == "active_run_in_progress"
    r1_deliv = client.post(f"/api/tasks/{tid_running}/deliver", json={})
    assert r1_deliv.status_code == 409
    assert r1_deliv.json().get("reason") == "active_run_in_progress"

    # 2) task.status="stopping" blocks finalize with 409.
    tid_stopping = "t_task_stopping"
    qc_helpers._seed_task_and_config(
        db, data_dir, tid_stopping, profile="standard", status="stopping"
    )
    _seed_two_shot_outputs(media_cfg, data_dir, tid_stopping)
    _pass_shot_checks(client, tid_stopping, "S6", "S6_v1")
    r_stop = client.post(f"/api/tasks/{tid_stopping}/shots/S6/finalize", json={})
    assert r_stop.status_code == 409
    assert r_stop.json().get("reason") == "active_run_in_progress"

    # 3) task.status="done" with a legacy run(status="completed", phase="stopping") is allowed to finalize.
    tid_hist = "t_hist_stopping"
    qc_helpers._seed_task_and_config(
        db, data_dir, tid_hist, profile="standard", status="done"
    )
    _seed_two_shot_outputs(media_cfg, data_dir, tid_hist)
    _pass_shot_checks(client, tid_hist, "S6", "S6_v1")
    db.create_task_run(
        {"task_id": tid_hist, "mode": "real", "status": "completed", "phase": "stopping"}
    )

    r2 = client.post(f"/api/tasks/{tid_hist}/shots/S6/finalize", json={})
    assert r2.status_code == 200, r2.text
    assert r2.json().get("ok") is True


def test_qc_upload_unique_filename_and_rollback_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uploading a reference image with an existing name never overwrites the original, and rerun failures clean up the new file."""
    media_cfg = qc_helpers._resolve_test_media_cfg()
    data_dir, db, tasks, _power, _cfg, client = qc_helpers._build_env(
        tmp_path, takeover_active=True
    )
    tid = "t_upload_uniq"
    cfg_path = qc_helpers._seed_task_and_config(
        db, data_dir, tid, profile="standard", status="done"
    )
    _seed_two_shot_outputs(media_cfg, data_dir, tid)

    assets_dir = data_dir / "tasks" / tid / "assets"
    orig_ref = assets_dir / "ref_a.jpg"
    orig_sha = hashlib.sha256(orig_ref.read_bytes()).hexdigest()

    buf = io.BytesIO()
    Image.new("RGB", (48, 48), (10, 200, 30)).save(buf, format="PNG")
    new_upload_bytes = buf.getvalue()

    # 1) TaskError rolls back and removes the newly uploaded file.
    tasks.reroll_error = TaskError("colab_oom", "Simulated GPU out-of-memory failure", 500)
    resp_err1 = client.post(
        f"/api/tasks/{tid}/shots/S6/reroll",
        data={
            "reason_type": "bad_ref_image",
            "defect_class": "hard_defect",
            "ccu_cap": "5",
        },
        files={"ref_image_file": ("ref_a.jpg", new_upload_bytes, "image/png")},
    )
    assert resp_err1.status_code == 500
    assert hashlib.sha256(orig_ref.read_bytes()).hexdigest() == orig_sha
    assert [p.name for p in assets_dir.iterdir()] == ["ref_a.jpg"]
    rerolls_after_err1 = db.list_shot_rerolls(tid, "S6")
    assert len(rerolls_after_err1) == 1
    assert rerolls_after_err1[0]["status"] == "rejected"

    # 2) Unhandled RuntimeError also rolls back and removes the newly uploaded file.
    tasks.reroll_error = None

    def _boom_reroll(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("unexpected disk crash")

    monkeypatch.setattr(tasks, "execute_shot_reroll", _boom_reroll)
    resp_err2 = client.post(
        f"/api/tasks/{tid}/shots/S6/reroll",
        data={
            "reason_type": "bad_ref_image",
            "defect_class": "hard_defect",
            "ccu_cap": "5",
        },
        files={"ref_image_file": ("ref_a.jpg", new_upload_bytes, "image/png")},
    )
    assert resp_err2.status_code == 500
    assert hashlib.sha256(orig_ref.read_bytes()).hexdigest() == orig_sha
    assert [p.name for p in assets_dir.iterdir()] == ["ref_a.jpg"]
    rerolls_after_err2 = db.list_shot_rerolls(tid, "S6")
    assert all(r["status"] == "rejected" for r in rerolls_after_err2)

    # 3) Normal execution generates a unique safe filename, updates project_config.json, and preserves ref_a.jpg.
    monkeypatch.undo()
    resp_ok = client.post(
        f"/api/tasks/{tid}/shots/S6/reroll",
        data={
            "reason_type": "bad_ref_image",
            "defect_class": "hard_defect",
            "ccu_cap": "5",
        },
        files={"ref_image_file": ("ref_a.jpg", new_upload_bytes, "image/png")},
    )
    assert resp_ok.status_code == 200, resp_ok.text
    body_ok = resp_ok.json()
    ref_name = body_ok["ref_image_name"]
    assert re.fullmatch(r"reroll_S6_[0-9a-f]{8}_ref_a\.jpg", ref_name), ref_name
    assert (assets_dir / ref_name).is_file()
    assert hashlib.sha256(orig_ref.read_bytes()).hexdigest() == orig_sha

    updated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    s6_cfg = next(s for s in updated_cfg["shots"] if s["shot_id"] == "S6")
    assert s6_cfg["ref_images"][0] == ref_name


def test_qc_speed_reroll_policy_and_ui_hints(tmp_path: Path) -> None:
    """Speed reruns are restricted to hard_defect (422 otherwise), and static HTML/JS expose the policy with zero hardcoded colors."""
    media_cfg = qc_helpers._resolve_test_media_cfg()
    data_dir, db, _tasks, _power, _cfg, client = qc_helpers._build_env(
        tmp_path, takeover_active=True
    )

    policy_msg = (
        "Speed rerun (speed profile) is reserved for hard defects such as glitches or "
        "anatomical distortion; use Standard rerun for all other cases."
    )

    # 1) Speed-profile task rejects qc_false_positive with 422.
    tid_speed = "t_speed_gate"
    qc_helpers._seed_task_and_config(
        db, data_dir, tid_speed, profile="speed", status="done"
    )
    _seed_two_shot_outputs(media_cfg, data_dir, tid_speed)

    r_block = client.post(
        f"/api/tasks/{tid_speed}/shots/S6/reroll",
        json={
            "reason_type": "seed_only",
            "defect_class": "qc_false_positive",
            "ccu_cap": 5,
        },
    )
    assert r_block.status_code == 422
    err = r_block.json()
    assert err.get("reason") == "speed_reroll_hard_defect_only"
    assert policy_msg in err.get("error", "")

    # Speed-profile task permits hard_defect.
    r_hard = client.post(
        f"/api/tasks/{tid_speed}/shots/S6/reroll",
        json={
            "reason_type": "seed_only",
            "defect_class": "hard_defect",
            "ccu_cap": 5,
        },
    )
    assert r_hard.status_code == 200, r_hard.text

    # 2) Standard-profile task explicitly requesting profile="speed" for non-hard defect is also rejected with 422.
    tid_std = "t_std_gate"
    qc_helpers._seed_task_and_config(
        db, data_dir, tid_std, profile="standard", status="done"
    )
    _seed_two_shot_outputs(media_cfg, data_dir, tid_std)

    r_std_speed_block = client.post(
        f"/api/tasks/{tid_std}/shots/S6/reroll",
        json={
            "reason_type": "seed_only",
            "defect_class": "qc_false_positive",
            "ccu_cap": 5,
            "profile": "speed",
        },
    )
    assert r_std_speed_block.status_code == 422
    assert r_std_speed_block.json().get("reason") == "speed_reroll_hard_defect_only"

    # Standard-profile rerun permits qc_false_positive.
    r_std_ok = client.post(
        f"/api/tasks/{tid_std}/shots/S6/reroll",
        json={
            "reason_type": "seed_only",
            "defect_class": "qc_false_positive",
            "ccu_cap": 5,
        },
    )
    assert r_std_ok.status_code == 200, r_std_ok.text

    # 3) Verify task_run.html and task_qc.js include the policy text and contain zero hardcoded colors.
    panel_dir = Path(__file__).resolve().parents[1] / "panel" / "static"
    html_text = (panel_dir / "task_run.html").read_text(encoding="utf-8")
    js_text = (panel_dir / "js" / "task_qc.js").read_text(encoding="utf-8")
    assert policy_msg in html_text
    assert policy_msg in js_text
    color_re = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(", re.I)
    assert not color_re.findall(html_text)
    assert not color_re.findall(js_text)


def test_qc_real_ffmpeg_concat_48khz_and_probe_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real ffmpeg normalizes mixed 32kHz and video-only (-an) clips to 48kHz stereo; non-48kHz output is blocked."""
    media_cfg = qc_helpers._resolve_test_media_cfg()
    ffprobe_bin = resolve_media_bin("ffprobe", media_cfg)
    assert ffprobe_bin, "No usable ffprobe executable found"
    data_dir, db, _tasks, _power, _cfg, client = qc_helpers._build_env(tmp_path)
    tid = "t_audio_48k"
    qc_helpers._seed_task_and_config(db, data_dir, tid, profile="standard", status="done")

    # S6 carries 32kHz mono audio; S7 is video-only (-an).
    s6_mp4, s7_mp4 = _seed_two_shot_outputs(
        media_cfg, data_dir, tid, s6_32k_audio=True, s7_silent=True
    )
    s6_probe = _probe_audio_stream(ffprobe_bin, s6_mp4)
    s7_probe = _probe_audio_stream(ffprobe_bin, s7_mp4)
    assert int(s6_probe.get("sample_rate") or 0) == 32000
    assert s7_probe == {}  # Confirm S7 truly has no audio stream.

    # Finalize S6 and S7.
    _pass_shot_checks(client, tid, "S6", "S6_v1")
    _pass_shot_checks(client, tid, "S7", "S7_v1")
    assert client.post(f"/api/tasks/{tid}/shots/S6/finalize", json={}).status_code == 200
    assert client.post(f"/api/tasks/{tid}/shots/S7/finalize", json={}).status_code == 200

    # Assemble delivery.
    resp_deliv = client.post(f"/api/tasks/{tid}/deliver", json={})
    assert resp_deliv.status_code == 200, resp_deliv.text
    deliv_body = resp_deliv.json()
    assert deliv_body.get("ok") is True

    # Confirm with real ffprobe that both final and preview MP4s have 48000Hz stereo audio.
    delivery_dir = data_dir / "tasks" / tid / "outputs" / "delivery"
    final_mp4 = delivery_dir / "final_delivery_9x16_1080x1920.mp4"
    preview_mp4 = delivery_dir / "preview_concat.mp4"
    assert final_mp4.is_file() and preview_mp4.is_file()

    final_astream = _probe_audio_stream(ffprobe_bin, final_mp4)
    preview_astream = _probe_audio_stream(ffprobe_bin, preview_mp4)
    assert int(final_astream.get("sample_rate") or 0) == 48000
    assert int(final_astream.get("channels") or 0) == 2
    assert int(preview_astream.get("sample_rate") or 0) == 48000

    summary = deliv_body["delivery"]["ffprobe_summary"]
    assert summary["audio_sample_rate"] == 48000

    # Verify non-48000Hz ffprobe result blocks delivery without persisting a delivery record.
    tid_bad = "t_audio_bad_sr"
    qc_helpers._seed_task_and_config(db, data_dir, tid_bad, profile="standard", status="done")
    _seed_two_shot_outputs(media_cfg, data_dir, tid_bad, s6_32k_audio=True, s7_silent=True)
    _pass_shot_checks(client, tid_bad, "S6", "S6_v1")
    _pass_shot_checks(client, tid_bad, "S7", "S7_v1")
    assert client.post(f"/api/tasks/{tid_bad}/shots/S6/finalize", json={}).status_code == 200
    assert client.post(f"/api/tasks/{tid_bad}/shots/S7/finalize", json={}).status_code == 200

    orig_ffprobe_media = qc_mod._ffprobe_media

    def _fake_non_48k(
        ffprobe_bin: str | None,
        media_path: Path,
        *,
        count_frames: bool = False,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        info = orig_ffprobe_media(
            ffprobe_bin, media_path, count_frames=count_frames, use_cache=use_cache
        )
        if media_path.name == "final_delivery_9x16_1080x1920.mp4":
            info = dict(info)
            info["audio_sample_rate"] = 32000
        return info

    monkeypatch.setattr(qc_mod, "_ffprobe_media", _fake_non_48k)
    resp_bad = client.post(f"/api/tasks/{tid_bad}/deliver", json={})
    assert resp_bad.status_code == 422
    assert resp_bad.json().get("reason") == "audio_sample_rate_verification_failed"
    assert db.latest_task_delivery(tid_bad) is None


def test_qc_and_review_overview_expose_seed_and_frontend_format(
    tmp_path: Path,
) -> None:
    """/api/tasks/{tid}/qc and /api/review/overview expose real take seeds (or None when unrecorded)
    and task_qc.js includes matching English version/seed labels.
    """
    media_cfg = qc_helpers._resolve_test_media_cfg()
    ffmpeg_bin = resolve_media_bin("ffmpeg", media_cfg)
    assert ffmpeg_bin, "No usable ffmpeg executable found"
    data_dir, db, _tasks, _power, _cfg, client = qc_helpers._build_env(tmp_path)
    tid = "t_seed_show"
    qc_helpers._seed_task_and_config(db, data_dir, tid, profile="standard", status="done")
    _seed_two_shot_outputs(
        media_cfg, data_dir, tid, s6_seed=987654, s7_seed=None
    )

    # Add a second take for S6 with no recorded seed (non-numeric suffix confirms no fabricated fallback).
    s6_v2_dir = data_dir / "tasks" / tid / "outputs" / "standard_batch" / "S6_v2"
    qc_helpers._make_test_mp4(
        ffmpeg_bin,
        s6_v2_dir / "S6_v2_9x16_1080x1920.mp4",
        width=1080,
        height=1920,
        frames=39,
        color="yellow",
    )
    save_json_utf8_no_bom(
        s6_v2_dir / "S6_v2_meta.json",
        {
            "shot_run_id": "S6_v2",
            "shot_id": "S6",
            "frames": 39,
            "fps": 24,
            "seed": None,
            "completed_at_utc": "2026-11-15T09:05:00Z",
        },
    )

    # Check /api/tasks/{tid}/qc.
    r_qc = client.get(f"/api/tasks/{tid}/qc")
    assert r_qc.status_code == 200, r_qc.text
    shots = {s["shot_id"]: s for s in r_qc.json()["shots"]}
    s6_takes = {t["version"]: t for t in shots["S6"]["takes"]}
    assert s6_takes[1]["seed"] == 987654
    assert s6_takes[2]["seed"] is None
    assert shots["S7"]["takes"][0]["seed"] is None

    # Check /api/review/overview.
    r_ov = client.get("/api/review/overview")
    assert r_ov.status_code == 200, r_ov.text
    ov_item = next(item for item in r_ov.json()["items"] if item["task_id"] == tid)
    ov_shots = {s["shot_id"]: s for s in ov_item["shots"]}
    assert ov_shots["S6"]["current_version"] == 2
    assert ov_shots["S6"]["current_seed"] is None
    ov_s6_takes = {t["version"]: t for t in ov_shots["S6"]["takes"]}
    assert ov_s6_takes[1]["seed"] == 987654
    assert ov_s6_takes[2]["seed"] is None
    assert ov_shots["S7"]["current_seed"] is None

    # Verify task_qc.js includes version prefix and missing-seed placeholder.
    panel_dir = Path(__file__).resolve().parents[1] / "panel" / "static"
    js_text = (panel_dir / "js" / "task_qc.js").read_text(encoding="utf-8")
    assert "seed not recorded" in js_text
    assert "Version " in js_text


def test_resolve_test_media_cfg_isolated_without_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without data/panel_config.json, _resolve_test_media_cfg writes back resolved ffmpeg_exe and ffprobe_exe."""
    iso_repo = tmp_path / "iso_repo"
    iso_repo.mkdir(parents=True, exist_ok=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    ff = bin_dir / "ffmpeg_stub"
    fp = bin_dir / "ffprobe_stub"
    ff.write_text("", encoding="utf-8")
    fp.write_text("", encoding="utf-8")

    monkeypatch.setattr(qc_helpers, "REPO_ROOT", iso_repo)
    monkeypatch.setenv("FFMPEG_EXE", str(ff))
    monkeypatch.setenv("FFPROBE_EXE", str(fp))

    cfg = qc_helpers._resolve_test_media_cfg()
    assert cfg.get("ffmpeg_exe") == str(ff.resolve())
    assert cfg.get("ffprobe_exe") == str(fp.resolve())


def test_qc_concat_threads_env_and_empty_stderr_rc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify FRAMEGRID_FFMPEG_THREADS and FRAMEGRID_FFMPEG_PRESET allowlist injection and rc fallback on empty stderr."""
    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"fake")
    out_mp4 = tmp_path / "out.mp4"
    specs = [
        {"path": src_mp4, "is_raw_768": False, "has_audio": True, "duration_sec": 1.0}
    ]
    recorded_cmds: list[list[str]] = []

    def _fake_ok_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"mp4")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(qc_mod.subprocess, "run", _fake_ok_run)

    # 1) When FRAMEGRID_FFMPEG_THREADS and FRAMEGRID_FFMPEG_PRESET are unset, production defaults apply.
    monkeypatch.delenv("FRAMEGRID_FFMPEG_THREADS", raising=False)
    monkeypatch.delenv("FRAMEGRID_FFMPEG_PRESET", raising=False)
    qc_mod._run_concat_transcode(
        "ffmpeg", "ffprobe", specs, out_mp4, is_final_delivery=True
    )
    default_cmd = recorded_cmds[-1]
    assert "-threads" not in default_cmd
    assert "-filter_threads" not in default_cmd
    assert "-filter_complex_threads" not in default_cmd
    assert default_cmd[default_cmd.index("-preset") + 1] == "medium"
    assert out_mp4.is_file()

    # 2) Valid FRAMEGRID_FFMPEG_THREADS (1..16) injects global and filter thread flags before the first -i plus output -threads.
    for valid_val in ("1", "16"):
        monkeypatch.setenv("FRAMEGRID_FFMPEG_THREADS", valid_val)
        qc_mod._run_concat_transcode(
            "ffmpeg", "ffprobe", specs, out_mp4, is_final_delivery=False
        )
        cmd = recorded_cmds[-1]
        first_i = cmd.index("-i")
        pre_i = cmd[:first_i]
        expected_global = [
            "-threads",
            valid_val,
            "-filter_threads",
            valid_val,
            "-filter_complex_threads",
            valid_val,
        ]
        assert any(
            pre_i[k : k + len(expected_global)] == expected_global
            for k in range(len(pre_i) - len(expected_global) + 1)
        ), f"missing global thread flags before -i: {cmd}"
        post_i = cmd[first_i:]
        assert post_i[post_i.index("-threads") + 1] == valid_val

    # 3) Invalid FRAMEGRID_FFMPEG_THREADS values are ignored with zero thread flags injected.
    for invalid_val in ("0", "-2", "17", "abc", ""):
        monkeypatch.setenv("FRAMEGRID_FFMPEG_THREADS", invalid_val)
        qc_mod._run_concat_transcode(
            "ffmpeg", "ffprobe", specs, out_mp4, is_final_delivery=True
        )
        cmd = recorded_cmds[-1]
        assert "-threads" not in cmd
        assert "-filter_threads" not in cmd
        assert "-filter_complex_threads" not in cmd

    # 4) FRAMEGRID_FFMPEG_PRESET strict allowlist (7 valid presets + case normalization; everything else falls back to medium).
    monkeypatch.delenv("FRAMEGRID_FFMPEG_THREADS", raising=False)
    for preset_val in ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"):
        monkeypatch.setenv("FRAMEGRID_FFMPEG_PRESET", preset_val)
        qc_mod._run_concat_transcode(
            "ffmpeg", "ffprobe", specs, out_mp4, is_final_delivery=True
        )
        cmd = recorded_cmds[-1]
        assert cmd[cmd.index("-preset") + 1] == preset_val

    monkeypatch.setenv("FRAMEGRID_FFMPEG_PRESET", "VeryFast")
    qc_mod._run_concat_transcode(
        "ffmpeg", "ffprobe", specs, out_mp4, is_final_delivery=True
    )
    assert recorded_cmds[-1][recorded_cmds[-1].index("-preset") + 1] == "veryfast"

    for bad_preset in ("veryslow", "placebo", "invalid", "", "veryfast;rm"):
        monkeypatch.setenv("FRAMEGRID_FFMPEG_PRESET", bad_preset)
        qc_mod._run_concat_transcode(
            "ffmpeg", "ffprobe", specs, out_mp4, is_final_delivery=True
        )
        cmd = recorded_cmds[-1]
        assert cmd[cmd.index("-preset") + 1] == "medium"

    # 5) SIGKILL (-9) with empty stderr/stdout includes rc=-9 in the error message.
    def _fake_oom_kill(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, -9, stdout="", stderr="")

    monkeypatch.setattr(qc_mod.subprocess, "run", _fake_oom_kill)
    with pytest.raises(TaskError) as exc_info:
        qc_mod._run_concat_transcode(
            "ffmpeg", "ffprobe", specs, out_mp4, is_final_delivery=True
        )
    assert exc_info.value.code == "ffmpeg_transcode_failed"
    assert exc_info.value.status_code == 422
    assert "rc=-9" in exc_info.value.message
