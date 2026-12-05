"""Clip QC, HTTP Range media streaming, manual finalization & pruning, single-shot reruns, and BT.709 delivery engine."""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default as email_default
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .config import resolve_media_bin
from .db import TZ, now_iso, parse_iso
from .tasks import (
    TaskError,
    compute_sha256_bytes,
    estimate_task_resources,
    extract_shot_dialogue,
    is_valid_asset_filename,
    is_valid_frames,
    load_json_utf8,
    parse_shots_selection,
    save_json_utf8_no_bom,
)

try:
    from PIL import Image, ImageDraw, ImageStat
except ImportError:  # pragma: no cover - Pillow is normally installed at runtime
    Image = None
    ImageDraw = None
    ImageStat = None


_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_SILENCE_TS_RE = re.compile(r"silence_(start|end):\s*([0-9]+(?:\.[0-9]+)?)")

_NON_TAKE_DIR_NAMES = frozenset({"logs_and_seeds", "_cut_frames_tmp", "qc_frames", "delivery", "deliveries"})
_ALLOWED_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
_MAX_UPLOAD_IMAGE_BYTES = 50 * 1024 * 1024
_STREAM_CHUNK_BYTES = 64 * 1024

# Lightweight in-process read-only caches keyed by (realpath, mtime_ns, size) for ffprobe / silencedetect / color_drift
_PROBE_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}
_SILENCE_CACHE: dict[tuple[str, int, int], list[str]] = {}
_DRIFT_CACHE: dict[tuple[str, int, int, str], dict[str, Any]] = {}
_CACHE_LOCK = threading.Lock()


def _err_response(exc: TaskError) -> JSONResponse:
    return JSONResponse(
        {"error": exc.message, "reason": exc.code, "detail": exc.detail},
        status_code=exc.status_code,
    )


def _decode_json_field(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return default
    return default


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off", ""):
        return False
    return default


def _parse_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _parse_fps(rate_str: Any) -> float | None:
    if rate_str is None:
        return None
    if isinstance(rate_str, (int, float)):
        return float(rate_str) if rate_str > 0 else None
    s = str(rate_str).strip()
    if not s or s == "0/0":
        return None
    if "/" in s:
        a, b = s.split("/", 1)
        try:
            den = float(b)
            if den <= 0:
                return None
            return round(float(a) / den, 4)
        except (TypeError, ValueError):
            return None
    try:
        val = float(s)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def _validate_safe_token(value: str, label: str = "parameter") -> str:
    s = str(value or "").strip()
    if not s or not _SAFE_ID_RE.match(s) or ".." in s or "/" in s or "\\" in s:
        raise TaskError("invalid_identifier", f"Invalid {label}: {value}", 400)
    return s


def _outputs_root(tasks: Any, task_id: str) -> Path:
    tid = _validate_safe_token(task_id, "task_id")
    base = Path(tasks.data_dir) / "tasks" / tid / "outputs"
    return Path(os.path.realpath(base))


def _task_root(tasks: Any, task_id: str) -> Path:
    tid = _validate_safe_token(task_id, "task_id")
    tasks_base = os.path.realpath(Path(tasks.data_dir) / "tasks")
    target = os.path.realpath(Path(tasks_base) / tid)
    try:
        if os.path.commonpath([tasks_base, target]) != tasks_base or target == tasks_base:
            raise TaskError("path_traversal_denied", "Invalid task path", 403)
    except ValueError as exc:
        raise TaskError("path_traversal_denied", "Invalid task path", 403) from exc
    return Path(target)


def _assert_inside_outputs(outputs_root: Path, candidate: Path) -> Path:
    root_real = os.path.realpath(outputs_root)
    target_real = os.path.realpath(candidate)
    try:
        common = os.path.commonpath([root_real, target_real])
    except ValueError as exc:
        raise TaskError("path_traversal_denied", "Media path escapes outputs root", 403) from exc
    if common != root_real or target_real == root_real:
        raise TaskError("path_traversal_denied", "Media path escapes outputs root", 403)
    return Path(target_real)


def _file_cache_key(path: Path) -> tuple[str, int, int] | None:
    try:
        st = path.stat()
        return (os.path.realpath(path), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _compute_file_sha256(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _ffprobe_media(
    ffprobe_bin: str | None,
    media_path: Path,
    *,
    count_frames: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    if not ffprobe_bin or not media_path.is_file():
        return {}
    key = _file_cache_key(media_path)
    if key and use_cache and not count_frames:
        with _CACHE_LOCK:
            cached = _PROBE_CACHE.get(key)
            if cached is not None:
                return dict(cached)

    cmd = [
        ffprobe_bin,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
    ]
    if count_frames:
        cmd.append("-count_frames")
    cmd.append(str(media_path))
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
        if res.returncode != 0 or not res.stdout.strip():
            return {}
        raw = json.loads(res.stdout)
    except Exception:
        return {}

    streams = raw.get("streams") or []
    fmt = raw.get("format") or {}
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    nb_frames = 0
    if v_stream:
        for fk in ("nb_read_frames", "nb_frames"):
            val = v_stream.get(fk)
            if val is not None and str(val).isdigit():
                nb_frames = int(val)
                break
    dur = _parse_float(fmt.get("duration"))
    if dur is None and v_stream:
        dur = _parse_float(v_stream.get("duration"))
    info = {
        "width": int(v_stream.get("width") or 0) if v_stream else 0,
        "height": int(v_stream.get("height") or 0) if v_stream else 0,
        "r_frame_rate": v_stream.get("r_frame_rate") if v_stream else None,
        "avg_frame_rate": v_stream.get("avg_frame_rate") if v_stream else None,
        "fps": _parse_fps(v_stream.get("r_frame_rate") or v_stream.get("avg_frame_rate")) if v_stream else None,
        "nb_frames": nb_frames,
        "duration_sec": round(dur, 3) if dur is not None else None,
        "color_space": v_stream.get("color_space") if v_stream else None,
        "color_primaries": v_stream.get("color_primaries") if v_stream else None,
        "color_trc": (v_stream.get("color_transfer") or v_stream.get("color_trc")) if v_stream else None,
        "color_transfer": (v_stream.get("color_transfer") or v_stream.get("color_trc")) if v_stream else None,
        "pix_fmt": v_stream.get("pix_fmt") if v_stream else None,
        "codec_name": v_stream.get("codec_name") if v_stream else None,
        "has_video_stream": v_stream is not None,
        "has_audio_stream": a_stream is not None,
        "audio_sample_rate": int(a_stream.get("sample_rate") or 0) if a_stream and str(a_stream.get("sample_rate") or "").isdigit() else None,
        "streams": streams,
        "format": {
            "duration": fmt.get("duration"),
            "size": fmt.get("size"),
            "format_name": fmt.get("format_name"),
        },
    }
    if key and not count_frames:
        with _CACHE_LOCK:
            _PROBE_CACHE[key] = dict(info)
    return info


def _run_silencedetect(ffmpeg_bin: str | None, audio_or_video_path: Path) -> list[str]:
    if not ffmpeg_bin or not audio_or_video_path.is_file():
        return []
    key = _file_cache_key(audio_or_video_path)
    if key:
        with _CACHE_LOCK:
            cached = _SILENCE_CACHE.get(key)
            if cached is not None:
                return list(cached)
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostats",
        "-i",
        str(audio_or_video_path),
        "-af",
        "silencedetect=noise=-32dB:d=0.15",
        "-f",
        "null",
        "-",
    ]
    lines: list[str] = []
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
        lines = [ln.strip() for ln in (res.stderr or "").splitlines() if "silencedetect" in ln]
    except Exception:
        lines = []
    if key:
        with _CACHE_LOCK:
            _SILENCE_CACHE[key] = list(lines)
    return lines


def _rgb_ycbcr_stats(img_path: Path) -> tuple[float, float, float, float, float, float]:
    with Image.open(img_path) as im:
        r, g, b = ImageStat.Stat(im.convert("RGB")).mean[:3]
    y = 0.299 * r + 0.587 * g + 0.114 * b
    cb = 128.0 - 0.168736 * r - 0.331264 * g + 0.5 * b
    cr = 128.0 + 0.5 * r - 0.418688 * g - 0.081312 * b
    return r, g, b, y, cb, cr


def _compute_color_drift_from_images(
    start_img: Path,
    end_img: Path,
    *,
    start_idx: int,
    end_idx: int,
    source_tag: str,
) -> dict[str, Any]:
    r1, g1, b1, y1, cb1, cr1 = _rgb_ycbcr_stats(start_img)
    r2, g2, b2, y2, cb2, cr2 = _rgb_ycbcr_stats(end_img)
    dy = y2 - y1
    dcb = cb2 - cb1
    dcr = cr2 - cr1
    dr = r2 - r1
    dg = g2 - g1
    db = b2 - b1
    chroma_l2 = (dcb ** 2 + dcr ** 2) ** 0.5
    drift_warn = bool(abs(dy) > 12.0 or chroma_l2 > 6.0)
    return {
        "status": "measured",
        "start_frame_idx": start_idx,
        "end_frame_idx": end_idx,
        "y_start": round(y1, 2),
        "y_end": round(y2, 2),
        "delta_y": round(dy, 2),
        "cb_start": round(cb1, 2),
        "cb_end": round(cb2, 2),
        "delta_cb": round(dcb, 2),
        "cr_start": round(cr1, 2),
        "cr_end": round(cr2, 2),
        "delta_cr": round(dcr, 2),
        "delta_r": round(dr, 2),
        "delta_g": round(dg, 2),
        "delta_b": round(db, 2),
        "chroma_shift_l2": round(chroma_l2, 2),
        "drift_warn": drift_warn,
        "computed_locally": True,
        "source": source_tag,
    }


def _resolve_local_color_drift(
    raw_drift: dict[str, Any] | None,
    *,
    start_img: Path | None,
    end_img: Path | None,
    video_9x16: Path | None,
    actual_frames: int,
    ffmpeg_bin: str | None,
) -> dict[str, Any]:
    drift = dict(raw_drift) if isinstance(raw_drift, dict) else {}
    status_val = str(drift.get("status") or "").strip().lower()
    if status_val == "measured":
        drift.setdefault("computed_locally", False)
        return drift

    start_idx = int(drift.get("start_frame_idx") if drift.get("start_frame_idx") is not None else 1)
    default_end = max(1, (actual_frames - 2) if actual_frames > 2 else 0)
    end_idx = int(drift.get("end_frame_idx") if drift.get("end_frame_idx") is not None else default_end)

    if Image is None or ImageStat is None:
        return drift or {"status": "skipped", "reason": "pillow_not_installed", "start_frame_idx": start_idx, "end_frame_idx": end_idx}

    if start_img and end_img and start_img.is_file() and end_img.is_file():
        key = _file_cache_key(start_img)
        key_end = _file_cache_key(end_img)
        if key and key_end:
            cache_k = (key[0], key[1] ^ key_end[1], key[2] + key_end[2], "qc_frames")
            with _CACHE_LOCK:
                cached = _DRIFT_CACHE.get(cache_k)
                if cached is not None:
                    return dict(cached)
        try:
            computed = _compute_color_drift_from_images(
                start_img,
                end_img,
                start_idx=start_idx,
                end_idx=end_idx,
                source_tag="qc_frames",
            )
            if key and key_end:
                with _CACHE_LOCK:
                    _DRIFT_CACHE[cache_k] = dict(computed)
            return computed
        except Exception:
            pass

    if video_9x16 and video_9x16.is_file() and ffmpeg_bin:
        vkey = _file_cache_key(video_9x16)
        if vkey:
            cache_k = (vkey[0], vkey[1], vkey[2], f"mp4_{start_idx}_{end_idx}")
            with _CACHE_LOCK:
                cached = _DRIFT_CACHE.get(cache_k)
                if cached is not None:
                    return dict(cached)
        try:
            with tempfile.TemporaryDirectory(prefix="framegrid_drift_") as tmpdir:
                f1 = Path(tmpdir) / "f_1.png"
                f2 = Path(tmpdir) / "f_2.png"
                out_pat = str(Path(tmpdir) / "f_%d.png")
                s_idx = max(0, start_idx)
                e_idx = max(s_idx, end_idx)
                expr = f"select='eq(n\\,{s_idx})+eq(n\\,{e_idx})'" if e_idx != s_idx else f"select='eq(n\\,{s_idx})'"
                cmd = [
                    ffmpeg_bin,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(video_9x16),
                    "-vf",
                    expr,
                    "-fps_mode",
                    "passthrough",
                    out_pat,
                ]
                subprocess.run(cmd, capture_output=True, text=True, timeout=45)
                if f1.is_file():
                    if not f2.is_file():
                        f2 = f1
                    computed = _compute_color_drift_from_images(
                        f1,
                        f2,
                        start_idx=s_idx,
                        end_idx=e_idx,
                        source_tag="video_frames",
                    )
                    if vkey:
                        with _CACHE_LOCK:
                            _DRIFT_CACHE[cache_k] = dict(computed)
                    return computed
        except Exception:
            pass

    return drift or {"status": "skipped", "reason": "no_frames_available", "start_frame_idx": start_idx, "end_frame_idx": end_idx}


def _evaluate_audio_truncation(
    silence_lines: list[str] | None,
    *,
    duration_sec: float | None,
    has_dialogue: bool,
    has_audio: bool = True,
) -> dict[str, Any]:
    if silence_lines is None:
        if not has_audio:
            return {"status": "unknown", "ok": True, "label": "No audio track", "silencedetect_count": 0, "tail_silence_ok": True}
        return {"status": "unknown", "ok": True, "label": "Audio unmeasured", "silencedetect_count": 0, "tail_silence_ok": True}

    lines = list(silence_lines)
    if not has_audio and not lines:
        return {"status": "unknown", "ok": True, "label": "No audio track", "silencedetect_count": 0, "tail_silence_ok": True}

    events: list[tuple[str, float]] = []
    for ln in lines:
        m = _SILENCE_TS_RE.search(str(ln))
        if m:
            try:
                events.append((m.group(1), float(m.group(2))))
            except ValueError:
                continue

    if not lines or not events:
        if has_dialogue:
            return {
                "status": "suspected",
                "ok": False,
                "label": "Suspected truncation",
                "silencedetect_count": len(lines),
                "tail_silence_ok": False,
            }
        return {
            "status": "unknown",
            "ok": True,
            "label": "No dialogue or audio unmeasured",
            "silencedetect_count": len(lines),
            "tail_silence_ok": True,
        }

    # Check trailing silence: either the final silence_end falls within 0.25s of duration_sec or ends on an unclosed silence_start
    last_kind, last_ts = events[-1]
    in_trailing_silence = False
    if last_kind == "start":
        in_trailing_silence = True
    elif duration_sec is not None and duration_sec > 0:
        in_trailing_silence = last_ts >= (duration_sec - 0.25)
    else:
        in_trailing_silence = True

    if in_trailing_silence:
        return {
            "status": "ok",
            "ok": True,
            "label": "Dialogue intact",
            "silencedetect_count": len(lines),
            "tail_silence_ok": True,
        }
    return {
        "status": "suspected",
        "ok": False,
        "label": "Suspected truncation",
        "silencedetect_count": len(lines),
        "tail_silence_ok": False,
    }


def _evaluate_subtitle_check(
    summary_item: dict[str, Any],
    meta: dict[str, Any],
    *,
    ocr_skipped_shots: set[str],
    shot_id: str,
) -> dict[str, Any]:
    flash_qc = summary_item.get("flash_qc") or meta.get("flash_qc") or {}
    ocr = summary_item.get("ocr") or (flash_qc.get("ocr") if isinstance(flash_qc, dict) else None)
    if isinstance(flash_qc, dict) and (flash_qc.get("subtitle_detected") or flash_qc.get("burned_subtitle")):
        return {"status": "suspected", "ok": False, "label": "Suspected burned-in subtitles"}
    if isinstance(ocr, str) and ocr.strip().lower() in ("failed", "suspected", "burn_in_detected", "dirty"):
        return {"status": "suspected", "ok": False, "label": "Suspected burned-in subtitles"}
    if isinstance(flash_qc, dict) and flash_qc.get("passed") is False and str(ocr or "").lower() != "skipped":
        return {"status": "suspected", "ok": False, "label": "Suspected burned-in subtitles"}
    if str(ocr or "").strip().lower() == "skipped" or shot_id in ocr_skipped_shots:
        return {"status": "unknown", "ok": True, "label": "OCR skipped (inspect frames)"}
    return {"status": "clean", "ok": True, "label": "No burned-in subtitles"}


def _evaluate_color_drift_badge(drift: dict[str, Any]) -> dict[str, Any]:
    out = dict(drift or {})
    st = str(out.get("status") or "").strip().lower()
    if st == "measured":
        warn = bool(out.get("drift_warn"))
        out["ok"] = not warn
        out["label"] = "High start/end color drift; composition likely shifted" if warn else "Color drift normal"
    else:
        out["ok"] = None
        out["drift_warn"] = False
        out["label"] = "Color drift unmeasured"
    return out


def _parse_iso_epoch(ts_str: str | None) -> float:
    dt = parse_iso(ts_str)
    if dt is not None:
        return dt.timestamp()
    if ts_str:
        s = str(ts_str).strip()
        if s.endswith("Z"):
            try:
                return datetime.fromisoformat(s[:-1] + "+00:00").timestamp()
            except ValueError:
                pass
    return 0.0


def _fmt_epoch_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=TZ).isoformat(timespec="seconds")


def _max_rerolls_for_profile(profile: str | None) -> int:
    p = str(profile or "speed").strip().lower()
    if p == "standard":
        return 2
    # Reroll caps: speed max 1, quality treated as speed (max 1)
    return 1


def _resolve_task_config_path(tasks: Any, task: dict[str, Any]) -> Path | None:
    cfg_raw = task.get("config_path")
    if cfg_raw:
        p = Path(str(cfg_raw))
        if p.is_file():
            return p
    tdir = _task_root(tasks, str(task.get("task_id") or ""))
    cand = tdir / "project_config.json"
    if cand.is_file():
        return cand
    return None


def _load_task_project_cfg(tasks: Any, task: dict[str, Any]) -> tuple[Path | None, dict[str, Any]]:
    cfg_path = _resolve_task_config_path(tasks, task)
    if not cfg_path or not cfg_path.is_file():
        return cfg_path, {}
    try:
        return cfg_path, load_json_utf8(cfg_path)
    except Exception:
        return cfg_path, {}


def _list_available_asset_images(tasks: Any, task_id: str) -> list[str]:
    tdir = _task_root(tasks, task_id)
    assets_dir = tdir / "assets"
    if not assets_dir.is_dir():
        return []
    out: list[str] = []
    for entry in sorted(assets_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_file() and entry.suffix.lower() in _ALLOWED_IMAGE_EXTS:
            out.append(entry.name)
    return out


def _scan_task_outputs(
    tasks: Any,
    task_id: str,
    cfg_getter: Any,
    *,
    proj_cfg: dict[str, Any] | None = None,
    compute_drift: bool = True,
    probe_missing_media: bool = True,
) -> dict[str, Any]:
    """Scan real shot artifacts under data/tasks/<task_id>/outputs/<batch>/ and deduplicate/aggregate them."""
    outputs_root = _outputs_root(tasks, task_id)
    if not outputs_root.is_dir():
        return {
            "shots_takes": {},
            "prep_timings_sec": [],
            "batch_estimated_used_ccu": None,
            "run_dir_map": {},
        }

    cfg = cfg_getter() if callable(cfg_getter) else (cfg_getter or {})
    ffmpeg_bin = resolve_media_bin("ffmpeg", cfg) if (compute_drift or probe_missing_media) else None
    ffprobe_bin = resolve_media_bin("ffprobe", cfg) if probe_missing_media else None

    shots_cfg_map: dict[str, dict[str, Any]] = {}
    for sh in (proj_cfg or {}).get("shots") or []:
        sid = str(sh.get("shot_id") or "").strip()
        if sid:
            shots_cfg_map[sid] = sh

    prep_timings_sec: list[float] = []
    batch_est_ccu_list: list[float] = []
    takes_by_run_id: dict[str, dict[str, Any]] = {}
    run_dir_map: dict[str, list[dict[str, Path | str | None]]] = {}

    batch_dirs = sorted(
        [d for d in outputs_root.iterdir() if d.is_dir() and d.name not in ("delivery", "deliveries") and not d.name.startswith(".")],
        key=lambda p: (p.stat().st_mtime, p.name),
    )

    for batch_dir in batch_dirs:
        batch_name = batch_dir.name
        summary_path = batch_dir / "qc_and_preview_summary.json"
        summary_data: dict[str, Any] = {}
        summary_reports: dict[str, dict[str, Any]] = {}
        ocr_skipped: set[str] = set()
        if summary_path.is_file():
            try:
                summary_data = load_json_utf8(summary_path)
            except Exception:
                summary_data = {}
        if isinstance(summary_data, dict):
            pt = summary_data.get("phase_timings_sec") or {}
            if isinstance(pt, dict):
                b_sec = _parse_float(pt.get("bootstrap_wall_sec"))
                if b_sec is not None and b_sec > 0:
                    prep_timings_sec.append(b_sec)
            est_u = _parse_float(summary_data.get("estimated_used_ccu"))
            if est_u is not None:
                batch_est_ccu_list.append(est_u)
            ocr_skipped = {str(x) for x in (summary_data.get("ocr_skipped_shots") or []) if x}
            for rep in summary_data.get("qc_reports") or []:
                if isinstance(rep, dict) and rep.get("shot_run_id"):
                    summary_reports[str(rep["shot_run_id"])] = rep

        # Iterate direct subdirectories, skipping nested <batch>/<batch>/ unpack duplicates and non-shot dirs
        for sub in sorted(batch_dir.iterdir(), key=lambda p: p.name):
            if not sub.is_dir():
                continue
            if sub.name == batch_name or sub.name in _NON_TAKE_DIR_NAMES or sub.name.startswith((".", "_")):
                continue

            shot_run_id = sub.name
            try:
                _validate_safe_token(shot_run_id, "shot_run_id")
            except TaskError:
                continue

            meta_path = sub / f"{shot_run_id}_meta.json"
            if not meta_path.is_file():
                cands = sorted(sub.glob("*_meta.json"))
                meta_path = cands[0] if cands else meta_path
            meta: dict[str, Any] = {}
            if meta_path.is_file():
                try:
                    meta = load_json_utf8(meta_path)
                except Exception:
                    meta = {}

            mp4_9x16 = sub / f"{shot_run_id}_9x16_1080x1920.mp4"
            if not mp4_9x16.is_file():
                cands = sorted(sub.glob("*_9x16*.mp4"))
                if cands:
                    mp4_9x16 = cands[0]

            mp4_raw = sub / f"{shot_run_id}_raw_768x1344.mp4"
            if not mp4_raw.is_file():
                cands = sorted(sub.glob("*_raw*.mp4"))
                if cands:
                    mp4_raw = cands[0]

            wav_path = sub / f"{shot_run_id}_audio.wav"
            qc_frames_dir = sub / "qc_frames"
            thumb_start = qc_frames_dir / f"{shot_run_id}_start.jpg"
            thumb_mid = qc_frames_dir / f"{shot_run_id}_mid.jpg"
            thumb_end = qc_frames_dir / f"{shot_run_id}_end.jpg"

            has_media = mp4_9x16.is_file() or mp4_raw.is_file()
            rep = summary_reports.get(shot_run_id) or {}
            if not (has_media or meta or rep):
                continue

            # Verify all exposed files reside strictly inside outputs_root
            safe_9x16 = _assert_inside_outputs(outputs_root, mp4_9x16) if mp4_9x16.is_file() else None
            safe_raw = _assert_inside_outputs(outputs_root, mp4_raw) if mp4_raw.is_file() else None
            safe_start = _assert_inside_outputs(outputs_root, thumb_start) if thumb_start.is_file() else None
            safe_mid = _assert_inside_outputs(outputs_root, thumb_mid) if thumb_mid.is_file() else None
            safe_end = _assert_inside_outputs(outputs_root, thumb_end) if thumb_end.is_file() else None

            shot_id = str(
                meta.get("shot_id")
                or rep.get("shot_id")
                or (shot_run_id.split("_", 1)[0] if "_" in shot_run_id else shot_run_id)
            ).strip()

            shot_cfg = shots_cfg_map.get(shot_id) or {}
            expected_frames = meta.get("frames") or rep.get("expected_frames") or shot_cfg.get("frames")
            expected_frames_int = int(expected_frames) if expected_frames is not None else None

            # Probe media metadata
            probe_9x16 = dict(meta.get("ffprobe_9x16_video") or {})
            if not probe_9x16 and safe_9x16 is not None and probe_missing_media and ffprobe_bin:
                probe_9x16 = _ffprobe_media(ffprobe_bin, safe_9x16)

            width = int(probe_9x16.get("width") or 0)
            height = int(probe_9x16.get("height") or 0)
            if (not width or not height) and isinstance(rep.get("resolution"), str) and "x" in rep["resolution"]:
                try:
                    w_s, h_s = rep["resolution"].lower().split("x", 1)
                    width, height = int(w_s), int(h_s)
                except ValueError:
                    pass
            resolution_str = f"{width}x{height}" if width and height else (rep.get("resolution") or None)

            actual_frames = int(rep.get("actual_frames") or probe_9x16.get("nb_frames") or 0) or None
            if actual_frames is None and safe_9x16 is not None and probe_missing_media and ffprobe_bin:
                counted = _ffprobe_media(ffprobe_bin, safe_9x16, count_frames=True)
                if counted.get("nb_frames"):
                    actual_frames = int(counted["nb_frames"])
                    if not width and counted.get("width"):
                        width, height = int(counted["width"]), int(counted["height"])
                        resolution_str = f"{width}x{height}"
                    if not probe_9x16.get("duration_sec") and counted.get("duration_sec"):
                        probe_9x16["duration_sec"] = counted["duration_sec"]
                    if not probe_9x16.get("r_frame_rate") and counted.get("r_frame_rate"):
                        probe_9x16["r_frame_rate"] = counted["r_frame_rate"]

            fps_val = meta.get("fps")
            if fps_val is None:
                v_streams = [s for s in (probe_9x16.get("streams") or []) if s.get("codec_type") == "video"]
                if v_streams:
                    fps_val = _parse_fps(v_streams[0].get("r_frame_rate") or v_streams[0].get("avg_frame_rate"))
                elif probe_9x16.get("r_frame_rate") or probe_9x16.get("fps"):
                    fps_val = _parse_fps(probe_9x16.get("fps") or probe_9x16.get("r_frame_rate"))
            fps_num = _parse_fps(fps_val)

            duration_sec = _parse_float(probe_9x16.get("duration_sec"))
            if duration_sec is None:
                audio_probe = meta.get("ffprobe_audio") or {}
                duration_sec = _parse_float(audio_probe.get("duration_sec"))
            if duration_sec is None and actual_frames and fps_num:
                duration_sec = round(actual_frames / fps_num, 3)

            frames_17k_plus_5 = bool(actual_frames and is_valid_frames(actual_frames))
            if "frames_17k_plus_5_ok" in rep and actual_frames == rep.get("actual_frames"):
                frames_17k_plus_5 = bool(rep["frames_17k_plus_5_ok"])
            frames_match = (expected_frames_int is None) or (actual_frames == expected_frames_int)
            res_ok = bool(width == 1080 and height == 1920)
            fps_ok = (fps_num is None) or (abs(fps_num - 24.0) < 0.1)
            frames_res_ok = bool(actual_frames and frames_17k_plus_5 and frames_match and res_ok and fps_ok)

            frames_res_check = {
                "ok": frames_res_ok,
                "label": "Frames & resolution OK" if frames_res_ok else "Frames & resolution mismatch",
                "actual_frames": actual_frames,
                "expected_frames": expected_frames_int,
                "frames_17k_plus_5_ok": frames_17k_plus_5,
                "resolution": resolution_str,
                "resolution_ok": res_ok,
                "fps": fps_num,
            }

            subtitle_check = _evaluate_subtitle_check(rep, meta, ocr_skipped_shots=ocr_skipped, shot_id=shot_id)

            silence_lines = rep.get("silencedetect_lines")
            has_audio_flag = bool(
                wav_path.is_file()
                or probe_9x16.get("has_audio_stream", True)
                or silence_lines
            )
            if silence_lines is None and probe_missing_media and ffmpeg_bin and has_audio_flag:
                src_audio = wav_path if wav_path.is_file() else safe_9x16
                if src_audio is not None:
                    silence_lines = _run_silencedetect(ffmpeg_bin, src_audio)
            dlg_text, _ = extract_shot_dialogue(shot_cfg) if shot_cfg else ("", "")
            audio_check = _evaluate_audio_truncation(
                silence_lines,
                duration_sec=duration_sec,
                has_dialogue=bool(dlg_text.strip()),
                has_audio=has_audio_flag,
            )

            raw_drift = rep.get("color_drift") or meta.get("color_drift")
            if compute_drift:
                resolved_drift = _resolve_local_color_drift(
                    raw_drift,
                    start_img=safe_start,
                    end_img=safe_end,
                    video_9x16=safe_9x16,
                    actual_frames=int(actual_frames or expected_frames_int or 0),
                    ffmpeg_bin=ffmpeg_bin,
                )
            else:
                resolved_drift = dict(raw_drift or {"status": "skipped"})
            drift_badge = _evaluate_color_drift_badge(resolved_drift)

            completed_at = meta.get("completed_at_utc") or summary_data.get("completed_at_utc")
            sort_epoch = _parse_iso_epoch(completed_at)
            if sort_epoch <= 0:
                ref_file = safe_9x16 or safe_raw or sub
                try:
                    sort_epoch = ref_file.stat().st_mtime
                except OSError:
                    sort_epoch = 0.0
                if sort_epoch > 0 and not completed_at:
                    completed_at = _fmt_epoch_iso(sort_epoch)

            seed_val = meta.get("seed")
            if seed_val is None:
                seed_val = rep.get("seed")
            if seed_val is None and "_" in shot_run_id:
                tail = shot_run_id.rsplit("_", 1)[-1]
                if tail.isdigit():
                    seed_val = int(tail)
            try:
                seed_int = int(seed_val) if seed_val is not None and str(seed_val).strip() != "" else None
            except (TypeError, ValueError):
                seed_int = None

            elapsed_sec = _parse_float(meta.get("elapsed_sec"))

            nested_dup_dir = batch_dir / batch_name / shot_run_id
            tar_file = batch_dir / f"h3_shot_{batch_name}_{shot_run_id}.tar.gz"
            run_dir_map.setdefault(shot_run_id, []).append(
                {
                    "shot_id": shot_id,
                    "batch_dir": batch_dir,
                    "take_dir": _assert_inside_outputs(outputs_root, sub),
                    "nested_dup_dir": _assert_inside_outputs(outputs_root, nested_dup_dir) if nested_dup_dir.is_dir() else None,
                    "tar_file": _assert_inside_outputs(outputs_root, tar_file) if tar_file.is_file() else None,
                    "video_9x16": safe_9x16,
                    "video_raw": safe_raw,
                }
            )

            take_obj = {
                "shot_run_id": shot_run_id,
                "shot_id": shot_id,
                "batch_name": batch_name,
                "completed_at": completed_at,
                "_sort_epoch": sort_epoch,
                "frames": actual_frames,
                "expected_frames": expected_frames_int,
                "fps": fps_num,
                "resolution": resolution_str,
                "duration_sec": duration_sec,
                "seed": seed_int,
                "elapsed_sec": elapsed_sec,
                "media_9x16_url": f"/api/tasks/{task_id}/media/{shot_run_id}/9x16" if safe_9x16 else None,
                "download_9x16_url": f"/api/tasks/{task_id}/media/{shot_run_id}/9x16?download=1" if safe_9x16 else None,
                "raw_url": f"/api/tasks/{task_id}/media/{shot_run_id}/raw" if safe_raw else None,
                "has_raw": bool(safe_raw),
                "has_9x16": bool(safe_9x16),
                "thumb_urls": {
                    "start": f"/api/tasks/{task_id}/media/{shot_run_id}/thumb_start" if safe_start else None,
                    "mid": f"/api/tasks/{task_id}/media/{shot_run_id}/thumb_mid" if safe_mid else None,
                    "end": f"/api/tasks/{task_id}/media/{shot_run_id}/thumb_end" if safe_end else None,
                },
                "qc_checks": {
                    "frames_res": frames_res_check,
                    "subtitle": subtitle_check,
                    "audio_truncation": audio_check,
                    "color_drift": drift_badge,
                },
                "color_drift": drift_badge,
                "_paths": {
                    "9x16": safe_9x16,
                    "raw": safe_raw,
                    "thumb_start": safe_start,
                    "thumb_mid": safe_mid,
                    "thumb_end": safe_end,
                },
            }

            prev = takes_by_run_id.get(shot_run_id)
            if prev is None or (take_obj["has_9x16"] and not prev["has_9x16"]) or sort_epoch >= prev["_sort_epoch"]:
                takes_by_run_id[shot_run_id] = take_obj

    shots_takes: dict[str, list[dict[str, Any]]] = {}
    for take in takes_by_run_id.values():
        shots_takes.setdefault(take["shot_id"], []).append(take)

    for sid, tlist in shots_takes.items():
        # Assign version numbers 1, 2, ... oldest-to-newest, then sort newest-first for display
        tlist.sort(key=lambda t: (t["_sort_epoch"], t["shot_run_id"]))
        for idx, t in enumerate(tlist, start=1):
            t["version"] = idx
        tlist.reverse()
        for idx, t in enumerate(tlist):
            t["is_latest"] = idx == 0

    return {
        "shots_takes": shots_takes,
        "prep_timings_sec": prep_timings_sec,
        "batch_estimated_used_ccu": batch_est_ccu_list[-1] if batch_est_ccu_list else None,
        "run_dir_map": run_dir_map,
    }


def _find_media_file(tasks: Any, task_id: str, shot_run_id: str, kind: str) -> Path:
    tid = _validate_safe_token(task_id, "task_id")
    srid = _validate_safe_token(shot_run_id, "shot_run_id")
    kind_norm = str(kind or "").strip().lower()
    if kind_norm not in ("9x16", "raw", "thumb_start", "thumb_mid", "thumb_end"):
        raise TaskError("invalid_media_kind", f"Unsupported media kind: {kind}", 400)

    outputs_root = _outputs_root(tasks, tid)
    if not outputs_root.is_dir():
        raise TaskError("media_not_found", "No media output directory generated yet", 404)

    batch_dirs = sorted(
        [d for d in outputs_root.iterdir() if d.is_dir() and d.name not in ("delivery", "deliveries") and not d.name.startswith(".")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for batch_dir in batch_dirs:
        sub = batch_dir / srid
        if not sub.is_dir():
            continue
        candidates: list[Path] = []
        if kind_norm == "9x16":
            candidates = [sub / f"{srid}_9x16_1080x1920.mp4"] + sorted(sub.glob("*_9x16*.mp4"))
        elif kind_norm == "raw":
            candidates = [sub / f"{srid}_raw_768x1344.mp4"] + sorted(sub.glob("*_raw*.mp4"))
        else:
            suffix = kind_norm.split("_", 1)[1]
            qdir = sub / "qc_frames"
            candidates = [qdir / f"{srid}_{suffix}.jpg"] + sorted(qdir.glob(f"*_{suffix}.jpg"))
        for cand in candidates:
            if cand.is_file():
                return _assert_inside_outputs(outputs_root, cand)

    raise TaskError("media_not_found", f"Shot media file not found: {shot_run_id}/{kind}", 404)


def _find_delivery_file(db: Any, tasks: Any, task_id: str, kind: str) -> Path:
    tid = _validate_safe_token(task_id, "task_id")
    kind_norm = str(kind or "").strip().lower()
    col_map = {
        "preview": ("preview_mp4_path", "preview_concat.mp4"),
        "final_9x16": ("final_9x16_mp4_path", "final_delivery_9x16_1080x1920.mp4"),
        "contact_sheet": ("contact_sheet_path", "cut_points_contact_sheet.jpg"),
    }
    if kind_norm not in col_map:
        raise TaskError("invalid_media_kind", f"Unsupported delivery media kind: {kind}", 400)

    outputs_root = _outputs_root(tasks, tid)
    col_name, fallback_name = col_map[kind_norm]
    delivery = db.latest_task_delivery(tid) if hasattr(db, "latest_task_delivery") else None
    if delivery and delivery.get(col_name):
        p = Path(str(delivery[col_name]))
        if p.is_file():
            return _assert_inside_outputs(outputs_root, p)

    fallback = outputs_root / "delivery" / fallback_name
    if fallback.is_file():
        return _assert_inside_outputs(outputs_root, fallback)

    raise TaskError("delivery_media_not_found", f"Delivery media file not generated yet: {kind}", 404)


def _build_range_response(request: Request, file_path: Path, *, download: bool = False) -> Response:
    if not file_path.is_file():
        raise TaskError("media_not_found", "Media file not found", 404)

    file_size = file_path.stat().st_size
    ext = file_path.suffix.lower()
    media_type = "video/mp4" if ext == ".mp4" else ("image/jpeg" if ext in (".jpg", ".jpeg") else "application/octet-stream")

    base_headers: dict[str, str] = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    if download:
        ascii_name = re.sub(r"[^A-Za-z0-9._\-]", "_", file_path.name) or "download.bin"
        utf8_name = quote(file_path.name)
        base_headers["Content-Disposition"] = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}"

    range_header = request.headers.get("range") or request.headers.get("Range")
    if not range_header:
        if request.method == "HEAD":
            base_headers["Content-Length"] = str(file_size)
            return Response(status_code=200, media_type=media_type, headers=base_headers)

        def _full_iter():
            with open(file_path, "rb") as fh:
                while True:
                    chunk = fh.read(_STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    yield chunk

        base_headers["Content-Length"] = str(file_size)
        return StreamingResponse(_full_iter(), status_code=200, media_type=media_type, headers=base_headers)

    m = _RANGE_RE.match(range_header.strip())
    if not m or file_size <= 0:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{file_size}", "Accept-Ranges": "bytes"},
        )

    start_str, end_str = m.group(1), m.group(2)
    if not start_str and not end_str:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{file_size}", "Accept-Ranges": "bytes"},
        )

    if not start_str:
        suffix_len = int(end_str)
        if suffix_len <= 0:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}", "Accept-Ranges": "bytes"},
            )
        start = max(0, file_size - suffix_len)
        end = file_size - 1
    else:
        start = int(start_str)
        end = int(end_str) if end_str else (file_size - 1)
        end = min(end, file_size - 1)
        if start >= file_size or start > end:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}", "Accept-Ranges": "bytes"},
            )

    content_len = end - start + 1
    base_headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    base_headers["Content-Length"] = str(content_len)

    if request.method == "HEAD":
        return Response(status_code=206, media_type=media_type, headers=base_headers)

    def _range_iter():
        remaining = content_len
        with open(file_path, "rb") as fh:
            fh.seek(start)
            while remaining > 0:
                chunk = fh.read(min(_STREAM_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(_range_iter(), status_code=206, media_type=media_type, headers=base_headers)


def _resolve_machine_status(db: Any, power: Any) -> dict[str, Any]:
    takeover_info: dict[str, Any] = {}
    if power is not None and hasattr(power, "takeover_status_payload"):
        try:
            tp = power.takeover_status_payload() or {}
            if isinstance(tp, dict):
                takeover_info = dict(tp)
        except Exception:
            takeover_info = {}
    if not takeover_info.get("takeover_active") and power is not None and hasattr(power, "status"):
        try:
            pst = power.status() or {}
            if isinstance(pst, dict) and isinstance(pst.get("takeover"), dict):
                takeover_info = dict(pst["takeover"])
        except Exception:
            pass

    if takeover_info and takeover_info.get("takeover_active"):
        return {
            "takeover_active": True,
            "active_session_name": takeover_info.get("session_name"),
            "keep_alive_until": takeover_info.get("keep_alive_until") or takeover_info.get("auto_stop_at"),
            "keep_alive_hhmm": takeover_info.get("keep_alive_hhmm"),
            "remaining_minutes": takeover_info.get("remaining_minutes"),
            "notice": takeover_info.get("notice"),
            "can_reuse_machine": True,
        }

    # Fallback: query active managed sessions directly from DB
    try:
        active = db.active_managed_sessions() or []
    except Exception:
        active = []
    ready_sessions = [
        s for s in active if str(s.get("status") or "").lower() in ("ready", "running", "active", "idle", "online")
    ]
    if ready_sessions:
        sess = ready_sessions[0]
        return {
            "takeover_active": bool(sess.get("keep_alive_until") or sess.get("auto_stop_at")),
            "active_session_name": sess.get("session_name"),
            "keep_alive_until": sess.get("keep_alive_until") or sess.get("auto_stop_at"),
            "keep_alive_hhmm": None,
            "notice": None,
            "can_reuse_machine": True,
        }

    return {
        "takeover_active": False,
        "active_session_name": None,
        "keep_alive_until": None,
        "keep_alive_hhmm": None,
        "notice": None,
        "can_reuse_machine": False,
    }


def _target_shot_ids_for_task(task: dict[str, Any], proj_cfg: dict[str, Any], scanned_shots: dict[str, list[dict[str, Any]]]) -> list[str]:
    cfg_shots = [str(s.get("shot_id") or "").strip() for s in (proj_cfg.get("shots") or []) if s.get("shot_id")]
    if cfg_shots:
        sel = task.get("shots_selection")
        if sel:
            try:
                return parse_shots_selection(str(sel), cfg_shots)
            except Exception:
                pass
        return cfg_shots
    return sorted(scanned_shots.keys())


def _format_delivery_payload(task_id: str, delivery: dict[str, Any] | None, *, can_deliver: bool) -> dict[str, Any]:
    if not delivery:
        return {
            "delivered": False,
            "can_deliver": can_deliver,
            "delivery_id": None,
            "preview_url": None,
            "final_9x16_url": None,
            "final_9x16_download_url": None,
            "contact_sheet_url": None,
            "bt709_verified": False,
            "preview_sha256": None,
            "final_9x16_sha256": None,
            "ffprobe_summary": None,
            "shot_ids": [],
            "created_at": None,
        }
    has_sheet = bool(delivery.get("contact_sheet_path") and Path(str(delivery["contact_sheet_path"])).is_file())
    has_preview = bool(delivery.get("preview_mp4_path") and Path(str(delivery["preview_mp4_path"])).is_file())
    has_final = bool(delivery.get("final_9x16_mp4_path") and Path(str(delivery["final_9x16_mp4_path"])).is_file())
    return {
        "delivered": bool(has_final and delivery.get("bt709_verified")),
        "can_deliver": can_deliver,
        "delivery_id": delivery.get("delivery_id"),
        "preview_url": f"/api/tasks/{task_id}/delivery-media/preview" if has_preview else None,
        "final_9x16_url": f"/api/tasks/{task_id}/delivery-media/final_9x16" if has_final else None,
        "final_9x16_download_url": f"/api/tasks/{task_id}/delivery-media/final_9x16?download=1" if has_final else None,
        "contact_sheet_url": f"/api/tasks/{task_id}/delivery-media/contact_sheet" if has_sheet else None,
        "bt709_verified": bool(delivery.get("bt709_verified")),
        "preview_sha256": delivery.get("preview_sha256"),
        "final_9x16_sha256": delivery.get("final_9x16_sha256"),
        "ffprobe_summary": _decode_json_field(delivery.get("ffprobe_summary_json"), None),
        "shot_ids": _decode_json_field(delivery.get("shot_ids_json"), []),
        "created_at": delivery.get("created_at"),
    }


_ACTIVE_RUN_STATES = frozenset({"queued", "starting", "preparing", "running", "pausing"})
_STOPPING_RUN_STATES = frozenset({"stopping", "waiting_post_stop"})
_TERMINAL_RUN_STATES = frozenset({"completed", "done", "failed", "canceled", "aborted"})


def _find_session_settlement(
    db: Any,
    session_name: str,
) -> tuple[bool, dict[str, Any] | None, dict[str, Any] | None, bool, bool]:
    """Query post-stop checks and ledger records for a session so historical un-backfilled runs are not marked pending."""
    if not session_name:
        return False, None, None, False, False

    checks: list[dict[str, Any]] = []
    if hasattr(db, "_all"):
        try:
            checks = db._all(
                "SELECT status, delta_ccu, ccu_is_estimate, force_estimate, ledger_id "
                "FROM post_stop_checks WHERE session_name=? ORDER BY id DESC",
                (session_name,),
            )
        except Exception:
            checks = []

    has_pending = any(str(c.get("status") or "").lower() in ("pending", "running") for c in checks)
    completed_chk = next((c for c in checks if str(c.get("status") or "").lower() == "completed"), None)
    terminal_failed_chk = bool(checks) and not has_pending and completed_chk is None

    matched_ledger: dict[str, Any] | None = None
    is_exact_ledger = False
    if hasattr(db, "ledger_entries"):
        try:
            for entry in db.ledger_entries() or []:
                lsess = str(entry.get("session") or "").strip()
                if not lsess:
                    continue
                if lsess == session_name:
                    matched_ledger = entry
                    is_exact_ledger = True
                    break
                if " + " in lsess and session_name in [p.strip() for p in lsess.split("+")]:
                    matched_ledger = entry
                    is_exact_ledger = False
        except Exception:
            matched_ledger = None

    return has_pending, completed_chk, matched_ledger, is_exact_ledger, terminal_failed_chk


def _build_bill_summary(
    db: Any,
    tasks: Any,
    task: dict[str, Any],
    proj_cfg: dict[str, Any],
    *,
    scan_res: dict[str, Any],
    shots_payload: list[dict[str, Any]],
    rerolls_all: list[dict[str, Any]],
) -> dict[str, Any]:
    task_id = str(task.get("id") or task.get("task_id") or "")
    profile = str(task.get("profile") or proj_cfg.get("profile") or "speed").strip().lower()
    runs = db.list_task_runs(task_id=task_id) if hasattr(db, "list_task_runs") else []

    # Approved CCU cap: list_task_runs returns newest first; prefer latest run ccu_cap, then task approval_json, then config default
    ccu_cap = None
    for r in runs:
        if r.get("ccu_cap") is not None:
            ccu_cap = _parse_float(r.get("ccu_cap"))
            break
    if ccu_cap is None:
        appr = _decode_json_field(task.get("approval_json"), {})
        if isinstance(appr, dict) and appr.get("ccu_cap") is not None:
            ccu_cap = _parse_float(appr.get("ccu_cap"))
    if ccu_cap is None:
        ccu_cap = _parse_float((proj_cfg.get("runtime_limits") or {}).get("default_ccu_cap"))

    # Estimated CCU (prefer test-injected helper, falling back to tasks.estimate_task_resources)
    estimated_ccu = None
    est_fn = getattr(tasks, "estimate_task_resources", None) or estimate_task_resources
    if proj_cfg and callable(est_fn):
        try:
            est = est_fn(
                proj_cfg,
                profile=profile,
                shots_selection=str(task.get("shots_selection") or "ALL"),
                takeover=any(r.get("is_takeover") for r in runs),
            )
            if isinstance(est, dict):
                estimated_ccu = _parse_float(est.get("est_ccu"))
        except Exception:
            estimated_ccu = None

    # Boot/setup duration
    prep_timings = scan_res.get("prep_timings_sec") or []
    prep_duration_sec = round(sum(prep_timings), 2) if prep_timings else None
    if prep_duration_sec is None and any(r.get("is_takeover") for r in runs):
        prep_duration_sec = 0.0

    # Per-shot generation duration breakdown
    shot_durations: list[dict[str, Any]] = []
    for sh in shots_payload:
        takes = sh.get("takes") or []
        if not takes:
            continue
        cur = next((t for t in takes if t.get("is_selected")), None) or takes[0]
        el_sec = _parse_float(cur.get("elapsed_sec"))
        shot_durations.append(
            {
                "shot_id": sh["shot_id"],
                "shot_run_id": cur["shot_run_id"],
                "elapsed_sec": el_sec,
            }
        )

    hard_cnt = sum(1 for r in rerolls_all if r.get("defect_class") == "hard_defect" and r.get("status") not in ("rejected", "preflight_failed"))
    fp_cnt = sum(1 for r in rerolls_all if r.get("defect_class") == "qc_false_positive" and r.get("status") not in ("rejected", "preflight_failed"))

    # Actual CCU & pending-settlement detection (cross-checking post_stop_checks / ledger / task.status)
    task_status = str(task.get("status") or "").lower()
    active_non_takeover = False
    active_takeover_running = False
    # Each entry: (ccu_val, is_estimate, is_takeover)
    resolved_entries: list[tuple[float, bool, bool]] = []
    seen_session_fallbacks: set[str] = set()

    for r in runs:
        st_r = str(r.get("status") or "").lower()
        ph_r = str(r.get("phase") or "").lower()
        mode_r = str(r.get("mode") or "").lower()
        is_takeover = bool(r.get("is_takeover"))
        run_ccu = _parse_float(r.get("actual_ccu"))

        if run_ccu is not None:
            is_est = bool(r.get("actual_ccu_is_estimate")) or is_takeover
            resolved_entries.append((run_ccu, is_est, is_takeover))

        if is_takeover:
            if st_r in _ACTIVE_RUN_STATES or ph_r in _ACTIVE_RUN_STATES:
                active_takeover_running = True
            continue

        if run_ccu is not None:
            continue

        sess_name = str(r.get("session_name") or "").strip()
        has_pending_chk, completed_chk, matched_ledger, is_exact_ledger, terminal_failed_chk = _find_session_settlement(db, sess_name)

        if completed_chk is not None:
            # Post-stop reconciliation completed: no longer pending; read measured CCU from check if needed
            delta = _parse_float(completed_chk.get("delta_ccu"))
            if delta is not None and sess_name and sess_name not in seen_session_fallbacks:
                seen_session_fallbacks.add(sess_name)
                chk_est = bool(completed_chk.get("ccu_is_estimate") or completed_chk.get("force_estimate"))
                resolved_entries.append((delta, chk_est, False))
            continue

        if matched_ledger is not None:
            # Session already recorded in ledger: stopped and settled, no longer pending
            l_ccu = _parse_float(matched_ledger.get("ccu"))
            if is_exact_ledger and l_ccu is not None and sess_name and sess_name not in seen_session_fallbacks:
                seen_session_fallbacks.add(sess_name)
                resolved_entries.append((l_ccu, bool(matched_ledger.get("ccu_is_estimate")), False))
            continue

        if has_pending_chk:
            active_non_takeover = True
            continue

        if mode_r == "mock":
            if st_r in _ACTIVE_RUN_STATES or ph_r in _ACTIVE_RUN_STATES:
                active_non_takeover = True
            continue

        if terminal_failed_chk or (st_r in ("failed", "canceled") and ph_r not in _STOPPING_RUN_STATES):
            continue

        if st_r in _ACTIVE_RUN_STATES or ph_r in _ACTIVE_RUN_STATES or st_r in _STOPPING_RUN_STATES or ph_r in _STOPPING_RUN_STATES:
            active_non_takeover = True
        elif st_r not in _TERMINAL_RUN_STATES and task_status in (_ACTIVE_RUN_STATES | _STOPPING_RUN_STATES):
            active_non_takeover = True

    bill_pending_stop = False
    actual_ccu: float | None = None
    actual_ccu_is_estimate = True

    if runs:
        if active_non_takeover or (not resolved_entries and (task_status == "running" or active_takeover_running)):
            bill_pending_stop = True
        elif resolved_entries:
            actual_ccu = round(sum(val for val, _est, _tk in resolved_entries), 4)
            has_non_est_measured = any((not is_est) and (not is_tk) for _val, is_est, is_tk in resolved_entries)
            any_est = any(is_est or is_tk for _val, is_est, is_tk in resolved_entries)
            actual_ccu_is_estimate = bool(any_est or not has_non_est_measured)
    else:
        # When legacy sample outputs have no panel task_runs rows, fall back to estimated usage in qc_and_preview_summary.json
        fallback_used = _parse_float(scan_res.get("batch_estimated_used_ccu"))
        if fallback_used is not None:
            actual_ccu = round(fallback_used, 4)
            actual_ccu_is_estimate = True

    finalized_shot_count = sum(1 for sh in shots_payload if sh.get("in_target_scope") and sh.get("finalized"))
    unit_cost_per_shot = None
    if not bill_pending_stop and actual_ccu is not None and finalized_shot_count > 0:
        unit_cost_per_shot = round(actual_ccu / finalized_shot_count, 4)

    return {
        "ccu_cap": ccu_cap,
        "estimated_ccu": estimated_ccu,
        "estimated_is_estimate": True,
        "prep_duration_sec": prep_duration_sec,
        "shot_durations": shot_durations,
        "rerolls_hard_defect": hard_cnt,
        "rerolls_qc_false_positive": fp_cnt,
        "actual_ccu": actual_ccu,
        "actual_ccu_is_estimate": actual_ccu_is_estimate,
        "bill_pending_stop": bill_pending_stop,
        "finalized_shot_count": finalized_shot_count,
        "unit_cost_per_shot": unit_cost_per_shot,
        "unit_cost_is_estimate": actual_ccu_is_estimate,
    }


log = logging.getLogger("panel.qc")


def _build_task_qc_payload(db: Any, tasks: Any, power: Any, cfg_getter: Any, task_id: str, *, drive: Any = None) -> dict[str, Any]:
    tid = _validate_safe_token(task_id, "task_id")
    task = db.get_task(tid)
    if not task:
        raise TaskError("task_not_found", f"Task not found: {tid}", 404)

    _, proj_cfg = _load_task_project_cfg(tasks, task)
    profile = str(task.get("profile") or proj_cfg.get("profile") or "speed").strip().lower()
    max_rerolls = _max_rerolls_for_profile(profile)
    machine_status = _resolve_machine_status(db, power)

    scan_res = _scan_task_outputs(tasks, tid, cfg_getter, proj_cfg=proj_cfg, compute_drift=True, probe_missing_media=True)
    shots_takes: dict[str, list[dict[str, Any]]] = scan_res["shots_takes"]

    drive_snap: dict[str, Any] | None = None
    if drive is not None and hasattr(drive, "get_task_qc_snapshot"):
        try:
            drive_snap = drive.get_task_qc_snapshot(tid)
        except Exception as exc:
            log.warning("Failed to read Drive snapshot for task %s: %s", tid, exc)
            drive_snap = None
    shot_raw_by_run_id = (drive_snap or {}).get("shot_raw_by_run_id") or {}
    shot_raw_by_path = (drive_snap or {}).get("shot_raw_by_path") or {}

    reviews_list = db.list_shot_reviews(tid) if hasattr(db, "list_shot_reviews") else []
    reviews_by_shot = {str(r["shot_id"]): r for r in reviews_list if r.get("shot_id")}

    rerolls_all = db.list_shot_rerolls(tid) if hasattr(db, "list_shot_rerolls") else []
    rerolls_by_shot: dict[str, list[dict[str, Any]]] = {}
    for rr in rerolls_all:
        rerolls_by_shot.setdefault(str(rr["shot_id"]), []).append(rr)

    target_ids = _target_shot_ids_for_task(task, proj_cfg, shots_takes)
    target_set = set(target_ids)
    cfg_shots_map = {str(s.get("shot_id")): s for s in (proj_cfg.get("shots") or []) if s.get("shot_id")}

    ordered_shot_ids = list(target_ids)
    for sid in sorted(shots_takes.keys()):
        if sid not in target_set:
            ordered_shot_ids.append(sid)

    available_assets = _list_available_asset_images(tasks, tid)
    runs = db.list_task_runs(task_id=tid) if hasattr(db, "list_task_runs") else []
    active_run = next(
        (
            r
            for r in runs
            if str(r.get("status") or "").lower() in ("queued", "starting", "preparing", "running", "pausing")
            or str(r.get("phase") or "").lower() in ("queued", "starting", "preparing", "running", "pausing")
        ),
        None,
    )

    shots_payload: list[dict[str, Any]] = []
    for idx, sid in enumerate(ordered_shot_ids, start=1):
        sh_cfg = cfg_shots_map.get(sid) or {}
        dialogue, lang = extract_shot_dialogue(sh_cfg) if sh_cfg else ("", "")
        cfg_speaker = str(sh_cfg.get("speaker") or "").strip() or None
        cfg_title = str(sh_cfg.get("title") or "").strip()
        prompt_text = str(sh_cfg.get("prompt") or sh_cfg.get("video_prompt") or "")
        desc_text = str(sh_cfg.get("description") or "").strip()
        if cfg_title:
            title_str = f"{sid} - {cfg_title}"
        elif desc_text:
            title_str = f"{sid} - {desc_text[:18]}"
        else:
            title_str = sid

        raw_takes = shots_takes.get(sid) or []
        rev = reviews_by_shot.get(sid) or {}
        selected_run_id = rev.get("selected_shot_run_id")
        finalized = bool(rev.get("finalized"))
        lip_sync = bool(rev.get("lip_sync"))
        tone_emotion = bool(rev.get("tone_emotion"))
        motion_feel = bool(rev.get("motion_feel"))
        pruned_run_ids = _decode_json_field(rev.get("pruned_run_ids_json"), [])

        takes_clean: list[dict[str, Any]] = []
        valid_run_ids = {t["shot_run_id"] for t in raw_takes}
        effective_selected = selected_run_id if selected_run_id in valid_run_ids else None

        for t in raw_takes:
            item = {k: v for k, v in t.items() if not k.startswith("_")}
            is_sel = bool(effective_selected and item["shot_run_id"] == effective_selected)
            is_cur = is_sel if effective_selected else bool(item["is_latest"])
            item["is_selected"] = is_sel
            item["is_current"] = is_cur
            if drive_snap is not None:
                raw_path_obj = (t.get("_paths") or {}).get("raw")
                matched_drive = None
                if raw_path_obj:
                    try:
                        matched_drive = shot_raw_by_path.get(os.path.normcase(os.path.realpath(raw_path_obj)))
                    except OSError:
                        matched_drive = shot_raw_by_path.get(os.path.normcase(str(raw_path_obj)))
                if matched_drive is None:
                    matched_drive = shot_raw_by_run_id.get(str(item.get("shot_run_id") or ""))
                item["drive"] = dict(matched_drive) if matched_drive else None
            takes_clean.append(item)

        rr_list = rerolls_by_shot.get(sid) or []
        counted_rerolls = sum(1 for r in rr_list if str(r.get("status") or "").lower() not in ("rejected", "preflight_failed"))
        rerolls_remaining = max(0, max_rerolls - counted_rerolls)

        # Single-shot estimate (for reruns)
        reroll_est = None
        if hasattr(tasks, "estimate_single_shot"):
            try:
                est = tasks.estimate_single_shot(
                    tid,
                    sid,
                    takeover=bool(machine_status.get("can_reuse_machine")),
                    profile=profile,
                )
                if isinstance(est, dict):
                    reroll_est = {
                        "est_minutes": _parse_float(est.get("est_minutes")),
                        "est_ccu": _parse_float(est.get("est_ccu")),
                        "is_estimate": True,
                        "takeover": bool(est.get("takeover", machine_status.get("can_reuse_machine"))),
                    }
            except Exception:
                reroll_est = None

        if finalized:
            shot_status = "finalized"
        elif takes_clean:
            shot_status = "pending_review"
        elif active_run and ((active_run.get("current_shot_id") or active_run.get("current_shot")) == sid or task.get("status") == "running"):
            cur_sid = active_run.get("current_shot_id") or active_run.get("current_shot")
            shot_status = "running" if cur_sid == sid else "queued"
        else:
            shot_status = "queued"

        shots_payload.append(
            {
                "shot_id": sid,
                "shot_index": idx,
                "title": title_str,
                "speaker": cfg_speaker,
                "description": desc_text,
                "dialogue": dialogue,
                "dialogue_lang": lang or None,
                "prompt": prompt_text,
                "ref_images": list(sh_cfg.get("ref_images") or []),
                "available_ref_images": available_assets,
                "in_target_scope": sid in target_set,
                "status": shot_status,
                "finalized": finalized,
                "finalized_at": rev.get("finalized_at"),
                "selected_shot_run_id": effective_selected or selected_run_id,
                "pruned_run_ids": pruned_run_ids,
                "human_checks": {
                    "lip_sync": lip_sync,
                    "tone_emotion": tone_emotion,
                    "motion_feel": motion_feel,
                    "all_checked": bool(lip_sync and tone_emotion and motion_feel),
                },
                "reroll_count": counted_rerolls,
                "rerolls_remaining": rerolls_remaining,
                "rerolls": rr_list,
                "reroll_estimate": reroll_est,
                "takes": takes_clean,
            }
        )

    target_shots = [s for s in shots_payload if s["in_target_scope"]]
    total_shots = len(target_shots)
    finished_shots = sum(1 for s in target_shots if s["takes"])
    finalized_shots = sum(1 for s in target_shots if s["finalized"])
    pending_review_shots = sum(1 for s in target_shots if s["takes"] and not s["finalized"])
    all_finalized = bool(total_shots > 0 and finalized_shots == total_shots)

    latest_delivery = db.latest_task_delivery(tid) if hasattr(db, "latest_task_delivery") else None
    delivery_payload = _format_delivery_payload(tid, latest_delivery, can_deliver=all_finalized)
    if drive_snap is not None and drive_snap.get("delivery_drive"):
        delivery_payload["drive"] = drive_snap["delivery_drive"]
    bill_payload = _build_bill_summary(
        db,
        tasks,
        task,
        proj_cfg,
        scan_res=scan_res,
        shots_payload=shots_payload,
        rerolls_all=rerolls_all,
    )

    return {
        "task_id": tid,
        "title": task.get("title") or tid,
        "profile": profile,
        "status": task.get("status"),
        "max_rerolls": max_rerolls,
        "summary": {
            "total_shots": total_shots,
            "finished_shots": finished_shots,
            "finalized_shots": finalized_shots,
            "pending_review_shots": pending_review_shots,
            "all_finalized": all_finalized,
            "can_deliver": all_finalized,
        },
        "machine_status": machine_status,
        "drive_status": (drive_snap or {}).get("drive_status") if drive_snap is not None else None,
        "shots": shots_payload,
        "delivery": delivery_payload,
        "bill": bill_payload,
    }


def _generate_contact_sheet(
    ffmpeg_bin: str,
    ordered_videos: list[Path],
    out_jpg: Path,
) -> Path | None:
    if len(ordered_videos) < 2 or Image is None or ImageDraw is None:
        return None

    thumb_w, thumb_h = 180, 320
    header_h = 34
    pad = 10
    cut_gap = 12
    n_cuts = len(ordered_videos) - 1
    row_w = pad + 6 * thumb_w + 5 * pad + cut_gap + pad
    row_h = header_h + thumb_h + pad
    sheet = Image.new("RGB", (row_w, pad + n_cuts * row_h), (22, 24, 28))
    draw = ImageDraw.Draw(sheet)

    with tempfile.TemporaryDirectory(prefix="framegrid_cut_sheet_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        for cut_idx in range(n_cuts):
            mp4_a = ordered_videos[cut_idx]
            mp4_b = ordered_videos[cut_idx + 1]
            for old in tmp_path.iterdir():
                try:
                    old.unlink()
                except OSError:
                    pass

            pat_a = str(tmp_path / "a_%03d.jpg")
            cmd_a = [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-sseof", "-0.6", "-i", str(mp4_a),
                "-vf", f"scale={thumb_w}:{thumb_h}",
                "-fps_mode", "passthrough",
                pat_a,
            ]
            res_a = subprocess.run(cmd_a, capture_output=True, text=True, timeout=60)
            if res_a.returncode != 0:
                subprocess.run(
                    [
                        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                        "-sseof", "-0.6", "-i", str(mp4_a),
                        "-vf", f"scale={thumb_w}:{thumb_h}",
                        "-vsync", "0",
                        pat_a,
                    ],
                    capture_output=True, text=True, timeout=60,
                )
            a_files = sorted(p for p in tmp_path.iterdir() if p.name.startswith("a_") and p.suffix == ".jpg")[-3:]
            while len(a_files) < 3 and a_files:
                a_files.insert(0, a_files[0])

            pat_b = str(tmp_path / "b_%03d.jpg")
            cmd_b = [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(mp4_b),
                "-vf", f"select='lt(n\\,3)',scale={thumb_w}:{thumb_h}",
                "-fps_mode", "passthrough",
                "-frames:v", "3",
                pat_b,
            ]
            res_b = subprocess.run(cmd_b, capture_output=True, text=True, timeout=60)
            if res_b.returncode != 0:
                subprocess.run(
                    [
                        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(mp4_b),
                        "-vf", f"select='lt(n\\,3)',scale={thumb_w}:{thumb_h}",
                        "-vsync", "0",
                        "-frames:v", "3",
                        pat_b,
                    ],
                    capture_output=True, text=True, timeout=60,
                )
            b_files = sorted(p for p in tmp_path.iterdir() if p.name.startswith("b_") and p.suffix == ".jpg")[:3]
            while len(b_files) < 3 and b_files:
                b_files.append(b_files[-1])

            y_top = pad + cut_idx * row_h
            draw.text((pad, y_top + 8), f"CUT #{cut_idx + 1}: {mp4_a.stem} -> {mp4_b.stem}", fill=(240, 240, 240))
            frames = a_files + b_files
            for i, img_p in enumerate(frames):
                extra_gap = cut_gap if i >= 3 else 0
                x = pad + i * (thumb_w + pad) + extra_gap
                try:
                    with Image.open(img_p) as im:
                        sheet.paste(im.convert("RGB"), (x, y_top + header_h))
                except OSError:
                    pass

    tmp_jpg = out_jpg.with_suffix(".tmp.jpg")
    sheet.save(tmp_jpg, "JPEG", quality=90)
    os.replace(tmp_jpg, out_jpg)
    return out_jpg


_FFMPEG_PRESET_WHITELIST = frozenset(
    {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"}
)


def _run_concat_transcode(
    ffmpeg_bin: str,
    ffprobe_bin: str,
    input_specs: list[dict[str, Any]],
    out_mp4: Path,
    *,
    is_final_delivery: bool,
) -> None:
    """
    Run unified single-shot or multi-shot loudness normalization, BT.709 transcoding, and concatenation.
    Each item in input_specs has {"path": Path, "is_raw_768": bool, "has_audio": bool, "duration_sec": float}.
    """
    # FRAMEGRID_FFMPEG_THREADS and FRAMEGRID_FFMPEG_PRESET allow tests to tune CPU usage;
    # when unset, production defaults (unrestricted threads, preset=medium) remain unchanged.
    raw_threads = str(os.environ.get("FRAMEGRID_FFMPEG_THREADS") or "").strip()
    threads_str = str(int(raw_threads)) if (raw_threads.isdigit() and 1 <= int(raw_threads) <= 16) else None
    raw_preset = str(os.environ.get("FRAMEGRID_FFMPEG_PRESET") or "").strip().lower()
    preset = raw_preset if raw_preset in _FFMPEG_PRESET_WHITELIST else "medium"

    cmd: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    if threads_str is not None:
        cmd.extend(["-threads", threads_str, "-filter_threads", threads_str, "-filter_complex_threads", threads_str])
    filter_parts: list[str] = []
    concat_inputs: list[str] = []

    for idx, spec in enumerate(input_specs):
        cmd.extend(["-i", str(spec["path"])])
        if is_final_delivery and spec.get("is_raw_768"):
            vf = (
                f"[{idx}:v]crop=756:1344:6:0,"
                f"scale=1080:1920:flags=lanczos:in_color_matrix=bt709:out_color_matrix=bt709,"
                f"setsar=1:1,fps=24,"
                f"setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709,"
                f"format=yuv420p[v{idx}]"
            )
        else:
            vf = (
                f"[{idx}:v]scale=1080:1920:flags=lanczos:in_color_matrix=bt709:out_color_matrix=bt709,"
                f"setsar=1:1,fps=24,"
                f"setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709,"
                f"format=yuv420p[v{idx}]"
            )
        filter_parts.append(vf)

        if spec.get("has_audio"):
            # loudnorm internally upsamples to 192kHz for true-peak analysis; explicitly resample back to 48000Hz to prevent 96kHz AAC output
            af = (
                f"[{idx}:a]aresample=48000,"
                f"aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                f"loudnorm=I=-16:TP=-1.5:LRA=11,"
                f"aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a{idx}]"
            )
            filter_parts.append(af)
        else:
            dur = max(0.5, float(spec.get("duration_sec") or 2.0))
            af = f"anullsrc=channel_layout=stereo:sample_rate=48000:d={dur:.3f}[a{idx}]"
            filter_parts.append(af)
        concat_inputs.extend([f"[v{idx}]", f"[a{idx}]"])

    n = len(input_specs)
    if n == 1:
        v_map = "[v0]"
        a_map = "[a0]"
    else:
        filter_parts.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=1[vout][aout]")
        v_map = "[vout]"
        a_map = "[aout]"

    tmp_mp4 = out_mp4.with_suffix(".tmp.mp4")
    cmd.extend(
        [
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            v_map,
            "-map",
            a_map,
            "-c:v",
            "libx264",
            "-crf",
            "18",
            "-preset",
            preset,
            "-pix_fmt",
            "yuv420p",
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
        ]
    )
    if threads_str is not None:
        cmd.extend(["-threads", threads_str])
    cmd.append(str(tmp_mp4))

    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    if res.returncode != 0 or not tmp_mp4.is_file():
        if tmp_mp4.is_file():
            try:
                tmp_mp4.unlink()
            except OSError:
                pass
        err_msg = (res.stderr or res.stdout or "").strip()
        if not err_msg:
            err_msg = f"rc={res.returncode}" if res.returncode != 0 else f"rc={res.returncode} (output missing)"
        raise TaskError(
            "ffmpeg_transcode_failed",
            f"Delivery assembly failed: {err_msg[:400]}",
            422,
        )
    os.replace(tmp_mp4, out_mp4)


_ACTIVE_GATE_RUN_STATES = frozenset({"queued", "starting", "preparing", "running", "pausing", "stopping"})
_TERMINAL_GATE_RUN_STATES = frozenset({"completed", "done", "failed", "canceled", "aborted", "interrupted", "paused"})


def _assert_no_active_run_for_task(db: Any, task_id: str, *, task: dict[str, Any] | None = None) -> None:
    """Check whether the task or any linked run is active; raise 409 Conflict to block finalization and delivery."""
    t = task if task is not None else (db.get_task(task_id) if hasattr(db, "get_task") else None)
    t_status = str((t or {}).get("status") or "").strip().lower()
    if t_status in _ACTIVE_GATE_RUN_STATES:
        raise TaskError(
            "active_run_in_progress",
            "Wait for the active task or rerun to finish or stop before finalizing or assembling delivery.",
            409,
            detail={"task_id": task_id, "task_status": t_status},
        )

    runs = db.list_task_runs(task_id=task_id) if hasattr(db, "list_task_runs") else []
    if not runs and hasattr(db, "active_task_runs"):
        try:
            runs = [r for r in (db.active_task_runs() or []) if str(r.get("task_id") or "") == task_id]
        except Exception:
            runs = []

    for r in runs or []:
        r_status = str(r.get("status") or "").strip().lower()
        r_phase = str(r.get("phase") or "").strip().lower()
        if r_status in _ACTIVE_GATE_RUN_STATES or (
            r_status not in _TERMINAL_GATE_RUN_STATES and r_phase in _ACTIVE_GATE_RUN_STATES
        ):
            raise TaskError(
                "active_run_in_progress",
                "Wait for the active task or rerun to finish or stop before finalizing or assembling delivery.",
                409,
                detail={
                    "task_id": task_id,
                    "run_id": r.get("id"),
                    "run_status": r_status or r_phase,
                },
            )


def create_qc_router(db, tasks, power, cfg_getter, drive=None) -> APIRouter:
    """Build REST router for clip QC, secure media streaming, single-shot reruns, and BT.709 delivery."""
    router = APIRouter()

    def _get_cfg() -> dict[str, Any]:
        if callable(cfg_getter):
            return cfg_getter() or {}
        return cfg_getter or {}

    @router.get("/api/review/overview")
    def api_review_overview():
        try:
            all_tasks = db.list_tasks() if hasattr(db, "list_tasks") else []
            items: list[dict[str, Any]] = []
            for task in all_tasks:
                tid = str(task.get("id") or task.get("task_id") or "").strip()
                if not tid:
                    continue
                _, proj_cfg = _load_task_project_cfg(tasks, task)
                scan_res = _scan_task_outputs(
                    tasks,
                    tid,
                    _get_cfg,
                    proj_cfg=proj_cfg,
                    compute_drift=False,
                    probe_missing_media=False,
                )
                shots_takes = scan_res["shots_takes"]
                latest_deliv = db.latest_task_delivery(tid) if hasattr(db, "latest_task_delivery") else None
                if not shots_takes and not latest_deliv:
                    continue

                target_ids = _target_shot_ids_for_task(task, proj_cfg, shots_takes)
                reviews = db.list_shot_reviews(tid) if hasattr(db, "list_shot_reviews") else []
                rev_map = {str(r["shot_id"]): r for r in reviews if r.get("shot_id")}

                total_shots = len(target_ids)
                finished_shots = sum(1 for sid in target_ids if shots_takes.get(sid))
                finalized_shots = sum(1 for sid in target_ids if bool((rev_map.get(sid) or {}).get("finalized")))
                take_count = sum(len(v) for v in shots_takes.values())
                delivery_ready = bool(total_shots > 0 and finalized_shots == total_shots)
                deliv_fmt = _format_delivery_payload(tid, latest_deliv, can_deliver=delivery_ready)

                ordered_ids = list(target_ids)
                target_set = set(target_ids)
                for extra_sid in sorted(shots_takes.keys()):
                    if extra_sid not in target_set:
                        ordered_ids.append(extra_sid)

                shots_overview: list[dict[str, Any]] = []
                for sid in ordered_ids:
                    rev = rev_map.get(sid) or {}
                    sel_id = rev.get("selected_shot_run_id")
                    t_list = shots_takes.get(sid) or []
                    takes_overview = [
                        {
                            "shot_run_id": t["shot_run_id"],
                            "version": t.get("version"),
                            "seed": t.get("seed"),
                            "is_latest": bool(t.get("is_latest")),
                            "is_selected": bool(sel_id and t["shot_run_id"] == sel_id),
                        }
                        for t in t_list
                    ]
                    cur_tk = next((x for x in takes_overview if x["is_selected"]), None) or (
                        takes_overview[0] if takes_overview else None
                    )
                    shots_overview.append(
                        {
                            "shot_id": sid,
                            "finalized": bool(rev.get("finalized")),
                            "selected_shot_run_id": sel_id,
                            "current_version": cur_tk["version"] if cur_tk else None,
                            "current_seed": cur_tk["seed"] if cur_tk else None,
                            "takes": takes_overview,
                        }
                    )

                items.append(
                    {
                        "task_id": tid,
                        "title": task.get("title") or tid,
                        "profile": str(task.get("profile") or proj_cfg.get("profile") or "speed").lower(),
                        "status": task.get("status"),
                        "finished_shots": finished_shots,
                        "total_shots": total_shots,
                        "finalized_shots": finalized_shots,
                        "take_count": take_count,
                        "delivery_ready": delivery_ready,
                        "delivered": deliv_fmt["delivered"],
                        "bt709_verified": deliv_fmt["bt709_verified"],
                        "preview_url": deliv_fmt["preview_url"],
                        "final_9x16_url": deliv_fmt["final_9x16_url"],
                        "contact_sheet_url": deliv_fmt["contact_sheet_url"],
                        "shots": shots_overview,
                        "updated_at": task.get("updated_at") or task.get("created_at"),
                        "detail_url": f"/tasks/{tid}",
                    }
                )
            items.sort(key=lambda it: str(it.get("updated_at") or ""), reverse=True)
            return {"items": items, "total": len(items)}
        except TaskError as exc:
            return _err_response(exc)

    @router.get("/api/tasks/{task_id}/qc")
    def api_task_qc(task_id: str):
        try:
            return _build_task_qc_payload(db, tasks, power, _get_cfg, task_id, drive=drive)
        except TaskError as exc:
            return _err_response(exc)

    @router.api_route("/api/tasks/{task_id}/media/{shot_run_id}/{kind}", methods=["GET", "HEAD"])
    def api_shot_media(request: Request, task_id: str, shot_run_id: str, kind: str, download: int = 0):
        try:
            fpath = _find_media_file(tasks, task_id, shot_run_id, kind)
            return _build_range_response(request, fpath, download=bool(download))
        except TaskError as exc:
            return _err_response(exc)

    @router.api_route("/api/tasks/{task_id}/delivery-media/{kind}", methods=["GET", "HEAD"])
    def api_delivery_media(request: Request, task_id: str, kind: str, download: int = 0):
        try:
            fpath = _find_delivery_file(db, tasks, task_id, kind)
            return _build_range_response(request, fpath, download=bool(download))
        except TaskError as exc:
            return _err_response(exc)

    @router.put("/api/tasks/{task_id}/shots/{shot_id}/checks")
    async def api_update_shot_checks(request: Request, task_id: str, shot_id: str):
        try:
            tid = _validate_safe_token(task_id, "task_id")
            sid = _validate_safe_token(shot_id, "shot_id")
            task = db.get_task(tid)
            if not task:
                raise TaskError("task_not_found", f"Task not found: {tid}", 404)

            try:
                body = await request.json()
            except Exception as exc:
                raise TaskError("invalid_json", "Request body must be valid JSON", 400) from exc
            if not isinstance(body, dict):
                raise TaskError("invalid_json", "Request body must be a JSON object", 400)

            existing = db.get_shot_review(tid, sid) or {}
            is_finalized = bool(existing.get("finalized"))

            _, proj_cfg = _load_task_project_cfg(tasks, task)
            scan_res = _scan_task_outputs(tasks, tid, _get_cfg, proj_cfg=proj_cfg, compute_drift=False, probe_missing_media=False)
            takes = scan_res["shots_takes"].get(sid) or []
            take_ids = {t["shot_run_id"] for t in takes}

            req_sel = body.get("selected_shot_run_id")
            if req_sel is not None:
                req_sel = _validate_safe_token(str(req_sel), "selected_shot_run_id")
                if req_sel not in take_ids:
                    raise TaskError("invalid_shot_run_id", f"Take {req_sel} does not exist under shot {sid}", 422)
                sel_run_id = req_sel
            else:
                sel_run_id = existing.get("selected_shot_run_id")

            lip_sync = _parse_bool(body.get("lip_sync"), bool(existing.get("lip_sync"))) if "lip_sync" in body else bool(existing.get("lip_sync"))
            tone_emotion = _parse_bool(body.get("tone_emotion"), bool(existing.get("tone_emotion"))) if "tone_emotion" in body else bool(existing.get("tone_emotion"))
            motion_feel = _parse_bool(body.get("motion_feel"), bool(existing.get("motion_feel"))) if "motion_feel" in body else bool(existing.get("motion_feel"))

            if is_finalized:
                if sel_run_id != existing.get("selected_shot_run_id") or not (lip_sync and tone_emotion and motion_feel):
                    raise TaskError(
                        "shot_already_finalized",
                        "This shot is already finalized; human checks and selected take cannot be changed. Run a single-shot rerun to replace it.",
                        422,
                    )

            saved = db.upsert_shot_review(
                tid,
                sid,
                selected_shot_run_id=sel_run_id,
                lip_sync=lip_sync,
                tone_emotion=tone_emotion,
                motion_feel=motion_feel,
            )
            return {
                "ok": True,
                "task_id": tid,
                "shot_id": sid,
                "selected_shot_run_id": saved.get("selected_shot_run_id"),
                "human_checks": {
                    "lip_sync": bool(saved.get("lip_sync")),
                    "tone_emotion": bool(saved.get("tone_emotion")),
                    "motion_feel": bool(saved.get("motion_feel")),
                    "all_checked": bool(saved.get("lip_sync") and saved.get("tone_emotion") and saved.get("motion_feel")),
                },
                "finalized": bool(saved.get("finalized")),
            }
        except TaskError as exc:
            return _err_response(exc)

    @router.post("/api/tasks/{task_id}/shots/{shot_id}/finalize")
    async def api_finalize_shot(request: Request, task_id: str, shot_id: str):
        try:
            tid = _validate_safe_token(task_id, "task_id")
            sid = _validate_safe_token(shot_id, "shot_id")
            task = db.get_task(tid)
            if not task:
                raise TaskError("task_not_found", f"Task not found: {tid}", 404)
            _assert_no_active_run_for_task(db, tid, task=task)

            body: dict[str, Any] = {}
            raw_bytes = await request.body()
            if raw_bytes.strip():
                try:
                    parsed = json.loads(raw_bytes.decode("utf-8"))
                    if isinstance(parsed, dict):
                        body = parsed
                except Exception as exc:
                    raise TaskError("invalid_json", "Request body must be valid JSON", 400) from exc

            existing = db.get_shot_review(tid, sid) or {}
            lip_sync = bool(existing.get("lip_sync"))
            tone_emotion = bool(existing.get("tone_emotion"))
            motion_feel = bool(existing.get("motion_feel"))
            missing_checks = [
                name
                for name, ok in (
                    ("lip_sync", lip_sync),
                    ("tone_emotion", tone_emotion),
                    ("motion_feel", motion_feel),
                )
                if not ok
            ]
            if missing_checks:
                raise TaskError(
                    "human_checks_incomplete",
                    "Confirm all three manual checks (lip sync, tone/emotion, motion/feel) before finalizing.",
                    422,
                    detail={"missing_checks": missing_checks},
                )

            _, proj_cfg = _load_task_project_cfg(tasks, task)
            scan_res = _scan_task_outputs(tasks, tid, _get_cfg, proj_cfg=proj_cfg, compute_drift=False, probe_missing_media=False)
            takes = scan_res["shots_takes"].get(sid) or []
            take_by_id = {t["shot_run_id"]: t for t in takes}

            req_sel = body.get("selected_shot_run_id")
            sel_run_id = _validate_safe_token(str(req_sel), "selected_shot_run_id") if req_sel else existing.get("selected_shot_run_id")
            if not sel_run_id:
                if len(takes) == 1:
                    sel_run_id = takes[0]["shot_run_id"]
                else:
                    raise TaskError("selected_take_required", "Select a take to finalize first.", 422)

            if sel_run_id not in take_by_id:
                raise TaskError("selected_media_missing", f"Artifact directory or media not found for selected take {sel_run_id}", 422)

            sel_take = take_by_id[sel_run_id]
            sel_paths = sel_take.get("_paths") or {}
            if not ((sel_paths.get("9x16") and Path(sel_paths["9x16"]).is_file()) or (sel_paths.get("raw") and Path(sel_paths["raw"]).is_file())):
                raise TaskError("selected_media_missing", f"Video file missing for selected take {sel_run_id}", 422)

            outputs_root = _outputs_root(tasks, tid)
            run_dir_map = scan_res["run_dir_map"]
            old_pruned = _decode_json_field(existing.get("pruned_run_ids_json"), [])
            pruned_run_ids = list(old_pruned) if isinstance(old_pruned, list) else []

            # Physically prune unselected takes under the same shot_id (never delete across shots or remove the selected take)
            for other in takes:
                other_id = other["shot_run_id"]
                if other_id == sel_run_id or other.get("shot_id") != sid:
                    continue
                for entry in run_dir_map.get(other_id) or []:
                    if entry.get("shot_id") != sid:
                        continue
                    take_dir = entry.get("take_dir")
                    if isinstance(take_dir, Path) and take_dir.is_dir():
                        safe_dir = _assert_inside_outputs(outputs_root, take_dir)
                        shutil.rmtree(safe_dir, ignore_errors=False)
                    nested_dup = entry.get("nested_dup_dir")
                    if isinstance(nested_dup, Path) and nested_dup.is_dir():
                        safe_dup = _assert_inside_outputs(outputs_root, nested_dup)
                        shutil.rmtree(safe_dup, ignore_errors=True)
                    tar_file = entry.get("tar_file")
                    if isinstance(tar_file, Path) and tar_file.is_file():
                        safe_tar = _assert_inside_outputs(outputs_root, tar_file)
                        safe_tar.unlink(missing_ok=True)
                if other_id not in pruned_run_ids:
                    pruned_run_ids.append(other_id)

            fin_at = now_iso()
            saved = db.upsert_shot_review(
                tid,
                sid,
                selected_shot_run_id=sel_run_id,
                lip_sync=True,
                tone_emotion=True,
                motion_feel=True,
                finalized=True,
                finalized_at=fin_at,
                pruned_run_ids_json=pruned_run_ids,
            )
            db.add_event("shot_finalized", f"Shot {sid} finalized ({sel_run_id})", {"task_id": tid, "shot_id": sid, "selected_shot_run_id": sel_run_id, "pruned_run_ids": pruned_run_ids})

            return {
                "ok": True,
                "task_id": tid,
                "shot_id": sid,
                "selected_shot_run_id": saved.get("selected_shot_run_id"),
                "finalized": True,
                "finalized_at": saved.get("finalized_at"),
                "pruned_run_ids": pruned_run_ids,
            }
        except TaskError as exc:
            return _err_response(exc)

    @router.post("/api/tasks/{task_id}/shots/{shot_id}/reroll")
    async def api_reroll_shot(request: Request, task_id: str, shot_id: str):
        try:
            tid = _validate_safe_token(task_id, "task_id")
            sid = _validate_safe_token(shot_id, "shot_id")
            task = db.get_task(tid)
            if not task:
                raise TaskError("task_not_found", f"Task not found: {tid}", 404)

            cfg_path, proj_cfg = _load_task_project_cfg(tasks, task)
            if not cfg_path or not proj_cfg:
                raise TaskError("config_missing", "Task storyboard config file is missing; cannot start single-shot rerun", 422)

            shots_list = proj_cfg.get("shots") or []
            shot_entry = next((s for s in shots_list if str(s.get("shot_id") or "").strip() == sid), None)
            if not shot_entry:
                raise TaskError("shot_not_found", f"Shot {sid} not found in storyboard config", 404)
            cfg_backup = json.loads(json.dumps(proj_cfg))

            content_type = (request.headers.get("content-type") or "").lower()
            upload_file = None
            if "multipart/form-data" in content_type:
                try:
                    form = await request.form()
                    fields = {k: v for k, v in form.items() if not hasattr(v, "read")}
                    upload_file = form.get("ref_image_file")
                    if upload_file is not None and not hasattr(upload_file, "read"):
                        upload_file = None
                except (AssertionError, RuntimeError):
                    # Fallback for minimal environments without python-multipart: parse multipart/form-data via stdlib
                    raw_body = await request.body()
                    raw_ct = request.headers.get("content-type") or ""
                    mime_header = f"Content-Type: {raw_ct}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
                    msg = BytesParser(policy=email_default).parsebytes(mime_header + raw_body)
                    fields = {}
                    for part in msg.iter_parts():
                        name = part.get_param("name", header="content-disposition")
                        if not name:
                            continue
                        fname = part.get_filename()
                        payload = part.get_payload(decode=True) or b""
                        if fname is not None:
                            if name == "ref_image_file" and fname:
                                class _MemUpload:
                                    def __init__(self, filename: str, data: bytes) -> None:
                                        self.filename = filename
                                        self._data = data
                                    async def read(self) -> bytes:
                                        return self._data
                                upload_file = _MemUpload(fname, payload)
                        else:
                            fields[name] = payload.decode("utf-8", errors="replace")
            else:
                try:
                    fields = await request.json()
                except Exception as exc:
                    raise TaskError("invalid_json", "Request body must be valid JSON or multipart form data", 400) from exc
                if not isinstance(fields, dict):
                    raise TaskError("invalid_json", "Request body must be a JSON object", 400)

            reason_type = str(fields.get("reason_type") or "").strip()
            if reason_type not in ("prompt_ambiguity", "bad_ref_image", "seed_only"):
                raise TaskError("invalid_reason_type", "Rerun reason must be one of: prompt_ambiguity / bad_ref_image / seed_only", 422)

            defect_class = str(fields.get("defect_class") or "").strip()
            if defect_class not in ("hard_defect", "qc_false_positive"):
                raise TaskError("invalid_defect_class", "Defect class must be hard_defect or qc_false_positive", 422)

            ccu_cap = _parse_float(fields.get("ccu_cap"))
            if ccu_cap is None or ccu_cap <= 0:
                raise TaskError("invalid_ccu_cap", "Single-shot rerun requires a positive CCU cap (> 0)", 422)
            confirmed_over_30 = _parse_bool(fields.get("confirmed_over_30"), False)
            if ccu_cap > 30.0 and not confirmed_over_30:
                raise TaskError("confirm_over_30_required", "Explicit confirmation (confirmed_over_30=true) is required when CCU cap exceeds 30", 422)

            profile = str(task.get("profile") or proj_cfg.get("profile") or "speed").strip().lower()
            req_profile = str(fields.get("profile") or fields.get("reroll_profile") or "").strip().lower()
            eff_profile = "speed" if profile == "speed" else (req_profile if req_profile in ("speed", "standard", "quality") else profile)
            if eff_profile == "speed" and defect_class != "hard_defect":
                raise TaskError(
                    "speed_reroll_hard_defect_only",
                    "Speed rerun (speed profile) is reserved for hard defects such as glitches or anatomical distortion; use Standard rerun for all other cases.",
                    422,
                    detail={"profile": profile, "eff_profile": eff_profile, "defect_class": defect_class},
                )

            max_rerolls = _max_rerolls_for_profile(profile)
            existing_rerolls = db.list_shot_rerolls(tid, sid) if hasattr(db, "list_shot_rerolls") else []
            used_cnt = sum(1 for r in existing_rerolls if str(r.get("status") or "").lower() not in ("rejected", "preflight_failed"))
            if used_cnt >= max_rerolls:
                raise TaskError(
                    "reroll_limit_exceeded",
                    f"Profile '{profile}' allows at most {max_rerolls} rerun(s) per shot; limit reached.",
                    422,
                    detail={"profile": profile, "max_rerolls": max_rerolls, "used_rerolls": used_cnt},
                )

            fix_note = str(fields.get("fix_note") or "").strip()
            new_prompt = str(fields.get("new_prompt") or "").strip()
            ref_image_name = str(fields.get("ref_image_name") or "").strip()

            if reason_type == "prompt_ambiguity" and not (new_prompt or fix_note):
                raise TaskError("reroll_reason_detail_required", "Provide an updated prompt or fix note when selecting prompt_ambiguity", 422)

            task_root = _task_root(tasks, tid)
            assets_dir = task_root / "assets"
            assets_dir.mkdir(parents=True, exist_ok=True)
            assets_real = os.path.realpath(assets_dir)

            updated_ref_name: str | None = None
            created_upload_path: Path | None = None
            if reason_type == "bad_ref_image":
                if upload_file is not None and getattr(upload_file, "filename", None):
                    raw_fn = Path(str(upload_file.filename)).name
                    if not is_valid_asset_filename(raw_fn):
                        raise TaskError("invalid_asset_filename", f"Invalid reference image filename: {raw_fn}", 422)
                    ext = Path(raw_fn).suffix.lower()
                    if ext not in _ALLOWED_IMAGE_EXTS:
                        raise TaskError("invalid_asset_extension", f"Only {', '.join(sorted(_ALLOWED_IMAGE_EXTS))} image formats are supported", 422)
                    file_bytes = await upload_file.read()
                    if not file_bytes or len(file_bytes) > _MAX_UPLOAD_IMAGE_BYTES:
                        raise TaskError("invalid_asset_size", "Uploaded reference image is empty or exceeds the 50MB limit", 422)
                    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(raw_fn).stem).strip("._-") or "ref"
                    safe_stem = safe_stem[:48]
                    unique_fn = f"reroll_{sid}_{uuid.uuid4().hex[:8]}_{safe_stem}{ext}"
                    dest = Path(os.path.realpath(assets_dir / unique_fn))
                    while dest.exists():
                        unique_fn = f"reroll_{sid}_{uuid.uuid4().hex[:8]}_{safe_stem}{ext}"
                        dest = Path(os.path.realpath(assets_dir / unique_fn))
                    if os.path.commonpath([assets_real, str(dest)]) != assets_real:
                        raise TaskError("path_traversal_denied", "Invalid reference image path", 403)
                    dest.write_bytes(file_bytes)
                    created_upload_path = dest
                    updated_ref_name = unique_fn
                    img_sha = compute_sha256_bytes(file_bytes)
                elif ref_image_name:
                    if not is_valid_asset_filename(ref_image_name):
                        raise TaskError("invalid_asset_filename", f"Invalid reference image filename: {ref_image_name}", 422)
                    dest = Path(os.path.realpath(assets_dir / ref_image_name))
                    if os.path.commonpath([assets_real, str(dest)]) != assets_real or not dest.is_file():
                        raise TaskError("asset_not_found", f"Reference image not found in task asset library: {ref_image_name}", 422)
                    updated_ref_name = ref_image_name
                    img_sha = compute_sha256_bytes(dest.read_bytes())
                else:
                    raise TaskError("ref_image_required", "Upload a new image or select an existing reference image when selecting bad_ref_image", 422)

            reroll_id: str | None = None
            try:
                if reason_type == "bad_ref_image" and updated_ref_name:
                    # Register in input_assets.images (so 0-CCU self-check passes) and replace the first ref_images entry on this shot
                    input_assets = proj_cfg.setdefault("input_assets", {})
                    images_meta = input_assets.setdefault("images", {})
                    already_defined = any(isinstance(v, dict) and v.get("filename") == updated_ref_name for v in images_meta.values())
                    if not already_defined:
                        key_name = f"reroll_{sid}_{uuid.uuid4().hex[:6]}"
                        images_meta[key_name] = {
                            "filename": updated_ref_name,
                            "sha256": img_sha,
                            "role": f"reroll_{sid}",
                        }
                    old_refs = list(shot_entry.get("ref_images") or [])
                    if old_refs:
                        replaced_old = old_refs[0]
                        shot_entry["ref_images"] = [updated_ref_name] + old_refs[1:]
                        if shot_entry.get("binding_notes") and replaced_old:
                            shot_entry["binding_notes"] = str(shot_entry["binding_notes"]).replace(replaced_old, updated_ref_name)
                    else:
                        shot_entry["ref_images"] = [updated_ref_name]
                    if not fix_note:
                        fix_note = f"Replaced reference image: {updated_ref_name}"

                if new_prompt:
                    shot_entry["prompt"] = new_prompt
                    if not fix_note:
                        fix_note = "Rerun after prompt edit"

                # Allocate a fresh random/incrementing integer seed not used by previous takes
                scan_res = _scan_task_outputs(tasks, tid, _get_cfg, proj_cfg=proj_cfg, compute_drift=False, probe_missing_media=False)
                used_seeds: set[int] = set()
                for t in scan_res["shots_takes"].get(sid) or []:
                    if t.get("seed") is not None:
                        used_seeds.add(int(t["seed"]))
                for rr in existing_rerolls:
                    for sk in ("old_seed", "new_seed"):
                        if rr.get(sk) is not None:
                            used_seeds.add(int(rr[sk]))

                old_seed_list = [int(x) for x in (shot_entry.get("seeds") or []) if str(x).isdigit()]
                old_seed = old_seed_list[0] if old_seed_list else (max(used_seeds) if used_seeds else 2026110000)
                used_seeds.add(old_seed)

                new_seed = (old_seed + 101) if (old_seed + 101) not in used_seeds else random.randint(1000000000, 2147483647)
                while new_seed in used_seeds:
                    new_seed = random.randint(1000000000, 2147483647)

                shot_entry["seeds"] = [new_seed]
                save_json_utf8_no_bom(cfg_path, proj_cfg)

                reroll_id = f"RR-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
                reroll_rec = db.create_shot_reroll(
                    {
                        "reroll_id": reroll_id,
                        "task_id": tid,
                        "shot_id": sid,
                        "reason_type": reason_type,
                        "defect_class": defect_class,
                        "fix_note": fix_note or reason_type,
                        "old_seed": old_seed,
                        "new_seed": new_seed,
                        "run_id": None,
                        "status": "queued",
                    }
                )

                exec_res = tasks.execute_shot_reroll(
                    tid,
                    sid,
                    ccu_cap,
                    confirmed_over_30=confirmed_over_30,
                    reroll_id=reroll_id,
                    config_path=str(cfg_path),
                    new_seed=new_seed,
                )
            except TaskError as exc:
                # Pre-run self-check or runtime validation failed before execution: roll back quota, restore config, and remove newly uploaded file
                if reroll_id:
                    try:
                        db.update_shot_reroll(reroll_id, status="rejected")
                    except Exception:
                        pass
                try:
                    save_json_utf8_no_bom(cfg_path, cfg_backup)
                except Exception:
                    pass
                if created_upload_path is not None:
                    try:
                        created_upload_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise exc
            except Exception as exc:
                if reroll_id:
                    try:
                        db.update_shot_reroll(reroll_id, status="rejected")
                    except Exception:
                        pass
                try:
                    save_json_utf8_no_bom(cfg_path, cfg_backup)
                except Exception:
                    pass
                if created_upload_path is not None:
                    try:
                        created_upload_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise TaskError("reroll_failed", f"Failed to start single-shot rerun: {exc}", 500) from exc

            run_id = None
            rr_status = "running"
            if isinstance(exec_res, dict):
                run_obj = exec_res.get("run") if isinstance(exec_res.get("run"), dict) else {}
                rr_obj = exec_res.get("reroll") if isinstance(exec_res.get("reroll"), dict) else {}
                run_id = exec_res.get("run_id") or run_obj.get("id") or rr_obj.get("run_id")
                rr_status = str(rr_obj.get("status") or exec_res.get("status") or run_obj.get("status") or "running")
            db.update_shot_reroll(reroll_id, run_id=run_id, status=rr_status)

            # If this shot was previously finalized, mark it as pending re-review (old and new takes coexist until re-finalized)
            prev_rev = db.get_shot_review(tid, sid)
            if prev_rev and prev_rev.get("finalized"):
                db.upsert_shot_review(tid, sid, finalized=False, finalized_at=None)

            return {
                "ok": True,
                "reroll_id": reroll_rec.get("reroll_id") or reroll_id,
                "task_id": tid,
                "shot_id": sid,
                "reason_type": reason_type,
                "defect_class": defect_class,
                "ref_image_name": updated_ref_name,
                "old_seed": old_seed,
                "new_seed": new_seed,
                "run_id": run_id,
                "status": str(rr_status or "running"),
                "rerolls_remaining": max(0, max_rerolls - (used_cnt + 1)),
            }
        except TaskError as exc:
            return _err_response(exc)

    @router.post("/api/tasks/{task_id}/deliver")
    def api_deliver_task(task_id: str):
        try:
            tid = _validate_safe_token(task_id, "task_id")
            task = db.get_task(tid)
            if not task:
                raise TaskError("task_not_found", f"Task not found: {tid}", 404)
            _assert_no_active_run_for_task(db, tid, task=task)

            _, proj_cfg = _load_task_project_cfg(tasks, task)
            scan_res = _scan_task_outputs(tasks, tid, _get_cfg, proj_cfg=proj_cfg, compute_drift=False, probe_missing_media=False)
            shots_takes = scan_res["shots_takes"]
            target_ids = _target_shot_ids_for_task(task, proj_cfg, shots_takes)
            if not target_ids:
                raise TaskError("shots_not_all_finalized", "No deliverable target shots found in this task", 422)

            reviews = db.list_shot_reviews(tid) if hasattr(db, "list_shot_reviews") else []
            rev_map = {str(r["shot_id"]): r for r in reviews if r.get("shot_id")}

            not_finalized = [sid for sid in target_ids if not bool((rev_map.get(sid) or {}).get("finalized"))]
            if not_finalized:
                raise TaskError(
                    "shots_not_all_finalized",
                    f"Shots not yet finalized: {', '.join(not_finalized)}. Finalize all shots before assembling delivery.",
                    422,
                    detail={"unfinalized_shots": not_finalized},
                )

            cfg = _get_cfg()
            ffmpeg_bin = resolve_media_bin("ffmpeg", cfg)
            ffprobe_bin = resolve_media_bin("ffprobe", cfg)
            if not ffmpeg_bin or not ffprobe_bin:
                raise TaskError("media_bin_missing", "Local full ffmpeg or ffprobe executable is not configured; cannot assemble delivery.", 422)

            outputs_root = _outputs_root(tasks, tid)
            preview_specs: list[dict[str, Any]] = []
            final_specs: list[dict[str, Any]] = []
            contact_inputs: list[Path] = []

            for sid in target_ids:
                rev = rev_map[sid]
                sel_run_id = str(rev.get("selected_shot_run_id") or "").strip()
                takes = {t["shot_run_id"]: t for t in (shots_takes.get(sid) or [])}
                take = takes.get(sel_run_id)
                if not take:
                    raise TaskError("selected_media_missing", f"Artifacts missing for finalized take {sel_run_id} of shot {sid}", 422)
                paths = take.get("_paths") or {}
                p_9x16 = paths.get("9x16")
                p_raw = paths.get("raw")
                if not (p_9x16 or p_raw):
                    raise TaskError("selected_media_missing", f"Video file missing for shot {sid}", 422)

                # Preview concat input: prefer 9x16, falling back to raw
                prev_src = p_9x16 or p_raw
                prev_probe = _ffprobe_media(ffprobe_bin, prev_src)
                preview_specs.append(
                    {
                        "path": prev_src,
                        "is_raw_768": False,
                        "has_audio": bool(prev_probe.get("has_audio_stream")),
                        "duration_sec": float(prev_probe.get("duration_sec") or take.get("duration_sec") or 2.0),
                    }
                )
                contact_inputs.append(prev_src)

                # Final 9:16 delivery input: prefer raw_768x1344 (crop=756:1344:6:0), falling back to 9x16
                fin_src = p_raw or p_9x16
                fin_probe = _ffprobe_media(ffprobe_bin, fin_src)
                is_raw_768 = bool(
                    p_raw is not None
                    and fin_src == p_raw
                    and int(fin_probe.get("width") or 0) == 768
                    and int(fin_probe.get("height") or 0) == 1344
                )
                final_specs.append(
                    {
                        "path": fin_src,
                        "is_raw_768": is_raw_768,
                        "has_audio": bool(fin_probe.get("has_audio_stream")),
                        "duration_sec": float(fin_probe.get("duration_sec") or take.get("duration_sec") or 2.0),
                    }
                )

            delivery_dir = outputs_root / "delivery"
            delivery_dir.mkdir(parents=True, exist_ok=True)
            _assert_inside_outputs(outputs_root, delivery_dir)

            preview_mp4 = _assert_inside_outputs(outputs_root, delivery_dir / "preview_concat.mp4")
            final_mp4 = _assert_inside_outputs(outputs_root, delivery_dir / "final_delivery_9x16_1080x1920.mp4")
            sheet_jpg = _assert_inside_outputs(outputs_root, delivery_dir / "cut_points_contact_sheet.jpg")

            _run_concat_transcode(ffmpeg_bin, ffprobe_bin, preview_specs, preview_mp4, is_final_delivery=False)
            _run_concat_transcode(ffmpeg_bin, ffprobe_bin, final_specs, final_mp4, is_final_delivery=True)

            made_sheet = _generate_contact_sheet(ffmpeg_bin, contact_inputs, sheet_jpg)
            sheet_path_str = str(made_sheet) if made_sheet and made_sheet.is_file() else None

            # Verify final deliverable resolution, frame rate, BT.709 color tags, and 48kHz audio sample rate via ffprobe
            final_probe = _ffprobe_media(ffprobe_bin, final_mp4, use_cache=False)
            width_ok = int(final_probe.get("width") or 0) == 1080
            height_ok = int(final_probe.get("height") or 0) == 1920
            fps_val = final_probe.get("fps")
            fps_ok = bool(fps_val is not None and abs(float(fps_val) - 24.0) < 0.1)
            cs_ok = str(final_probe.get("color_space") or "").lower() == "bt709"
            cp_ok = str(final_probe.get("color_primaries") or "").lower() == "bt709"
            ct_ok = str(final_probe.get("color_trc") or "").lower() == "bt709"
            audio_sr = int(final_probe.get("audio_sample_rate") or 0)
            audio_ok = audio_sr == 48000
            bt709_verified = bool(width_ok and height_ok and fps_ok and cs_ok and cp_ok and ct_ok)

            if not bt709_verified:
                raise TaskError(
                    "bt709_verification_failed",
                    "Final delivery failed ffprobe verification for BT.709 / 1080x1920 / 24fps",
                    422,
                    detail={
                        "width": final_probe.get("width"),
                        "height": final_probe.get("height"),
                        "fps": fps_val,
                        "color_space": final_probe.get("color_space"),
                        "color_primaries": final_probe.get("color_primaries"),
                        "color_trc": final_probe.get("color_trc"),
                    },
                )

            if not audio_ok:
                raise TaskError(
                    "audio_sample_rate_verification_failed",
                    f"Final delivery audio sample rate check failed (actual {audio_sr or 'unknown'} Hz; expected 48000 Hz)",
                    422,
                    detail={
                        "audio_sample_rate": final_probe.get("audio_sample_rate"),
                        "expected_audio_sample_rate": 48000,
                    },
                )

            preview_sha = _compute_file_sha256(preview_mp4)
            final_sha = _compute_file_sha256(final_mp4)
            probe_summary = {
                "width": final_probe.get("width"),
                "height": final_probe.get("height"),
                "fps": fps_val,
                "duration_sec": final_probe.get("duration_sec"),
                "color_space": final_probe.get("color_space"),
                "color_primaries": final_probe.get("color_primaries"),
                "color_trc": final_probe.get("color_trc"),
                "pix_fmt": final_probe.get("pix_fmt"),
                "codec_name": final_probe.get("codec_name"),
                "audio_sample_rate": audio_sr,
            }

            created = db.create_task_delivery(
                {
                    "task_id": tid,
                    "preview_mp4_path": str(preview_mp4),
                    "preview_sha256": preview_sha,
                    "final_9x16_mp4_path": str(final_mp4),
                    "final_9x16_sha256": final_sha,
                    "contact_sheet_path": sheet_path_str,
                    "bt709_verified": True,
                    "ffprobe_summary_json": probe_summary,
                    "shot_ids_json": target_ids,
                }
            )
            db.add_event(
                "task_delivered",
                f"Task {tid} delivery assembly completed and passed BT.709 verification",
                {"task_id": tid, "delivery_id": created.get("delivery_id"), "final_9x16_sha256": final_sha},
            )
            return {
                "ok": True,
                "delivery": _format_delivery_payload(tid, created, can_deliver=True),
            }
        except TaskError as exc:
            return _err_response(exc)

    return router
