"""Task engine: storyboard calculator, task CRUD, 0-CCU self-check, single-task approval guardrails, and run orchestration."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from typing import Any, Callable
import uuid

from . import config as panel_config_mod
from . import db as db_mod
from .colab_adapter import RealColab


FPS = 24.0
END_SILENCE_MARGIN_SEC = 1.05
MAX_SPOKEN_CHARS_PER_SEC = 3.6
SPEED_EPSILON = 1e-6
MAX_REF_IMAGES_PER_SHOT = 3
OVER_30_CCU_THRESHOLD = 30.0
DEFAULT_G4_RATE_PER_HOUR = 10.05
SMALL_ASSET_MAX_BYTES = 20 * 1024 * 1024
_PROC_ROOT = Path("/proc")


def _is_posix() -> bool:
    return os.name != "nt"

DEMO_TRAILER_PROJECT_ID = "sample-01-neon-skyline"
DEMO_TRAILER_PROJECT_IDS = frozenset({"neon-skyline-v2", "sample-01-neon-skyline"})
EXPECTED_S1_S12_FRAMES = [158, 226, 124, 158, 90, 73, 243, 294, 73, 260, 192, 311]
STUDIO_WORKSPACE_TASK_ID = panel_config_mod.STUDIO_WORKSPACE_TASK_ID
SYSTEM_WORKSPACE_SOURCE_TYPE = "system_workspace"

PLACEHOLDER_TOKENS = (
    "<SHA256_PLACEHOLDER>",
    "<DRIVE_FILE_ID_PLACEHOLDER>",
)

TASK_STATUSES = (
    "draft",
    "self_check_failed",
    "pending_approval",
    "approved",
    "running",
    "paused",
    "interrupted",
    "completed",
    "aborted",
    "failed",
)

TERMINAL_TASK_STATUSES = {"completed", "aborted", "failed", "paused", "interrupted"}
ACTIVE_TASK_STATUSES = {"running"}

_RUN_PHASE_LABELS = {
    "starting": "Starting",
    "queued": "Queued",
    "bootstrap": "Preparing runtime & models",
    "bootstrap_ready": "Runtime ready",
    "running_shots": "Generating shots & QC",
    "stopping": "Stopping & reconciling",
    "completed": "Completed",
    "paused": "Paused safely",
    "interrupted": "Interrupted by restart",
    "aborted": "Aborted",
    "failed": "Failed",
}

_D_TAG_RE = re.compile(r"<d>(.*?)</d>", re.DOTALL | re.IGNORECASE)
_LEADING_LANG_RE = re.compile(r"^\s*(\[[^\]]+\])\s*(.*)$", re.DOTALL)
_ANY_LANG_TAG_RE = re.compile(r"\[[^\]]+\]")
_S_TOKEN_RE = re.compile(r"^[A-Za-z]*\d+[A-Za-z0-9_]*$")

_QC_LOG_RE = re.compile(
    r"\[ORCH\]\s+QC\s+\[([^\]]+)\]:\s*passed=(True|False),\s*frames=(\d+)/(\d+),\s*res=([^,\s]+)",
    re.IGNORECASE,
)
_BOOTSTRAP_READY_RE = re.compile(r"Bootstrap READY in\s+([0-9.]+)s", re.IGNORECASE)
_SESSION_NEW_RE = re.compile(r"new\s+-s\s+([A-Za-z0-9._-]+)", re.IGNORECASE)
_SHOT_LOG_RE = re.compile(r"\b(S\d{1,3}[A-Za-z0-9_]*)\b")
_TAKEOVER_USAGE_RE = re.compile(r"^TAKEOVER_USAGE\s+(\{.*\})\s*$")


class TaskError(Exception):
    """Domain error with explicit HTTP status code and machine-readable code."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)
        self.detail = detail or {}


def compute_sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_sha256_file(path: Path | str, chunk_size: int = 1024 * 1024) -> str:
    """Stream-hash a local file with SHA-256 and return its lowercase hex digest."""
    p = Path(path)
    h = hashlib.sha256()
    with p.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def load_json_utf8(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8-sig")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TaskError("invalid_config_json", f"Config root must be a JSON object: {path.name}", status_code=422)
    return data


def save_json_utf8_no_bom(path: Path, data: dict[str, Any]) -> tuple[str, str]:
    """Write JSON formatted with UTF-8 (strictly without BOM) atomically via temp file + fsync + os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    raw = text.encode("utf-8")
    tmp_path = path.parent / f".tmp_{path.name}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()
        raise
    return text, compute_sha256_bytes(raw)


def is_placeholder_value(val: Any) -> bool:
    if val is None:
        return True
    s = str(val).strip()
    if not s:
        return True
    if any(tok in s for tok in PLACEHOLDER_TOKENS):
        return True
    return s.startswith("<") and s.endswith(">")


def is_self_anchored_audio(filename: str) -> bool:
    return str(filename).strip().endswith("_short.wav")


_WIN_INVALID_CHARS = frozenset(':*?"<>|')
_WIN_RESERVED_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def is_valid_asset_filename(filename: Any) -> bool:
    """Return True if filename is a safe, non-placeholder basename for local assets."""
    if not isinstance(filename, str):
        return False
    if filename != filename.strip():
        s = filename.strip()
    else:
        s = filename
    if not s or is_placeholder_value(s):
        return False
    if s in (".", "..") or s.endswith((" ", ".")):
        return False
    if "/" in s or "\\" in s or ".." in s:
        return False
    if any(ch in _WIN_INVALID_CHARS or ord(ch) < 32 for ch in s):
        return False
    stem = s.split(".", 1)[0].upper()
    if stem in _WIN_RESERVED_STEMS:
        return False
    return True


def valid_frames(k: int) -> int:
    if isinstance(k, bool) or not isinstance(k, int) or k < 0:
        raise TaskError("invalid_frames_k", f"k must be a non-negative integer, got: {k!r}", status_code=422)
    return 17 * k + 5


def is_valid_frames(frames: Any) -> bool:
    return (
        isinstance(frames, int)
        and not isinstance(frames, bool)
        and frames >= 5
        and (frames - 5) % 17 == 0
    )


def strip_dialogue_tags(text: str) -> str:
    return _ANY_LANG_TAG_RE.sub("", text or "")


def count_spoken_chars(dialogue_text: str) -> int:
    cleaned = strip_dialogue_tags(dialogue_text)
    return sum(1 for ch in cleaned if ("\u4e00" <= ch <= "\u9fff") or ch.isalnum())


def extract_shot_dialogue(shot: dict[str, Any]) -> tuple[str, str]:
    """Extract (plain dialogue text without language tag, leading language tag) from a shot."""
    prompt = str(shot.get("prompt") or "")
    matches = _D_TAG_RE.findall(prompt)
    if matches:
        first_lang = "[English]"
        cleaned_parts: list[str] = []
        for idx, raw_part in enumerate(matches):
            part = (raw_part or "").strip()
            if not part:
                continue
            m_lang = _LEADING_LANG_RE.match(part)
            if m_lang:
                if idx == 0:
                    first_lang = m_lang.group(1).strip()
                body = m_lang.group(2).strip()
                if body:
                    cleaned_parts.append(body)
            else:
                cleaned_parts.append(part)
        return " ".join(cleaned_parts).strip(), first_lang

    flash_dlg = str(shot.get("dialogue_text") or "").strip()
    if flash_dlg:
        m_lang = _LEADING_LANG_RE.match(flash_dlg)
        if m_lang:
            return m_lang.group(2).strip(), m_lang.group(1).strip()
        return flash_dlg, "[English]"
    return "", "[English]"


def write_dialogue_to_prompt(
    prompt: str,
    dialogue_text: str | None,
    lang_tag: str = "[English]",
) -> str:
    """Sync structured dialogue text back into prompt <d>[Lang]...</d> without losing surrounding text."""
    text = (dialogue_text or "").strip()
    src = str(prompt or "")

    if not text:
        updated = _D_TAG_RE.sub("", src)
        updated = re.sub(r"[ \t]{2,}", " ", updated)
        updated = re.sub(r" +\n", "\n", updated)
        return updated.strip()

    if _LEADING_LANG_RE.match(text):
        tag_block = f"<d>{text}</d>"
    else:
        prefix = lang_tag.strip() if lang_tag and lang_tag.strip().startswith("[") else "[English]"
        tag_block = f"<d>{prefix}{text}</d>"

    if _D_TAG_RE.search(src):
        replaced_once = False

        def _repl(_m: re.Match[str]) -> str:
            nonlocal replaced_once
            if not replaced_once:
                replaced_once = True
                return tag_block
            return ""

        updated = _D_TAG_RE.sub(_repl, src)
        updated = re.sub(r"[ \t]{2,}", " ", updated)
        return updated.strip()

    for marker in ("\n\noverall_soundscape:", "\n\nbackground_sound:", "\n\nnon_diegetic_music:"):
        idx = src.find(marker)
        if idx >= 0:
            head = src[:idx].rstrip()
            tail = src[idx:]
            sep = " " if head and not head.endswith(("\n", " ")) else ""
            return f"{head}{sep}{tag_block}{tail}"

    if not src.strip():
        return tag_block
    return f"{src.rstrip()} {tag_block}"


def recommended_frames_for_chars(char_count: int, *, min_frames: int = 22) -> int:
    """Compute minimal valid 17k+5 frames meeting <=3.6 chars/sec and >= min_frames."""
    n = max(0, int(char_count))
    floor_frames = max(5, int(min_frames))
    if n == 0:
        k = max(0, math.ceil((floor_frames - 5) / 17.0))
        return valid_frames(k)

    required_sec = (n / MAX_SPOKEN_CHARS_PER_SEC) + END_SILENCE_MARGIN_SEC - SPEED_EPSILON
    raw_min = math.ceil(required_sec * FPS - 1e-9)
    target = max(floor_frames, raw_min)
    k = max(0, math.ceil((target - 5) / 17.0))
    frames = valid_frames(k)
    while (frames / FPS) < (n / MAX_SPOKEN_CHARS_PER_SEC + END_SILENCE_MARGIN_SEC - SPEED_EPSILON):
        k += 1
        frames = valid_frames(k)
    return frames


def compute_shot_metrics(frames: int, dialogue_text: str) -> dict[str, Any]:
    """24fps 17k+5 & <=3.6 chars/sec storyboard pacing calculator."""
    try:
        f_int = int(frames)
    except (TypeError, ValueError):
        f_int = 0

    n = count_spoken_chars(dialogue_text)
    duration_sec = f_int / FPS if f_int > 0 else 0.0
    effective_speak_sec = max(0.1, duration_sec - END_SILENCE_MARGIN_SEC)
    raw_cps = (n / effective_speak_sec) if n > 0 else 0.0
    over_speed = bool(
        n > 0 and (duration_sec < (n / MAX_SPOKEN_CHARS_PER_SEC + END_SILENCE_MARGIN_SEC - SPEED_EPSILON))
    )
    rec_frames = recommended_frames_for_chars(n, min_frames=22)

    return {
        "frames": f_int,
        "valid_frames": is_valid_frames(f_int),
        "duration_sec": round(duration_sec, 2),
        "char_count": n,
        "spoken_chars": n,
        "effective_speak_sec": round(effective_speak_sec, 2),
        "chars_per_sec": round(raw_cps, 2),
        "over_speed": over_speed,
        "recommended_frames": rec_frames,
    }


def parse_shots_selection(selection: str | None, all_shot_ids: list[str]) -> list[str]:
    """Parse shots selection string like 'ALL', 'all', 'S01,S03', or 'S1-S4'."""
    sel = (selection or "ALL").strip()
    if not sel or sel.upper() == "ALL":
        return list(all_shot_ids)

    id_to_idx = {sid: idx for idx, sid in enumerate(all_shot_ids)}
    id_upper_map = {sid.upper(): sid for sid in all_shot_ids}
    chosen: list[str] = []
    seen: set[str] = set()

    for raw_part in sel.split(","):
        part = raw_part.strip()
        if not part:
            continue
        if "-" in part:
            bounds = [b.strip() for b in part.split("-", 1)]
            if len(bounds) == 2 and bounds[0].upper() in id_upper_map and bounds[1].upper() in id_upper_map:
                s_id = id_upper_map[bounds[0].upper()]
                e_id = id_upper_map[bounds[1].upper()]
                i0, i1 = id_to_idx[s_id], id_to_idx[e_id]
                lo, hi = (i0, i1) if i0 <= i1 else (i1, i0)
                for sid in all_shot_ids[lo : hi + 1]:
                    if sid not in seen:
                        seen.add(sid)
                        chosen.append(sid)
                continue
        if part.upper() in id_upper_map:
            sid = id_upper_map[part.upper()]
            if sid not in seen:
                seen.add(sid)
                chosen.append(sid)
        elif part in id_to_idx and part not in seen:
            seen.add(part)
            chosen.append(part)
        else:
            raise TaskError(
                "invalid_shots_selection",
                f"Invalid shots selection token '{part}'; available shots: {all_shot_ids}",
                status_code=422,
            )

    if not chosen:
        raise TaskError("empty_shots_selection", "Shots selection is empty; at least 1 shot is required", status_code=422)
    return chosen


def estimate_task_resources(
    cfg: dict[str, Any],
    profile: str,
    shots_selection: str = "ALL",
    *,
    rate_per_hour: float = DEFAULT_G4_RATE_PER_HOUR,
    takeover: bool = False,
    shot_ids: list[str] | tuple[str, ...] | set[str] | None = None,
) -> dict[str, Any]:
    """Unified resource estimator calibrated from measured runs (~5.3m setup, ~4.1m per 100 frames at speed profile)."""
    shots = cfg.get("shots") or []
    all_ids = [str(s.get("shot_id") or "") for s in shots if s.get("shot_id")]
    if shot_ids is not None:
        selected_ids = {str(x).strip() for x in shot_ids if str(x).strip()}
    else:
        try:
            selected_ids = set(parse_shots_selection(shots_selection, all_ids)) if all_ids else set()
        except TaskError:
            selected_ids = set(all_ids)

    selected_shots = [s for s in shots if str(s.get("shot_id") or "") in selected_ids]
    total_frames = sum(int(s.get("frames") or 0) for s in selected_shots)
    seed_runs = sum(max(1, len(s.get("seeds") or [1])) for s in selected_shots)
    effective_frames = sum(
        int(s.get("frames") or 0) * max(1, len(s.get("seeds") or [1])) for s in selected_shots
    )
    shot_count = len(selected_shots)
    prof = (profile or "speed").strip().lower()
    prof_mult = {"speed": 1.0, "standard": 1.4, "quality": 2.0}.get(prof, 1.0)
    bootstrap_min = 0.0 if (takeover or shot_count == 0) else 5.3
    gen_min = (effective_frames / 100.0) * 4.1 * prof_mult if shot_count > 0 else 0.0
    if shot_count > 0 and effective_frames > 0:
        gen_min = max(0.1, gen_min)
    gen_min = round(gen_min, 1)
    est_minutes = round(bootstrap_min + gen_min, 1)
    est_ccu = round((est_minutes / 60.0) * rate_per_hour, 2)
    return {
        "shot_count": shot_count,
        "seed_runs": seed_runs,
        "total_frames": total_frames,
        "bootstrap_minutes": round(bootstrap_min, 1),
        "gen_minutes": gen_min,
        "est_minutes": est_minutes,
        "est_ccu": est_ccu,
        "takeover": bool(takeover),
        "is_estimate": True,
        "rate_per_hour": float(rate_per_hour),
        "profile": prof,
    }


def find_local_asset_file(
    assets_dir: Path,
    filename: str,
    *,
    allow_voice_subdir: bool = False,
) -> Path | None:
    if not filename or not assets_dir.is_dir():
        return None
    direct = assets_dir / filename
    if direct.is_file():
        return direct
    if allow_voice_subdir:
        voice_candidate = assets_dir / "voice" / filename
        if voice_candidate.is_file():
            return voice_candidate
    return None


def inspect_config_assets(
    cfg: dict[str, Any],
    assets_dir: Path,
    *,
    selected_shots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Analyze declared images, voice_seeds, and per-shot references against local assets_dir."""
    input_assets = cfg.get("input_assets") or {}
    images_meta = input_assets.get("images") or {}
    voices_meta = input_assets.get("voice_seeds") or {}

    available_images: list[dict[str, Any]] = []
    available_voice_seeds: list[dict[str, Any]] = []

    image_entries: dict[str, dict[str, Any]] = {}
    broken_asset_refs: list[str] = []
    for role, info in images_meta.items():
        if not isinstance(info, dict):
            continue
        raw_fn = info.get("filename")
        fn = str(raw_fn or "").strip()
        if not is_valid_asset_filename(raw_fn):
            broken_asset_refs.append(f"input_assets.images.{role}: invalid filename ({fn or '<empty>'})")
            continue
        local_p = find_local_asset_file(assets_dir, fn, allow_voice_subdir=False)
        exists = local_p is not None
        sha_placeholder = is_placeholder_value(info.get("sha256"))
        drive_placeholder = is_placeholder_value(info.get("drive_file_id"))
        rec = {
            "role": str(role),
            "filename": fn,
            "exists": exists,
            "local_path": str(local_p) if local_p else None,
            "has_placeholder": sha_placeholder or drive_placeholder,
            "has_drive_id": not drive_placeholder,
            "has_sha256": not sha_placeholder,
        }
        available_images.append(rec)
        image_entries[fn] = rec

    voice_entries: dict[str, dict[str, Any]] = {}
    for role, info in voices_meta.items():
        if not isinstance(info, dict):
            continue
        raw_fn = info.get("filename")
        fn = str(raw_fn or "").strip()
        if not is_valid_asset_filename(raw_fn):
            broken_asset_refs.append(f"input_assets.voice_seeds.{role}: invalid filename ({fn or '<empty>'})")
            continue
        local_p = find_local_asset_file(assets_dir, fn, allow_voice_subdir=True)
        exists = local_p is not None
        sha_placeholder = is_placeholder_value(info.get("sha256"))
        drive_placeholder = is_placeholder_value(info.get("drive_file_id"))
        rec = {
            "role": str(role),
            "speaker": str(info.get("speaker") or role),
            "filename": fn,
            "source_shot_id": str(info.get("source_shot_id") or "").strip(),
            "exists": exists,
            "local_path": str(local_p) if local_p else None,
            "has_placeholder": sha_placeholder or drive_placeholder,
            "has_drive_id": not drive_placeholder,
            "has_sha256": not sha_placeholder,
        }
        available_voice_seeds.append(rec)
        voice_entries[fn] = rec

    shots_to_check = selected_shots if selected_shots is not None else (cfg.get("shots") or [])
    selected_shot_id_set = {str(s.get("shot_id") or "").strip() for s in shots_to_check}
    missing_local_files: list[str] = []
    missing_placeholder_files: list[str] = []
    missing_remote_backed_files: list[str] = []
    missing_for_real_run: list[str] = []

    checked_img: set[str] = set()
    checked_aud: set[str] = set()

    for shot in shots_to_check:
        sid = str(shot.get("shot_id") or "")
        is_key_shot = bool(shot.get("is_key_shot"))
        for img_fn in shot.get("ref_images") or []:
            fn = str(img_fn or "").strip() if isinstance(img_fn, str) else str(img_fn)
            if not is_valid_asset_filename(img_fn):
                broken_asset_refs.append(f"{fn or '<empty>'} (shot {sid} invalid image ref filename)")
                missing_for_real_run.append(f"{sid}:image:{fn or '<empty>'}")
                continue
            if fn in checked_img:
                continue
            checked_img.add(fn)
            rec = image_entries.get(fn)
            if rec is None:
                broken_asset_refs.append(f"{fn} (not declared in input_assets.images, shot {sid})")
                missing_for_real_run.append(f"{sid}:image:{fn}")
                continue
            exists = bool(rec["exists"])
            if not exists:
                missing_for_real_run.append(f"{sid}:image:{fn}")
                missing_local_files.append(f"{fn} (shot {sid})")
                if rec["has_placeholder"]:
                    missing_placeholder_files.append(f"{fn} (shot {sid})")
                else:
                    missing_remote_backed_files.append(f"{fn} (shot {sid})")

        for aud_fn in shot.get("ref_audios") or []:
            fn = str(aud_fn or "").strip() if isinstance(aud_fn, str) else str(aud_fn)
            if not is_valid_asset_filename(aud_fn):
                broken_asset_refs.append(f"{fn or '<empty>'} (shot {sid} invalid audio ref filename)")
                missing_for_real_run.append(f"{sid}:audio:{fn or '<empty>'}")
                continue
            if fn in checked_aud:
                continue
            checked_aud.add(fn)
            if is_self_anchored_audio(fn):
                continue
            rec = voice_entries.get(fn)
            if rec is None:
                broken_asset_refs.append(f"{fn} (not declared in input_assets.voice_seeds, shot {sid})")
                missing_for_real_run.append(f"{sid}:audio:{fn}")
                continue
            src_shot_id = str(rec.get("source_shot_id") or "").strip()
            if is_key_shot or (src_shot_id and src_shot_id in selected_shot_id_set):
                continue
            exists = bool(rec["exists"])
            if not exists:
                missing_for_real_run.append(f"{sid}:audio:{fn}")
                missing_local_files.append(f"{fn} (shot {sid})")
                if rec["has_placeholder"]:
                    missing_placeholder_files.append(f"{fn} (shot {sid})")
                else:
                    missing_remote_backed_files.append(f"{fn} (shot {sid})")

    return {
        "available_images": available_images,
        "available_voice_seeds": available_voice_seeds,
        "broken_asset_refs": broken_asset_refs,
        "missing_local_files": missing_local_files,
        "missing_placeholder_files": missing_placeholder_files,
        "missing_remote_backed_files": missing_remote_backed_files,
        "missing_for_real_run": missing_for_real_run,
    }


def parse_orchestrator_log_line(line: str, state: dict[str, Any]) -> dict[str, Any]:
    """Parse one stdout/stderr line from orchestrate_g4.py and update run tracking state."""
    clean = line.strip()
    updates: dict[str, Any] = {}
    if not clean:
        return updates

    m_takeover = _TAKEOVER_USAGE_RE.match(clean)
    if m_takeover:
        try:
            tu_data = json.loads(m_takeover.group(1))
            if isinstance(tu_data, dict):
                state["takeover_usage"] = tu_data
                updates["takeover_usage"] = tu_data
        except Exception:
            pass
        return updates

    m_sess = _SESSION_NEW_RE.search(clean)
    if m_sess:
        state["session_name"] = m_sess.group(1)
        updates["session_name"] = state["session_name"]

    if _BOOTSTRAP_READY_RE.search(clean):
        state["phase"] = "bootstrap_ready"
        updates["phase"] = "bootstrap_ready"
    elif "--- Voice Step" in clean or "extract-voice" in clean:
        state["phase"] = "voice_step"
        updates["phase"] = "voice_step"
    elif "--- Running shots" in clean or "Starting shot" in clean:
        state["phase"] = "running_shots"
        updates["phase"] = "running_shots"
    elif "Creating G4 Colab session" in clean or "new -s " in clean:
        state["phase"] = "starting_session"
        updates["phase"] = "starting_session"
    elif "Stopping session" in clean:
        state["phase"] = "stopping"
        updates["phase"] = "stopping"

    m_qc = _QC_LOG_RE.search(clean)
    if m_qc:
        shot_run_id = m_qc.group(1)
        passed = m_qc.group(2).lower() == "true"
        actual_f = int(m_qc.group(3))
        expected_f = int(m_qc.group(4))
        res_str = m_qc.group(5)
        shot_id = shot_run_id.split("_", 1)[0] if "_" in shot_run_id else shot_run_id

        completed_shots: list[str] = state.setdefault("completed_shots", [])
        if shot_id not in completed_shots:
            completed_shots.append(shot_id)

        qc_map: dict[str, Any] = state.setdefault("qc_reports", {})
        qc_entry = {
            "shot_run_id": shot_run_id,
            "shot_id": shot_id,
            "passed": passed,
            "actual_frames": actual_f,
            "expected_frames": expected_f,
            "resolution": res_str,
        }
        qc_map[shot_id] = qc_entry
        state["current_shot"] = shot_id
        state["last_qc_shot"] = shot_id
        updates["qc_completed"] = qc_entry
        updates["current_shot"] = shot_id
    else:
        if ("Running shot" in clean or "Starting shot" in clean) and not state.get("last_qc_shot") == clean:
            m_shot = _SHOT_LOG_RE.search(clean)
            if m_shot:
                state["current_shot"] = m_shot.group(1)
                updates["current_shot"] = state["current_shot"]

    return updates


class TaskManager:
    """Thread-safe lifecycle manager for video tasks: CRUD, storyboard edits, 0-CCU self-check, single-task approval & runs."""

    def __init__(
        self,
        db: Any,
        power: Any = None,
        *,
        panel_config: dict[str, Any] | None = None,
        data_dir: str | Path | None = None,
        repo_root: str | Path | None = None,
        h3_dir: str | Path | None = None,
        colab_adapter: Any = None,
        runner_mode: str = "real",
        mock_shot_delay_sec: float = 0.08,
        post_stop_wait_sec: float | None = None,
        verify_interval_sec: float | None = None,
        subprocess_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        popen_factory: Callable[..., Any] | None = None,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self.db = db
        self.power = power
        self.panel_config = dict(panel_config or {})
        self.colab_adapter = colab_adapter
        self.runner_mode = (runner_mode or "real").strip().lower()
        self.mock_shot_delay_sec = float(mock_shot_delay_sec)
        self._post_stop_wait_sec = post_stop_wait_sec
        self._verify_interval_sec = verify_interval_sec
        self._subprocess_runner = subprocess_runner or subprocess.run
        self._popen_factory = popen_factory or subprocess.Popen
        self._on_change = on_change
        self._notify_lock = threading.Lock()
        self._last_notify_ts = 0.0

        if repo_root is not None:
            self.repo_root = Path(repo_root).resolve()
        else:
            self.repo_root = Path(__file__).resolve().parent.parent.parent

        if h3_dir is not None:
            self.h3_dir = Path(h3_dir).resolve()
        else:
            resolved_h3 = panel_config_mod.resolve_h3_dir(self.panel_config, project_dir=str(self.repo_root))
            self.h3_dir = Path(resolved_h3).resolve() if resolved_h3 else (self.repo_root / "h3").resolve()

        if data_dir is not None:
            self.data_dir = Path(data_dir).resolve()
        else:
            self.data_dir = (self.repo_root / "data").resolve()
        self.tasks_root = (self.data_dir / "tasks").resolve()
        self.tasks_root.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._active_run_lock = threading.Lock()
        self._active_controls: dict[str, dict[str, Any]] = {}
        self._run_threads: dict[str, threading.Thread] = {}
        self._auto_queue_session: str | None = None
        self._external_gpu_busy_checker: Callable[[], dict[str, Any] | None] | None = None
        self._studio_provider: Any = None

        self.ensure_studio_workspace()
        self._register_power_callbacks()

    def set_external_gpu_busy_checker(self, fn: Callable[[], dict[str, Any] | None] | None) -> None:
        """Register mutex checker hook for external GPU workloads (e.g. image generation batches)."""
        self._external_gpu_busy_checker = fn

    def set_studio_provider(self, studio: Any) -> None:
        """Attach StudioManager to provide merged candidate pools and reference-version update hints for task details."""
        self._studio_provider = studio

    def ensure_studio_workspace(self) -> dict[str, Any]:
        """Idempotently initialize built-in studio_workspace container reusing Drive write sandbox without cluttering normal task queues."""
        ws_id = STUDIO_WORKSPACE_TASK_ID
        ws_dir = self._task_dir(ws_id)
        assets_dir = ws_dir / "assets"
        (assets_dir / "voice").mkdir(parents=True, exist_ok=True)
        (assets_dir / "raw_original").mkdir(parents=True, exist_ok=True)
        cfg_path = ws_dir / "project_config.json"
        if not cfg_path.is_file():
            ws_cfg = {
                "project_id": "studio-workspace",
                "title": "Studio Standalone Image & Canvas Workspace",
                "pipeline_mode": "h3_image_workspace",
                "input_assets": {"images": {}, "voice_seeds": {}},
                "shots": [],
            }
            _, cfg_sha = save_json_utf8_no_bom(cfg_path, ws_cfg)
        else:
            cfg_sha = compute_sha256_bytes(cfg_path.read_bytes())

        get_fn = getattr(self.db, "get_task", None)
        existing = get_fn(ws_id) if callable(get_fn) else None
        if existing:
            return dict(existing)
        create_fn = getattr(self.db, "create_task", None)
        if callable(create_fn):
            now = self._now_iso()
            return dict(
                create_fn(
                    {
                        "id": ws_id,
                        "title": "Studio Standalone Image & Canvas Workspace",
                        "project_id": "studio-workspace",
                        "source_type": SYSTEM_WORKSPACE_SOURCE_TYPE,
                        "source_path": "",
                        "config_path": str(cfg_path),
                        "assets_dir": str(assets_dir),
                        "status": "system",
                        "queue_order": 0,
                        "profile": "speed",
                        "shots_selection": "ALL",
                        "max_minutes": 60,
                        "config_sha256": cfg_sha,
                        "self_check_passed": 0,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
            )
        return {"id": ws_id, "assets_dir": str(assets_dir), "config_path": str(cfg_path)}

    def set_on_change(self, cb: Callable[[], None] | None) -> None:
        """Register or replace callback invoked when task/run state changes."""
        self._on_change = cb

    def _notify_change(self, *, force: bool = False) -> None:
        cb = self._on_change
        if not callable(cb):
            return
        now_m = time.monotonic()
        with self._notify_lock:
            if not force and (now_m - self._last_notify_ts) < 0.25:
                return
            self._last_notify_ts = now_m
        try:
            cb()
        except Exception:
            pass

    def shutdown(self, timeout: float = 2.0) -> None:
        """Stop active mock/real worker handles cleanly during app shutdown."""
        with self._lock:
            ctrls = list(self._active_controls.values())
            threads = list(self._run_threads.values())
        for ctrl in ctrls:
            ctrl["abort_requested"] = True
            ctrl["abort_event"].set()
            proc = ctrl.get("proc")
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        deadline = time.monotonic() + max(0.1, float(timeout))
        for th in threads:
            rem = max(0.05, deadline - time.monotonic())
            th.join(timeout=rem)

    def tasks_summary_payload(self) -> dict[str, Any]:
        """Lightweight task queue & active run summary for /api/stream SSE payload."""
        all_rows = self._db_list_tasks_raw()
        all_rows.sort(key=lambda r: (int(r.get("queue_order") or 0), str(r.get("created_at") or "")))
        counts: dict[str, int] = {"total": len(all_rows)}
        for st in TASK_STATUSES:
            counts[st] = 0
        active_task_row: dict[str, Any] | None = None
        approved_queue: list[dict[str, Any]] = []
        for row in all_rows:
            st = str(row.get("status") or "draft")
            counts[st] = counts.get(st, 0) + 1
            if st == "running" and active_task_row is None:
                active_task_row = row
            elif st == "approved":
                app_obj = self._ensure_json(row.get("approval_json"), {}) or {}
                approved_queue.append(
                    {
                        "id": str(row.get("id")),
                        "title": str(row.get("title") or row.get("id")),
                        "ccu_cap": app_obj.get("ccu_cap"),
                        "profile": str(row.get("profile") or "speed"),
                        "shots_selection": str(row.get("shots_selection") or "ALL"),
                        "max_minutes": float(row.get("max_minutes") or 120),
                    }
                )
        active_run_payload: dict[str, Any] | None = None
        if active_task_row is not None:
            raw_run = self._get_latest_run_for_task(str(active_task_row["id"]))
            if raw_run is not None:
                active_run_payload = self._serialize_run_row(raw_run, task_row=active_task_row)
        return {
            "counts": counts,
            "active_task_id": str(active_task_row["id"]) if active_task_row else None,
            "active_run": active_run_payload,
            "approved_queue": approved_queue,
            "machine_keepalive": self._get_machine_keepalive_info(),
            "updated_at": self._now_iso(),
        }

    # ------------------------------------------------------------------
    # PowerManager / config integration adapters (synced with Phase 1A)
    # ------------------------------------------------------------------
    def _register_power_callbacks(self) -> None:
        if self.power is None:
            return
        setter_provider = getattr(self.power, "set_approved_tasks_provider", None)
        if callable(setter_provider):
            setter_provider(self._get_approved_tasks_summary)
        setter_cb = getattr(self.power, "set_run_approved_tasks_callback", None)
        if callable(setter_cb):
            setter_cb(self.run_next_approved_tasks)

    def _get_approved_tasks_summary(self) -> list[dict[str, Any]]:
        tasks = self.list_tasks(status_filter="approved").get("tasks", [])
        return [
            {
                "id": t["id"],
                "title": t["title"],
                "ccu_cap": (t.get("approval") or {}).get("ccu_cap"),
                "profile": t.get("profile"),
                "shots_selection": t.get("shots_selection"),
                "max_minutes": t.get("max_minutes"),
            }
            for t in tasks
        ]

    def _get_active_takeover_info(self) -> dict[str, Any] | None:
        """Return active managed G4 session info available for takeover, or None."""
        if self.power is None:
            return None
        fn = getattr(self.power, "get_active_takeover_session", None)
        if callable(fn):
            try:
                res = fn()
                if isinstance(res, dict) and res.get("takeover_active"):
                    return res
            except Exception:
                return None
        return None

    def _get_machine_keepalive_info(self, session_name: str | None = None) -> dict[str, Any] | None:
        info = self._get_active_takeover_info()
        if not info:
            return None
        if session_name and info.get("session_name") != session_name:
            return None
        return {
            "active": True,
            "takeover_active": True,
            "session_name": info.get("session_name"),
            "keep_alive_until": info.get("keep_alive_until"),
            "auto_stop_at": info.get("auto_stop_at"),
            "keep_alive_hhmm": info.get("keep_alive_hhmm"),
            "remaining_minutes": info.get("remaining_minutes"),
            "notice": info.get("notice") or "Machine is still running",
            "auto_trigger_skipped": bool(info.get("auto_trigger_skipped")),
            "idle_notice": str(info.get("idle_notice") or ""),
        }

    @staticmethod
    def _remaining_minutes_until(deadline_iso: str | None) -> float | None:
        if not deadline_iso or not callable(getattr(db_mod, "parse_iso", None)):
            return None
        dt = db_mod.parse_iso(deadline_iso)
        if dt is None:
            return None
        now_dt = db_mod.datetime.now(db_mod.TZ)
        return max(0.0, (dt - now_dt).total_seconds() / 60.0)

    def _run_power_coro_sync(self, coro_factory: Callable[[], Any], *, timeout: float = 180.0) -> Any:
        """Safely submit an async coroutine to PowerManager's main event loop from a background or sync context."""
        loop = getattr(self.power, "_loop", None)
        if loop is not None and not loop.is_closed() and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(coro_factory(), loop)
            return fut.result(timeout=timeout)
        return None

    def run_next_approved_tasks(
        self,
        session_name: str | None = None,
        *,
        sessions_config_path: str | None = None,
        deadline_at: str | None = None,
    ) -> list[str]:
        """Sequentially trigger approved tasks in takeover mode on the already-booted managed G4 session (never opens a second machine)."""
        approved = self.list_tasks(status_filter="approved").get("tasks", [])
        started: list[str] = []
        if not approved:
            return started

        if session_name:
            self._auto_queue_session = session_name

        for item in approved:
            tid = item["id"]
            try:
                self.start_run(
                    tid,
                    wait=False,
                    takeover_session=(
                        {
                            "session_name": session_name,
                            "sessions_config_path": sessions_config_path,
                            "keep_alive_until": deadline_at,
                            "auto_stop_at": deadline_at,
                        }
                        if session_name
                        else None
                    ),
                )
                started.append(tid)
                break
            except TaskError as exc:
                self._db_log_event(
                    "task_auto_trigger_skipped",
                    f"Post-boot auto-trigger skipped for task {tid} ({exc.code}): {exc.message}",
                    {
                        "task_id": tid,
                        "session_name": session_name,
                        "sessions_config_path": sessions_config_path,
                        "deadline_at": deadline_at,
                        "code": exc.code,
                    },
                )
        if not started and session_name and self._auto_queue_session == session_name:
            self._auto_queue_session = None
        return started

    @staticmethod
    def _inspect_pid_identity(
        pid: int,
        expected_started_epoch: float | None = None,
    ) -> tuple[bool, str]:
        """Verify PID is alive, belongs to orchestrate_g4.py, is not a zombie, and has not been recycled."""
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False, "invalid_pid"
        if pid == os.getpid():
            return False, "self_pid"

        exp_epoch: float | None = None
        if expected_started_epoch is not None:
            try:
                exp_epoch = float(expected_started_epoch)
            except (TypeError, ValueError):
                exp_epoch = None

        if not _is_posix():
            ps_script = (
                f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}' -ErrorAction SilentlyContinue; "
                "if ($null -eq $p) { '' } else { "
                "$ep = if ($p.CreationDate) { [DateTimeOffset]::new($p.CreationDate).ToUnixTimeMilliseconds() / 1000.0 } else { $null }; "
                "@{ CommandLine = $p.CommandLine; StartedEpoch = $ep } | ConvertTo-Json -Compress }"
            )
            try:
                res = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=8,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    check=False,
                )
            except Exception as exc:
                return False, f"win_inspect_error:{exc}"

            if res.returncode != 0:
                return False, f"win_inspect_rc:{res.returncode}"
            out = (res.stdout or "").strip()
            if not out:
                return False, "pid_not_found"
            try:
                info = json.loads(out)
            except Exception as exc:
                return False, f"win_inspect_json_error:{exc}"
            if isinstance(info, list):
                info = info[0] if info else {}
            if not isinstance(info, dict):
                return False, "pid_not_found"

            cmdline = str(info.get("CommandLine") or "").strip()
            if "orchestrate_g4.py" not in cmdline:
                return False, f"cmdline_mismatch:{cmdline[:120]}"

            started_val = info.get("StartedEpoch")
            if exp_epoch is not None and started_val is not None:
                try:
                    actual_epoch = float(started_val)
                    if actual_epoch < exp_epoch - 5.0:
                        return False, f"pid_reused_older_start:{actual_epoch:.1f}<{exp_epoch:.1f}"
                except (TypeError, ValueError):
                    pass
            return True, f"matched:{cmdline[:160]}"

        # POSIX branch: prefer reading /proc, falling back to ps
        proc_root = _PROC_ROOT
        if proc_root.is_dir():
            proc_dir = proc_root / str(pid)
            if not proc_dir.is_dir():
                return False, "pid_not_found"

            stat_rest: list[str] = []
            cmdline = ""
            # During the fork -> setsid -> execve microsecond window, /proc/<pid>/cmdline may briefly be empty; retry if not zombie
            for attempt in range(3):
                stat_rest = []
                try:
                    stat_txt = (proc_dir / "stat").read_text(encoding="utf-8", errors="replace")
                    rparen = stat_txt.rfind(")")
                    if rparen != -1:
                        stat_rest = stat_txt[rparen + 2 :].split()
                except OSError:
                    return False, "pid_not_found"

                if stat_rest and stat_rest[0] == "Z":
                    return False, "zombie_process"

                try:
                    cmd_bytes = (proc_dir / "cmdline").read_bytes()
                except OSError:
                    return False, "pid_not_found"
                cmdline = cmd_bytes.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
                if cmdline or attempt >= 2:
                    break
                time.sleep(0.03)

            if "orchestrate_g4.py" not in cmdline:
                return False, f"cmdline_mismatch:{cmdline[:120]}"

            if exp_epoch is not None and len(stat_rest) > 19:
                try:
                    starttime_ticks = int(stat_rest[19])
                    btime: int | None = None
                    for line in (proc_root / "stat").read_text(encoding="utf-8", errors="replace").splitlines():
                        if line.startswith("btime "):
                            btime = int(line.split()[1])
                            break
                    if btime is not None:
                        clk_tck = os.sysconf("SC_CLK_TCK")
                        actual_epoch = float(btime) + (float(starttime_ticks) / float(clk_tck))
                        if actual_epoch < exp_epoch - 5.0:
                            return False, f"pid_reused_older_start:{actual_epoch:.1f}<{exp_epoch:.1f}"
                except Exception:
                    pass
            return True, f"matched:{cmdline[:160]}"

        try:
            ps_res = subprocess.run(
                ["ps", "-p", str(pid), "-o", "state=,args="],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
        except Exception as exc:
            return False, f"ps_inspect_error:{exc}"
        line = (ps_res.stdout or "").strip()
        if ps_res.returncode != 0 or not line:
            return False, "pid_not_found"
        parts = line.split(None, 1)
        pstate = parts[0] if parts else ""
        cmdline = parts[1] if len(parts) > 1 else ""
        if pstate.startswith("Z"):
            return False, "zombie_process"
        if "orchestrate_g4.py" not in cmdline:
            return False, f"cmdline_mismatch:{cmdline[:120]}"
        return True, f"matched:{cmdline[:160]}"

    @staticmethod
    def _kill_pid_tree(
        pid: int,
        expected_started_epoch: float | None = None,
        *,
        _verified: bool = False,
    ) -> bool:
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False
        if not _verified:
            matched, _reason = TaskManager._inspect_pid_identity(
                pid,
                expected_started_epoch=expected_started_epoch,
            )
            if not matched:
                return False
        if not _is_posix():
            try:
                res = subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
                return res.returncode == 0
            except Exception:
                return False
        sigkill = getattr(signal, "SIGKILL", 9)
        try:
            pgid = os.getpgid(pid)
        except Exception:
            pgid = -1
        try:
            self_pgrp = os.getpgrp()
        except Exception:
            self_pgrp = -2
        if pgid > 0 and pgid == pid and pgid != self_pgrp:
            try:
                os.killpg(pgid, sigkill)
                return True
            except Exception:
                pass
        try:
            os.kill(pid, sigkill)
            return True
        except Exception:
            return False

    def _is_session_live_remote(self, session_name: str, task_sessions_cfg: str | None = None) -> bool:
        if not session_name:
            return False
        adapters = []
        if self.colab_adapter is not None:
            adapters.append(self.colab_adapter)
            if (
                isinstance(self.colab_adapter, RealColab)
                and task_sessions_cfg
                and os.path.isfile(task_sessions_cfg)
                and os.path.abspath(task_sessions_cfg) != os.path.abspath(self.colab_adapter.config_path)
            ):
                adapters.append(
                    RealColab(
                        exe=self.colab_adapter.exe,
                        config_path=task_sessions_cfg,
                        timeout_sec=self.colab_adapter.timeout_sec,
                        runner=self.colab_adapter._runner,
                        cfg=self.panel_config,
                    )
                )
        for ad in adapters:
            try:
                infos = ad.sessions()
            except Exception:
                continue
            for s in infos:
                if getattr(s, "name", None) == session_name:
                    return True
        return False

    def recover_on_startup(self) -> dict[str, Any]:
        """On startup, clean up and recover tasks/runs interrupted in running/starting state to unblock deletion and restarts."""
        now = self._now_iso()
        recovered_tasks: list[str] = []
        recovered_runs: list[str] = []
        stopped_sessions: list[str] = []

        active_runs_fn = getattr(self.db, "active_task_runs", None)
        stale_runs: list[dict[str, Any]] = [dict(r) for r in active_runs_fn()] if callable(active_runs_fn) else []
        stale_runs_by_task: dict[str, list[dict[str, Any]]] = {}
        for r in stale_runs:
            stale_runs_by_task.setdefault(str(r.get("task_id") or ""), []).append(r)

        running_tasks = [
            r for r in self._db_list_tasks_raw() if str(r.get("status") or "") == "running"
        ]
        target_task_ids = list(
            dict.fromkeys([str(r["id"]) for r in running_tasks] + [tid for tid in stale_runs_by_task if tid])
        )

        for tid in target_task_ids:
            with self._lock:
                try:
                    trow = self._db_get_task_raw(tid)
                except TaskError:
                    trow = None
                ctrl = self._active_controls.pop(tid, None)
                if ctrl:
                    ctrl["abort_requested"] = True
                    ctrl["abort_event"].set()
                    proc = ctrl.get("proc")
                    if proc is not None:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                self._run_threads.pop(tid, None)

                task_runs = list(stale_runs_by_task.get(tid) or [])
                if not task_runs and trow is not None:
                    latest = self._get_latest_run_for_task(tid)
                    if latest and str(latest.get("status") or "") in (
                        "queued",
                        "starting",
                        "preparing",
                        "running",
                        "pausing",
                        "stopping",
                    ):
                        task_runs.append(latest)

            for r in task_runs:
                rid = str(r.get("id") or "")
                data_obj = self._ensure_json(r.get("data_json"), {}) or {}
                pid = data_obj.get("pid")
                started_epoch = data_obj.get("proc_started_epoch")
                if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                    matched, reason = self._inspect_pid_identity(pid, expected_started_epoch=started_epoch)
                    if matched:
                        self._kill_pid_tree(pid, expected_started_epoch=started_epoch, _verified=True)
                    else:
                        self._db_log_event(
                            "startup_recovery_pid_skipped",
                            f"Startup recovery skipped killing PID={pid} ({reason})",
                            {"task_id": tid, "run_id": rid, "pid": pid, "reason": reason},
                        )

                is_takeover = bool(r.get("is_takeover"))
                sess_name = str(r.get("session_name") or "").strip()
                task_cfg_path = r.get("sessions_config_path")
                if not is_takeover and sess_name and str(r.get("mode") or "real") == "real" and self.power is not None:
                    still_live = self._is_session_live_remote(sess_name, task_cfg_path)
                    if still_live:
                        stop_fn = getattr(self.power, "stop_session", None)
                        if callable(stop_fn):
                            try:
                                if isinstance(self.colab_adapter, RealColab) and task_cfg_path and os.path.isfile(task_cfg_path):
                                    try:
                                        RealColab(
                                            exe=self.colab_adapter.exe,
                                            config_path=task_cfg_path,
                                            timeout_sec=self.colab_adapter.timeout_sec,
                                            runner=self.colab_adapter._runner,
                                            cfg=self.panel_config,
                                        ).stop_session(sess_name, timeout_sec=60)
                                    except Exception:
                                        pass
                                self._run_power_coro_sync(
                                    lambda: stop_fn(
                                        sess_name,
                                        trigger="startup_recovery",
                                        wait=False,
                                        usage_wait_sec=self._post_stop_wait_sec,
                                        verify_interval_sec=self._verify_interval_sec,
                                        project_title=(trow or {}).get("title") or tid,
                                    ),
                                    timeout=60,
                                )
                                stopped_sessions.append(sess_name)
                            except Exception:
                                pass
                    else:
                        has_chk = callable(getattr(self.power.db, "has_post_stop_check_for_session", None)) and self.power.db.has_post_stop_check_for_session(sess_name)
                        has_led = callable(getattr(self.power.db, "has_ledger_for_session", None)) and self.power.db.has_ledger_for_session(sess_name)
                        sched_fn = getattr(self.power, "schedule_task_post_stop_ledger", None)
                        if not has_chk and not has_led and callable(sched_fn):
                            try:
                                sched_fn(
                                    session_name=sess_name,
                                    pre_balance_ccu=r.get("pre_balance_ccu"),
                                    project_title=(trow or {}).get("title") or tid,
                                    accelerator="G4",
                                    reason="startup_recovery",
                                    started_at=r.get("started_at"),
                                    wait_sec=self._post_stop_wait_sec,
                                )
                            except Exception:
                                pass

                if rid:
                    self._db_update_run(
                        rid,
                        {
                            "status": "interrupted",
                            "phase": "interrupted",
                            "error": "Run interrupted by server restart; local artifacts for completed shots were preserved",
                            "finished_at": now,
                            "updated_at": now,
                        },
                    )
                    recovered_runs.append(rid)

                reroll_id = r.get("shot_reroll_id")
                upd_rr = getattr(self.db, "update_shot_reroll", None)
                if reroll_id and callable(upd_rr):
                    try:
                        upd_rr(str(reroll_id), status="interrupted")
                    except Exception:
                        pass

            if trow is not None and str(trow.get("status") or "") == "running":
                self._db_update_task(
                    tid,
                    {
                        "status": "interrupted",
                        "updated_at": now,
                    },
                )
                recovered_tasks.append(tid)

        backfilled_runs = 0
        reconcile_fn = getattr(self.db, "reconcile_completed_post_stop_backfills", None)
        if callable(reconcile_fn):
            try:
                backfilled_runs = int(reconcile_fn() or 0)
            except Exception:
                backfilled_runs = 0

        if recovered_tasks or recovered_runs or backfilled_runs:
            self._db_log_event(
                "tasks_recovered_on_startup",
                f"Startup recovery marked {len(recovered_tasks)} interrupted task(s) and backfilled {backfilled_runs} historical ledger run(s)",
                {
                    "recovered_tasks": recovered_tasks,
                    "recovered_runs": recovered_runs,
                    "stopped_sessions": stopped_sessions,
                    "backfilled_runs": backfilled_runs,
                },
            )
            self._notify_change(force=True)
        return {
            "recovered_tasks": recovered_tasks,
            "recovered_runs": recovered_runs,
            "stopped_sessions": stopped_sessions,
            "backfilled_runs": backfilled_runs,
        }

    def estimate_preview(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Unified backend resource estimation endpoint supporting task_id or custom profile / shots_selection / shots / takeover."""
        if not isinstance(payload, dict):
            raise TaskError("invalid_payload", "Request payload must be a JSON object", status_code=422)

        cfg: dict[str, Any] | None = None
        default_profile = "speed"
        default_sel = "ALL"
        task_id = str(payload.get("task_id") or "").strip()
        if task_id:
            row = self._db_get_task_raw(task_id)
            cfg = load_json_utf8(self._task_config_path(row))
            default_profile = str(row.get("profile") or "speed")
            default_sel = str(row.get("shots_selection") or "ALL")
        elif payload.get("config_path"):
            p = Path(str(payload["config_path"]))
            if not p.is_absolute():
                p = (self.repo_root / p).resolve()
            if not p.is_file():
                raise TaskError("config_missing", f"Config file not found: {p}", status_code=404)
            cfg = load_json_utf8(p)

        if cfg is None:
            cfg = {"shots": []}

        if isinstance(payload.get("shots"), list):
            cfg = {**cfg, "shots": payload["shots"]}

        profile = str(payload.get("profile") or default_profile).strip().lower()
        shots_selection = str(payload.get("shots_selection") or default_sel).strip() or "ALL"
        shot_ids = payload.get("shot_ids")
        if isinstance(shot_ids, str):
            shot_ids = [x.strip() for x in shot_ids.split(",") if x.strip()]

        takeover_arg = payload.get("takeover")
        takeover_info = self._get_active_takeover_info()
        eff_takeover = bool(takeover_info) if takeover_arg is None else bool(takeover_arg)

        est = estimate_task_resources(
            cfg,
            profile,
            shots_selection,
            takeover=eff_takeover,
            shot_ids=shot_ids if isinstance(shot_ids, (list, tuple, set)) else None,
        )
        return {"estimate": est, "takeover_session": takeover_info}

    def estimate_single_shot(
        self,
        task_id: str,
        shot_id: str,
        *,
        takeover: bool | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Single-shot rerun cost and duration estimator for qc.py and the rerun modal."""
        row = self._db_get_task_raw(task_id)
        cfg = load_json_utf8(self._task_config_path(row))
        target_shot = None
        for s in cfg.get("shots") or []:
            if isinstance(s, dict) and str(s.get("shot_id") or "") == str(shot_id):
                target_shot = s
                break
        if target_shot is None:
            raise TaskError("shot_not_found", f"Shot {shot_id} not found in task {task_id}", status_code=404)

        takeover_info = self._get_active_takeover_info()
        eff_takeover = bool(takeover_info) if takeover is None else bool(takeover)
        eff_profile = str(profile or row.get("profile") or "speed").strip().lower()
        est = estimate_task_resources(
            cfg,
            eff_profile,
            str(shot_id),
            takeover=eff_takeover,
            shot_ids=[str(shot_id)],
        )
        return {
            **est,
            "shot_id": str(shot_id),
            "frames": int(target_shot.get("frames") or 0),
        }

    def _resolve_sample_configs(self) -> list[Path]:
        fn = getattr(panel_config_mod, "resolve_sample_configs", None)
        if callable(fn):
            try:
                res = fn(self.panel_config, project_dir=str(self.repo_root))
            except TypeError:
                res = fn(self.panel_config)
            paths: list[Path] = []
            if isinstance(res, dict):
                for val in res.values():
                    if isinstance(val, (str, Path)):
                        paths.append(Path(val))
                    elif isinstance(val, dict) and val.get("path"):
                        paths.append(Path(val["path"]))
            elif isinstance(res, (list, tuple)):
                for item in res:
                    if isinstance(item, (str, Path)):
                        paths.append(Path(item))
                    elif isinstance(item, dict) and item.get("path"):
                        paths.append(Path(item["path"]))
            if paths:
                return [p.resolve() for p in paths if p.is_file()]

        candidates: list[Path] = []
        for search_dir in (self.h3_dir, self.repo_root / "h3"):
            if search_dir.is_dir():
                for p in sorted(search_dir.glob("*_config.json")):
                    rp = p.resolve()
                    if rp not in candidates:
                        candidates.append(rp)
        return candidates

    def _resolve_colab_exe(self) -> str | None:
        return panel_config_mod.resolve_colab_exe(cfg=self.panel_config, project_dir=str(self.repo_root))

    def _resolve_python_exe(self) -> str:
        colab_exe = self._resolve_colab_exe() or ""
        py = panel_config_mod.resolve_python_for_colab(colab_exe)
        if py:
            return str(py)
        import sys

        return sys.executable

    def _resolve_media_env(self) -> dict[str, str]:
        env = dict(os.environ)
        fn = getattr(panel_config_mod, "resolve_media_bin", None)
        if callable(fn):
            for tool in ("ffmpeg", "ffprobe"):
                try:
                    exe_path = fn(tool, cfg=self.panel_config)
                except TypeError:
                    exe_path = fn(tool)
                if isinstance(exe_path, str) and exe_path.strip():
                    env[f"{tool.upper()}_EXE"] = exe_path.strip()
        return env

    # ------------------------------------------------------------------
    # DB helper wrappers (overridden cleanly once Phase 1A db.py lands)
    # ------------------------------------------------------------------
    def _ensure_json(self, val: Any, default: Any = None) -> Any:
        if val is None:
            return copy.deepcopy(default)
        if isinstance(val, str):
            s = val.strip()
            if not s:
                return copy.deepcopy(default)
            return json.loads(s)
        return val

    def _now_iso(self) -> str:
        return db_mod.now_iso()

    def _task_dir(self, task_id: str) -> Path:
        return self.tasks_root / task_id

    def _task_config_path(self, task: dict[str, Any]) -> Path:
        raw = task.get("config_path")
        if raw:
            return Path(str(raw))
        return self._task_dir(task["id"]) / "project_config.json"

    def _task_assets_dir(self, task: dict[str, Any]) -> Path:
        raw = task.get("assets_dir")
        if raw:
            return Path(str(raw))
        return self._task_dir(task["id"]) / "assets"

    def _serialize_task_row(self, row: dict[str, Any], cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        task_id = str(row["id"])
        cfg_path = Path(str(row.get("config_path") or (self._task_dir(task_id) / "project_config.json")))
        if cfg is None and cfg_path.is_file():
            try:
                cfg = load_json_utf8(cfg_path)
            except Exception:
                cfg = None

        profile = str(row.get("profile") or "speed")
        shots_selection = str(row.get("shots_selection") or "ALL")
        empty_est = {
            "shot_count": 0,
            "seed_runs": 0,
            "total_frames": 0,
            "bootstrap_minutes": 0.0,
            "gen_minutes": 0.0,
            "est_minutes": 0.0,
            "est_ccu": 0.0,
            "takeover": False,
            "is_estimate": True,
            "rate_per_hour": DEFAULT_G4_RATE_PER_HOUR,
            "profile": profile,
        }
        est_boot = estimate_task_resources(cfg, profile, shots_selection, takeover=False) if cfg else dict(empty_est)
        est_takeover = (
            estimate_task_resources(cfg, profile, shots_selection, takeover=True)
            if cfg
            else {**empty_est, "takeover": True}
        )
        takeover_info = self._get_active_takeover_info()
        estimates = est_takeover if takeover_info else est_boot

        approval = self._ensure_json(row.get("approval_json"), None)
        if approval is None and row.get("approved_ccu_cap") is not None:
            approval = {
                "ccu_cap": row.get("approved_ccu_cap"),
                "confirmed_over_30": bool(row.get("approved_over_30")),
                "config_sha256": row.get("approved_config_sha256"),
                "approved_at": row.get("approved_at"),
                "consumed": bool(row.get("approval_consumed")),
                "invalid_reason": row.get("approval_invalid_reason"),
            }

        self_check = self._ensure_json(row.get("self_check_json"), None)
        last_run = self._get_latest_run_for_task(task_id)
        keepalive = None
        if last_run and last_run.get("is_takeover") and last_run.get("session_name"):
            keepalive = self._get_machine_keepalive_info(str(last_run.get("session_name")))
        source_path_val = row.get("source_path")
        source_filename = Path(str(source_path_val)).name if source_path_val else ""

        return {
            "id": task_id,
            "title": str(row.get("title") or task_id),
            "status": str(row.get("status") or "draft"),
            "queue_order": int(row.get("queue_order") or 0),
            "source_type": str(row.get("source_type") or "template"),
            "source_path": source_path_val,
            "source_filename": source_filename,
            "project_id": str(row.get("project_id") or (cfg or {}).get("project_id") or ""),
            "profile": profile,
            "shots_selection": shots_selection,
            "max_minutes": int(row.get("max_minutes") or 120),
            "config_path": str(cfg_path),
            "assets_dir": str(row.get("assets_dir") or (self._task_dir(task_id) / "assets")),
            "config_sha256": str(row.get("config_sha256") or ""),
            "self_check_passed": bool(row.get("self_check_passed")),
            "self_check_at": row.get("self_check_at"),
            "self_check": self_check,
            "approval": approval,
            "last_run_id": last_run["id"] if last_run else row.get("last_run_id"),
            "completed_shots": self._ensure_json(row.get("completed_shots_json"), []) or [],
            "shot_count": estimates["shot_count"],
            "selected_shot_count": estimates["shot_count"],
            "total_frames": estimates["total_frames"],
            "est_minutes": estimates["est_minutes"],
            "est_ccu": estimates["est_ccu"],
            "estimate": estimates,
            "estimate_boot": est_boot,
            "estimate_takeover": est_takeover,
            "machine_keepalive": keepalive,
            "drive_folder_id": str(row.get("drive_folder_id") or ""),
            "drive_folder_name": str(row.get("drive_folder_name") or ""),
            "drive_folder_year": str(row.get("drive_folder_year") or ""),
            "drive_folder_confirmed": bool(row.get("drive_folder_confirmed")),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }

    def _serialize_run_row(
        self,
        run_row: dict[str, Any],
        cfg: dict[str, Any] | None = None,
        task_row: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        out = dict(run_row)
        status = str(out.get("status") or "starting")
        phase = str(out.get("phase") or status)
        out["pause_after_shot"] = bool(out.get("pause_after_shot"))
        out["abort_requested"] = bool(out.get("abort_requested"))
        out["is_takeover"] = bool(out.get("is_takeover"))
        out["actual_ccu_is_estimate"] = bool(out.get("actual_ccu_is_estimate"))
        out["phase_label"] = _RUN_PHASE_LABELS.get(phase, phase)
        out["accelerator"] = str(out.get("accelerator") or "G4")
        out["machine_keepalive"] = (
            self._get_machine_keepalive_info(str(out.get("session_name")))
            if out["is_takeover"] and out.get("session_name")
            else None
        )

        logs = self._ensure_json(out.get("log_tail_json"), []) or []
        lp_str = out.get("log_path")
        if status in ("starting", "running") and lp_str:
            lp = Path(str(lp_str))
            if lp.is_file():
                try:
                    logs = lp.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
                except Exception:
                    pass
        out["logs"] = logs
        out["log_tail"] = "\n".join(str(x) for x in logs)

        started_dt = db_mod.parse_iso(out.get("started_at")) if callable(getattr(db_mod, "parse_iso", None)) else None
        finished_dt = db_mod.parse_iso(out.get("finished_at")) if callable(getattr(db_mod, "parse_iso", None)) else None
        elapsed_sec: float | None = None
        if started_dt is not None:
            end_dt = finished_dt if finished_dt is not None else db_mod.datetime.now(db_mod.TZ)
            elapsed_sec = max(0.0, (end_dt - started_dt).total_seconds())
        out["elapsed_sec"] = round(elapsed_sec, 1) if elapsed_sec is not None else None

        if out.get("ccu_cap") is None and task_row is not None:
            app_obj = self._ensure_json(task_row.get("approval_json"), {}) or {}
            if app_obj.get("ccu_cap") is not None:
                out["ccu_cap"] = app_obj.get("ccu_cap")

        if out.get("estimated_spent_ccu") is None and elapsed_sec is not None and elapsed_sec > 0:
            out["estimated_spent_ccu"] = round(elapsed_sec / 3600.0 * DEFAULT_G4_RATE_PER_HOUR, 3)

        completed = self._ensure_json(out.get("completed_shots_json"), []) or []
        qc_summary = self._ensure_json(out.get("qc_summary_json"), {}) or {}
        req_ids = self._ensure_json(out.get("shots_requested_json"), []) or []
        shots_by_id = {
            str(s.get("shot_id")): s
            for s in ((cfg or {}).get("shots") or [])
            if isinstance(s, dict) and s.get("shot_id")
        }
        if not req_ids and shots_by_id:
            req_ids = list(shots_by_id.keys())
        cur_shot = str(out.get("current_shot_id") or "")
        completed_set = {str(x) for x in completed}

        shot_cards: list[dict[str, Any]] = []
        for sid in req_ids:
            sid_s = str(sid)
            s_cfg = shots_by_id.get(sid_s) or {}
            qc = qc_summary.get(sid_s) if isinstance(qc_summary, dict) else None
            if isinstance(qc, dict):
                passed = bool(qc.get("passed"))
                s_status = "qc_passed" if passed else "qc_failed"
                qc_checks = [
                    {"name": "qc", "label": "passed" if passed else "failed", "ok": passed},
                ]
                if qc.get("frames") is not None:
                    qc_checks.append(
                        {"name": "frames", "label": f"Frames {qc['frames']}/{qc.get('expected_frames') or qc['frames']}", "ok": passed}
                    )
                if qc.get("resolution"):
                    qc_checks.append({"name": "res", "label": str(qc["resolution"]), "ok": passed})
                detail_txt = str(qc.get("clip") or "")
            elif sid_s in completed_set:
                s_status = "qc_passed"
                qc_checks = [{"name": "qc", "label": "passed", "ok": True}]
                detail_txt = ""
            elif status in ("starting", "running") and cur_shot == sid_s:
                s_status = "running"
                qc_checks = []
                detail_txt = "Generating or uploading QC"
            elif status in ("aborted", "failed") and cur_shot == sid_s:
                s_status = "failed"
                qc_checks = []
                detail_txt = str(out.get("error") or status)
            else:
                s_status = "pending"
                qc_checks = []
                detail_txt = ""

            shot_cards.append(
                {
                    "shot_id": sid_s,
                    "status": s_status,
                    "frames": int((qc or {}).get("expected_frames") or s_cfg.get("frames") or 0) or None,
                    "resolution": (qc or {}).get("resolution"),
                    "qc_checks": qc_checks,
                    "detail": detail_txt,
                    "error": None if s_status != "failed" else str(out.get("error") or ""),
                }
            )
        out["shots"] = shot_cards
        return out

    def _db_get_task_raw(self, task_id: str) -> dict[str, Any]:
        fn = getattr(self.db, "get_task", None)
        row = fn(task_id) if callable(fn) else None
        if not row:
            raise TaskError("task_not_found", f"Task not found: {task_id}", status_code=404)
        return dict(row)

    def _db_list_tasks_raw(self, status_filter: str | None = None, *, include_system: bool = False) -> list[dict[str, Any]]:
        fn = getattr(self.db, "list_tasks", None)
        if callable(fn):
            rows = fn(status=status_filter) if status_filter and status_filter != "all" else fn()
            out = [dict(r) for r in rows]
            if not include_system:
                out = [
                    r
                    for r in out
                    if str(r.get("id") or "") != STUDIO_WORKSPACE_TASK_ID
                    and str(r.get("source_type") or "") != SYSTEM_WORKSPACE_SOURCE_TYPE
                ]
            return out
        return []

    def _db_insert_task(self, fields: dict[str, Any]) -> dict[str, Any]:
        fn = getattr(self.db, "create_task", None)
        if callable(fn):
            return dict(fn(fields))
        raise TaskError("db_not_ready", "DB is missing create_task method", status_code=500)

    def _db_update_task(self, task_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        fn = getattr(self.db, "update_task", None)
        if callable(fn):
            row = fn(task_id, **fields)
            if row is not None:
                return dict(row)
        return self._db_get_task_raw(task_id)

    def _db_delete_task(self, task_id: str) -> None:
        fn = getattr(self.db, "delete_task", None)
        if callable(fn):
            fn(task_id)

    def _db_reorder_tasks(self, ordered_ids: list[str]) -> None:
        fn = getattr(self.db, "reorder_tasks", None)
        if callable(fn):
            fn(ordered_ids)

    def _get_latest_run_for_task(self, task_id: str) -> dict[str, Any] | None:
        fn = getattr(self.db, "get_latest_task_run", None)
        if callable(fn):
            r = fn(task_id)
            return dict(r) if r else None
        list_fn = getattr(self.db, "list_task_runs", None)
        if callable(list_fn):
            runs = list_fn(task_id=task_id, limit=1)
            return dict(runs[0]) if runs else None
        return None

    def _db_create_run(self, fields: dict[str, Any]) -> dict[str, Any]:
        fn = getattr(self.db, "create_task_run", None)
        if callable(fn):
            return dict(fn(fields))
        raise TaskError("db_not_ready", "DB is missing create_task_run method", status_code=500)

    def _db_update_run(self, run_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        fn = getattr(self.db, "update_task_run", None)
        if callable(fn):
            row = fn(run_id, **fields)
            if row is not None:
                return dict(row)
        get_fn = getattr(self.db, "get_task_run", None)
        if callable(get_fn):
            row = get_fn(run_id)
            if row is not None:
                return dict(row)
        return fields

    def _db_log_event(self, event_type: str, message: str, detail: dict[str, Any] | None = None) -> None:
        add_fn = getattr(self.db, "add_event", None)
        if callable(add_fn):
            try:
                add_fn(event_type, message, data=detail)
                return
            except Exception:
                pass
        fn = getattr(self.db, "log_event", None)
        if callable(fn):
            try:
                fn(event_type, message, detail=detail)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Templates & Task CRUD
    # ------------------------------------------------------------------
    def list_templates(self) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for path in self._resolve_sample_configs():
            try:
                cfg = load_json_utf8(path)
            except Exception:
                continue
            assets_info = inspect_config_assets(cfg, path.parent / "assets")
            all_images_exist = bool(assets_info["available_images"]) and all(
                img["exists"] for img in assets_info["available_images"]
            )
            any_asset_exists = any(img["exists"] for img in assets_info["available_images"]) or any(
                v["exists"] for v in assets_info["available_voice_seeds"]
            )
            is_template = path.name.startswith("template_")
            items.append(
                {
                    "id": path.stem,
                    "title": str(cfg.get("title") or cfg.get("project_name") or cfg.get("project_id") or path.stem),
                    "filename": path.name,
                    "path": str(path),
                    "source_type": "template" if is_template else "existing",
                    "is_template": is_template,
                    "project_id": str(cfg.get("project_id") or path.stem),
                    "pipeline_mode": str(cfg.get("pipeline_mode") or "ref2va"),
                    "shot_count": len(cfg.get("shots") or []),
                    "has_local_assets": all_images_exist or any_asset_exists,
                    "all_images_local": all_images_exist,
                }
            )
        return {"templates": items}

    def _validate_project_config_shape(self, cfg: Any) -> dict[str, Any]:
        if not isinstance(cfg, dict):
            raise TaskError("invalid_config", "project_config must be a JSON object", status_code=422)
        shots = cfg.get("shots")
        if not isinstance(shots, list) or not shots:
            raise TaskError("invalid_config", "project_config must contain a non-empty shots list", status_code=422)
        for idx, s in enumerate(shots):
            if not isinstance(s, dict):
                raise TaskError("invalid_config", f"shots[{idx}] must be an object", status_code=422)
            sid = str(s.get("shot_id") or "").strip()
            if not sid:
                raise TaskError("invalid_config", f"shots[{idx}] is missing shot_id", status_code=422)
            if "frames" not in s:
                raise TaskError("invalid_config", f"Shot {sid} is missing frames field", status_code=422)
        if not isinstance(cfg.get("input_assets"), dict):
            raise TaskError("invalid_config", "project_config is missing input_assets object", status_code=422)
        if "quality_profiles" in cfg and cfg["quality_profiles"] is not None:
            if not isinstance(cfg.get("quality_profiles"), dict):
                raise TaskError("invalid_config", "project_config quality_profiles must be an object", status_code=422)
        return cfg

    def _copy_small_asset_file(
        self,
        src_file: Path,
        dest_assets_dir: Path,
        filename: str,
        *,
        is_voice: bool,
        copied: list[str],
        copied_set: set[str],
    ) -> None:
        if not src_file.is_file() or src_file.stat().st_size > SMALL_ASSET_MAX_BYTES:
            return
        if is_voice and src_file.parent.name == "voice":
            dst_file = dest_assets_dir / "voice" / filename
        else:
            dst_file = dest_assets_dir / filename
        rel = str(dst_file.relative_to(dest_assets_dir)).replace("\\", "/")
        if rel in copied_set:
            return
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        copied_set.add(rel)
        copied.append(rel)

    def _copy_local_assets_for_task(
        self,
        cfg: dict[str, Any],
        dest_assets_dir: Path,
        search_dirs: list[Path],
        explicit_files: Any = None,
    ) -> list[str]:
        dest_assets_dir.mkdir(parents=True, exist_ok=True)
        copied: list[str] = []
        copied_set: set[str] = set()
        input_assets = cfg.get("input_assets") or {}

        explicit_items: list[tuple[str, Path]] = []
        if isinstance(explicit_files, dict):
            for fname, fpath in explicit_files.items():
                if fname and fpath:
                    explicit_items.append((str(fname).strip(), Path(str(fpath))))
        elif isinstance(explicit_files, (list, tuple)):
            for fpath in explicit_files:
                if fpath:
                    p = Path(str(fpath))
                    explicit_items.append((p.name, p))

        for fn, src_file in explicit_items:
            self._copy_small_asset_file(
                src_file,
                dest_assets_dir,
                fn,
                is_voice=fn.lower().endswith(".wav"),
                copied=copied,
                copied_set=copied_set,
            )

        candidates: list[tuple[str, bool]] = []
        for info in (input_assets.get("images") or {}).values():
            if isinstance(info, dict) and info.get("filename"):
                candidates.append((str(info["filename"]).strip(), False))
        for info in (input_assets.get("voice_seeds") or {}).values():
            if isinstance(info, dict) and info.get("filename"):
                candidates.append((str(info["filename"]).strip(), True))

        for fn, is_voice in candidates:
            if not fn:
                continue
            src_file = next(
                (
                    hit
                    for base_dir in search_dirs
                    if base_dir and base_dir.is_dir()
                    for hit in (find_local_asset_file(base_dir, fn, allow_voice_subdir=is_voice),)
                    if hit is not None
                ),
                None,
            )
            if src_file is not None:
                self._copy_small_asset_file(
                    src_file,
                    dest_assets_dir,
                    fn,
                    is_voice=is_voice,
                    copied=copied,
                    copied_set=copied_set,
                )

        return copied

    def create_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise TaskError("invalid_payload", "Request payload must be a JSON object", status_code=422)

        source_type = str(payload.get("source_type") or "template").strip().lower()
        if source_type not in ("existing", "import", "template"):
            raise TaskError(
                "invalid_source_type",
                f"Unsupported source_type: {source_type}; allowed: existing/import/template",
                status_code=422,
            )

        cfg: dict[str, Any]
        source_ref = ""
        search_asset_dirs: list[Path] = []

        explicit_assets_dir = payload.get("assets_source_dir")
        if explicit_assets_dir:
            search_asset_dirs.append(Path(str(explicit_assets_dir)))

        if source_type == "import":
            raw_json = payload.get("config_json")
            if raw_json is None:
                raise TaskError("missing_config_json", "import mode requires config_json", status_code=422)
            if isinstance(raw_json, str):
                try:
                    cfg = json.loads(raw_json.lstrip("\ufeff"))
                except json.JSONDecodeError as exc:
                    raise TaskError("invalid_config_json", f"Failed to parse imported JSON: {exc}", status_code=422) from exc
            elif isinstance(raw_json, dict):
                cfg = copy.deepcopy(raw_json)
            else:
                raise TaskError("invalid_config_json", "config_json must be a JSON string or object", status_code=422)
            source_ref = str(payload.get("source_ref") or "import")
        else:
            raw_path = payload.get("config_path") or payload.get("template_path") or payload.get("source_path")
            if source_type == "template" and not raw_path:
                chosen = self.h3_dir / "template_project_config.json"
            else:
                if not raw_path:
                    raise TaskError("missing_config_path", f"{source_type} mode requires config_path", status_code=422)
                p = Path(str(raw_path))
                if not p.is_absolute():
                    for base in (self.h3_dir, self.repo_root / "h3", self.repo_root):
                        cand = (base / p).resolve()
                        if cand.is_file():
                            p = cand
                            break
                chosen = p
            if not chosen.is_file():
                raise TaskError("config_not_found", f"Config template or file not found: {chosen}", status_code=404)
            cfg = load_json_utf8(chosen)
            source_ref = chosen.name
            search_asset_dirs.extend([chosen.parent / "assets", self.h3_dir / "assets", self.repo_root / "assets"])

        self._validate_project_config_shape(cfg)

        task_id = f"task_{uuid.uuid4().hex[:10]}"
        task_dir = self._task_dir(task_id)
        assets_dir = task_dir / "assets"
        cfg_path = task_dir / "project_config.json"

        default_title = str(cfg.get("title") or cfg.get("project_name") or cfg.get("project_id") or source_ref or task_id)
        title = str(payload.get("title") or default_title).strip() or default_title
        cfg["title"] = title
        if "project_name" in cfg:
            cfg["project_name"] = title
        profile = str(payload.get("profile") or "speed").strip().lower()
        if profile not in ("speed", "standard", "quality"):
            raise TaskError("invalid_profile", f"Invalid quality profile: {profile}", status_code=422)
        shots_selection = str(payload.get("shots_selection") or "ALL").strip() or "ALL"
        max_minutes = int(payload.get("max_minutes") or 120)
        if max_minutes <= 0:
            raise TaskError("invalid_max_minutes", "max_minutes must be greater than 0", status_code=422)

        with self._lock:
            existing_rows = self._db_list_tasks_raw()
            next_order = max((int(r.get("queue_order") or 0) for r in existing_rows), default=0) + 1

            copied_assets = self._copy_local_assets_for_task(
                cfg,
                assets_dir,
                search_asset_dirs,
                explicit_files=payload.get("asset_files"),
            )
            _, config_sha256 = save_json_utf8_no_bom(cfg_path, cfg)
            now = self._now_iso()

            row = self._db_insert_task(
                {
                    "id": task_id,
                    "title": title,
                    "status": "draft",
                    "queue_order": next_order,
                    "source_type": source_type,
                    "source_path": source_ref,
                    "project_id": str(cfg.get("project_id") or ""),
                    "profile": profile,
                    "shots_selection": shots_selection,
                    "max_minutes": max_minutes,
                    "config_path": str(cfg_path),
                    "assets_dir": str(assets_dir),
                    "config_sha256": config_sha256,
                    "self_check_passed": 0,
                    "self_check_json": None,
                    "approval_json": None,
                    "created_at": now,
                    "updated_at": now,
                }
            )
            self._db_log_event(
                "task_created",
                f"Created task {title} ({task_id})",
                {"task_id": task_id, "source_type": source_type, "copied_assets": copied_assets},
            )
            res = {
                "task": self._serialize_task_row(row, cfg),
                "copied_assets": copied_assets,
            }
        self._notify_change(force=True)
        return res

    def list_tasks(self, status_filter: str | None = None) -> dict[str, Any]:
        all_rows = self._db_list_tasks_raw()
        all_rows.sort(key=lambda r: (int(r.get("queue_order") or 0), str(r.get("created_at") or "")))

        summary: dict[str, int] = {"total": len(all_rows)}
        for st in TASK_STATUSES:
            summary[st] = 0
        for row in all_rows:
            st = str(row.get("status") or "draft")
            summary[st] = summary.get(st, 0) + 1

        sf = (status_filter or "").strip().lower()
        if sf and sf != "all":
            filtered = [r for r in all_rows if str(r.get("status") or "").lower() == sf]
        else:
            filtered = all_rows

        return {
            "tasks": [self._serialize_task_row(r) for r in filtered],
            "summary": summary,
            "machine_keepalive": self._get_machine_keepalive_info(),
        }

    def reorder_tasks(self, ordered_ids: list[str]) -> dict[str, Any]:
        if not isinstance(ordered_ids, list) or not all(isinstance(x, str) and x.strip() for x in ordered_ids):
            raise TaskError("invalid_ordered_ids", "ordered_ids must be a list of non-empty strings", status_code=422)

        with self._lock:
            all_rows = self._db_list_tasks_raw()
            existing_ids = [str(r["id"]) for r in all_rows]
            existing_set = set(existing_ids)

            deduped: list[str] = []
            seen: set[str] = set()
            for tid in ordered_ids:
                if tid not in existing_set:
                    raise TaskError("task_not_found", f"Reorder list contains unknown task: {tid}", status_code=404)
                if tid not in seen:
                    seen.add(tid)
                    deduped.append(tid)
            for tid in existing_ids:
                if tid not in seen:
                    deduped.append(tid)

            self._db_reorder_tasks(deduped)
            self._db_log_event("tasks_reordered", "Updated task queue order", {"ordered_ids": deduped})
        self._notify_change(force=True)
        return self.list_tasks()

    def delete_task(self, task_id: str) -> dict[str, Any]:
        if str(task_id or "").strip() == STUDIO_WORKSPACE_TASK_ID:
            raise TaskError("system_workspace_protected", "Built-in Studio workspace container cannot be deleted", status_code=422)
        with self._lock:
            row = self._db_get_task_raw(task_id)
            if str(row.get("status")) in ACTIVE_TASK_STATUSES:
                raise TaskError("task_running", "Cannot delete a running task; abort it or wait for completion first", status_code=409)
            self._db_delete_task(task_id)
            self._run_threads.pop(task_id, None)
            task_dir = self._task_dir(task_id)
            if task_dir.is_dir():
                shutil.rmtree(task_dir, ignore_errors=True)
            self._db_log_event("task_deleted", f"Deleted task {task_id}", {"task_id": task_id})
        self._notify_change(force=True)
        return {"ok": True, "deleted_task_id": task_id}

    # ------------------------------------------------------------------
    # Storyboard Detail & Edit + Invalidation
    # ------------------------------------------------------------------
    def _build_structured_shots(
        self,
        cfg: dict[str, Any],
        assets_info: dict[str, Any],
    ) -> list[dict[str, Any]]:
        voices_meta = (cfg.get("input_assets") or {}).get("voice_seeds") or {}
        speaker_to_voice: dict[str, dict[str, Any]] = {}
        for v_rec in assets_info["available_voice_seeds"]:
            spk = str(v_rec.get("speaker") or "").strip()
            if spk and spk not in speaker_to_voice:
                speaker_to_voice[spk] = v_rec
            role = str(v_rec.get("role") or "").strip()
            if role and role not in speaker_to_voice:
                speaker_to_voice[role] = v_rec
        for role, info in voices_meta.items():
            if isinstance(info, dict):
                spk = str(info.get("speaker") or role).strip()
                fn = str(info.get("filename") or "").strip()
                if spk and spk not in speaker_to_voice and fn:
                    speaker_to_voice[spk] = {"role": role, "speaker": spk, "filename": fn, "exists": False}

        structured: list[dict[str, Any]] = []
        for shot in cfg.get("shots") or []:
            if not isinstance(shot, dict):
                continue
            frames = int(shot.get("frames") or 0)
            dialogue_text, lang_tag = extract_shot_dialogue(shot)
            metrics = compute_shot_metrics(frames, dialogue_text)
            speaker = str(shot.get("speaker") or "").strip()
            ref_images = [str(x) for x in (shot.get("ref_images") or [])]
            ref_audios = [str(x) for x in (shot.get("ref_audios") or [])]
            is_key_shot = bool(shot.get("is_key_shot"))

            matched_voice = speaker_to_voice.get(speaker) if speaker else None
            if is_key_shot:
                voice_match = {
                    "mode": "self_anchor",
                    "matched": True,
                    "suggested_audio": None,
                    "detail": "Key voice anchor shot (self-anchored)",
                }
            elif ref_audios:
                voice_match = {
                    "mode": "explicit_ref_audio",
                    "matched": True,
                    "suggested_audio": ref_audios[0],
                    "detail": f"Bound reference audio: {', '.join(ref_audios)}",
                }
            elif matched_voice:
                voice_match = {
                    "mode": "speaker_seed_available",
                    "matched": bool(dialogue_text),
                    "suggested_audio": matched_voice.get("filename"),
                    "detail": f"Suggested voice seed for {speaker}: {matched_voice.get('filename')}",
                }
            elif dialogue_text:
                voice_match = {
                    "mode": "missing_voice_ref",
                    "matched": False,
                    "suggested_audio": None,
                    "detail": f"Dialogue present but no reference audio bound (speaker={speaker or 'unspecified'})",
                }
            else:
                voice_match = {
                    "mode": "silent",
                    "matched": True,
                    "suggested_audio": None,
                    "detail": "Silent shot; no reference audio needed",
                }

            structured.append(
                {
                    "shot_id": str(shot.get("shot_id") or ""),
                    "description": str(shot.get("description") or ""),
                    "speaker": speaker,
                    "is_key_shot": is_key_shot,
                    "frames": frames,
                    "dialogue_text": dialogue_text,
                    "lang_tag": lang_tag,
                    "char_count": metrics["char_count"],
                    "spoken_chars": metrics["spoken_chars"],
                    "duration_sec": metrics["duration_sec"],
                    "effective_speak_sec": metrics["effective_speak_sec"],
                    "chars_per_sec": metrics["chars_per_sec"],
                    "over_speed": metrics["over_speed"],
                    "recommended_frames": metrics["recommended_frames"],
                    "valid_frames": metrics["valid_frames"],
                    "ref_images": ref_images,
                    "ref_audios": ref_audios,
                    "seeds": list(shot.get("seeds") or []),
                    "voice_match": voice_match,
                    "prompt": str(shot.get("prompt") or ""),
                    "first_frame_prompt": shot.get("first_frame_prompt"),
                    "first_frame": shot.get("first_frame"),
                    "ui_at_refs": list(shot.get("ui_at_refs") or []),
                    "ui_raw_prompt": str(shot.get("ui_raw_prompt") or ""),
                }
            )
        return structured

    def get_task_detail(self, task_id: str) -> dict[str, Any]:
        row = self._db_get_task_raw(task_id)
        cfg_path = self._task_config_path(row)
        if not cfg_path.is_file():
            raise TaskError("config_missing", f"Task config file not found: {cfg_path}", status_code=404)
        cfg = load_json_utf8(cfg_path)
        assets_dir = self._task_assets_dir(row)
        assets_info = inspect_config_assets(cfg, assets_dir)
        task_info = self._serialize_task_row(row, cfg)
        shots = self._build_structured_shots(cfg, assets_info)
        last_run_raw = self._get_latest_run_for_task(task_id)
        last_run = self._serialize_run_row(last_run_raw, cfg=cfg, task_row=row) if last_run_raw else None
        active_run = last_run if (last_run and last_run.get("status") in ("starting", "running")) else None
        candidate_pool: dict[str, Any] | None = None
        ref_updates: list[dict[str, Any]] = []
        if self._studio_provider is not None:
            try:
                candidate_pool = self._studio_provider.build_task_candidate_pool(
                    task_id, cfg=cfg, assets_info=assets_info
                )
                ref_updates = self._studio_provider.get_task_ref_updates(task_id, cfg=cfg).get("updates") or []
            except Exception:
                candidate_pool = None
                ref_updates = []

        return {
            "task": task_info,
            "shots": shots,
            "available_images": assets_info["available_images"],
            "available_voice_seeds": assets_info["available_voice_seeds"],
            "candidate_pool": candidate_pool,
            "ref_updates": ref_updates,
            "self_check": task_info["self_check"],
            "approval": task_info["approval"],
            "last_run": last_run,
            "active_run": active_run,
            "estimates": task_info["estimate"],
            "estimate_boot": task_info["estimate_boot"],
            "estimate_takeover": task_info["estimate_takeover"],
            "machine_keepalive": task_info.get("machine_keepalive"),
        }

    def update_task_config(self, task_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise TaskError("invalid_payload", "Request payload must be a JSON object", status_code=422)

        with self._lock:
            row = self._db_get_task_raw(task_id)
            if str(row.get("status")) in ACTIVE_TASK_STATUSES:
                raise TaskError("task_running", "Task is currently running; config cannot be edited", status_code=409)

            cfg_path = self._task_config_path(row)
            cfg = load_json_utf8(cfg_path)
            is_flash = str(cfg.get("pipeline_mode") or "ref2va").strip().lower() == "flash"

            title = str(payload.get("title") if "title" in payload else row.get("title") or "").strip()
            if not title:
                raise TaskError("invalid_title", "Task title cannot be empty", status_code=422)

            profile = str(payload.get("profile") if "profile" in payload else row.get("profile") or "speed").strip().lower()
            if profile not in ("speed", "standard", "quality"):
                raise TaskError("invalid_profile", f"Invalid quality profile: {profile}", status_code=422)

            shots_selection = str(
                payload.get("shots_selection") if "shots_selection" in payload else row.get("shots_selection") or "ALL"
            ).strip() or "ALL"

            raw_max_min = payload.get("max_minutes") if "max_minutes" in payload else row.get("max_minutes") or 120
            try:
                max_minutes = int(raw_max_min)
            except (TypeError, ValueError) as exc:
                raise TaskError("invalid_max_minutes", f"Invalid max_minutes: {raw_max_min!r}", status_code=422) from exc
            if max_minutes <= 0:
                raise TaskError("invalid_max_minutes", "max_minutes must be greater than 0", status_code=422)

            if "shots" in payload:
                incoming_shots = payload["shots"]
                if not isinstance(incoming_shots, list) or not incoming_shots:
                    raise TaskError("invalid_shots", "shots must be a non-empty list", status_code=422)

                existing_by_id = {
                    str(s.get("shot_id")): s
                    for s in (cfg.get("shots") or [])
                    if isinstance(s, dict) and s.get("shot_id")
                }
                template_shot = copy.deepcopy((cfg.get("shots") or [{}])[0])
                seen_ids: set[str] = set()
                new_shots: list[dict[str, Any]] = []

                for idx, item in enumerate(incoming_shots):
                    if not isinstance(item, dict):
                        raise TaskError("invalid_shot", f"shots[{idx}] must be an object", status_code=422)
                    sid = str(item.get("shot_id") or "").strip()
                    if not sid:
                        raise TaskError("missing_shot_id", f"shots[{idx}] is missing shot_id", status_code=422)
                    if sid in seen_ids:
                        raise TaskError("duplicate_shot_id", f"Duplicate shot_id: {sid}", status_code=422)
                    seen_ids.add(sid)

                    raw_frames = item.get("frames")
                    if isinstance(raw_frames, bool) or not isinstance(raw_frames, int):
                        try:
                            if isinstance(raw_frames, str) and raw_frames.strip():
                                raw_frames = int(raw_frames.strip())
                            else:
                                raise ValueError("not int")
                        except Exception as exc:
                            raise TaskError(
                                "invalid_frames",
                                f"Shot {sid} frames must be an integer, got: {item.get('frames')!r}",
                                status_code=422,
                            ) from exc
                    if not is_valid_frames(raw_frames):
                        raise TaskError(
                            "invalid_frames_17k_plus_5",
                            f"Shot {sid} frames={raw_frames} violates 17k+5 rule (frames >= 5)",
                            status_code=422,
                            detail={"shot_id": sid, "frames": raw_frames},
                        )

                    ref_images = item.get("ref_images")
                    if ref_images is None:
                        ref_images = list((existing_by_id.get(sid) or {}).get("ref_images") or [])
                    if not isinstance(ref_images, list):
                        raise TaskError("invalid_ref_images", f"Shot {sid} ref_images must be a list", status_code=422)
                    if len(ref_images) > MAX_REF_IMAGES_PER_SHOT:
                        raise TaskError(
                            "too_many_ref_images",
                            f"Shot {sid} has {len(ref_images)} reference images, exceeding limit of {MAX_REF_IMAGES_PER_SHOT}",
                            status_code=422,
                            detail={"shot_id": sid, "count": len(ref_images), "max": MAX_REF_IMAGES_PER_SHOT},
                        )

                    ref_audios = item.get("ref_audios")
                    if ref_audios is None:
                        ref_audios = list((existing_by_id.get(sid) or {}).get("ref_audios") or [])
                    if not isinstance(ref_audios, list):
                        raise TaskError("invalid_ref_audios", f"Shot {sid} ref_audios must be a list", status_code=422)

                    base = copy.deepcopy(existing_by_id.get(sid) or template_shot)
                    base["shot_id"] = sid
                    base["frames"] = raw_frames
                    base["ref_images"] = [str(x).strip() for x in ref_images if str(x).strip()]
                    base["ref_audios"] = [str(x).strip() for x in ref_audios if str(x).strip()]

                    if "description" in item:
                        base["description"] = str(item.get("description") or "")
                    if "speaker" in item:
                        base["speaker"] = str(item.get("speaker") or "")
                    if "is_key_shot" in item:
                        base["is_key_shot"] = bool(item.get("is_key_shot"))
                    if "seeds" in item and isinstance(item["seeds"], list) and item["seeds"]:
                        base["seeds"] = [int(x) for x in item["seeds"]]
                    elif not base.get("seeds"):
                        base["seeds"] = [1001 + idx]

                    if "prompt" in item and item["prompt"] is not None:
                        base["prompt"] = str(item["prompt"])
                    if "dialogue_text" in item:
                        dlg_text = str(item.get("dialogue_text") or "")
                        _, orig_lang = extract_shot_dialogue(base)
                        lang_tag = str(item.get("lang_tag") or orig_lang or "[English]")
                        if is_flash and "dialogue_text" in base and not _D_TAG_RE.search(str(base.get("prompt") or "")):
                            base["dialogue_text"] = dlg_text.strip()
                        else:
                            base["prompt"] = write_dialogue_to_prompt(str(base.get("prompt") or ""), dlg_text, lang_tag)
                    if "first_frame_prompt" in item and item["first_frame_prompt"] is not None:
                        base["first_frame_prompt"] = str(item["first_frame_prompt"])
                    if "first_frame" in item:
                        base["first_frame"] = str(item["first_frame"]) if item["first_frame"] else None
                    if "ui_at_refs" in item and isinstance(item["ui_at_refs"], list):
                        base["ui_at_refs"] = list(item["ui_at_refs"])
                    if "ui_raw_prompt" in item and item["ui_raw_prompt"] is not None:
                        base["ui_raw_prompt"] = str(item["ui_raw_prompt"])
                    if "binding_notes" in item and item["binding_notes"] is not None:
                        base["binding_notes"] = str(item["binding_notes"])

                    new_shots.append(base)

                cfg["shots"] = new_shots
                orig_project_id = str(cfg.get("project_id") or "")
                if orig_project_id in DEMO_TRAILER_PROJECT_IDS:
                    actual_frames = [int(s.get("frames") or 0) for s in new_shots]
                    if actual_frames != EXPECTED_S1_S12_FRAMES:
                        cfg["project_id"] = f"{orig_project_id}-{task_id[-6:]}"

            all_ids = [str(s.get("shot_id") or "") for s in (cfg.get("shots") or []) if s.get("shot_id")]
            parse_shots_selection(shots_selection, all_ids)

            cfg["title"] = title
            if "project_name" in cfg:
                cfg["project_name"] = title
            _, new_sha256 = save_json_utf8_no_bom(cfg_path, cfg)

            old_approval = self._ensure_json(row.get("approval_json"), None)
            new_approval = None
            if old_approval:
                new_approval = {
                    **old_approval,
                    "valid": False,
                    "invalid_reason": "config_modified",
                    "invalidated_at": self._now_iso(),
                }

            now = self._now_iso()
            self._db_update_task(
                task_id,
                {
                    "title": title,
                    "project_id": str(cfg.get("project_id") or ""),
                    "profile": profile,
                    "shots_selection": shots_selection,
                    "max_minutes": max_minutes,
                    "config_sha256": new_sha256,
                    "self_check_passed": 0,
                    "self_check_at": None,
                    "self_check_json": None,
                    "approval_json": json.dumps(new_approval, ensure_ascii=False) if new_approval else None,
                    "status": "draft",
                    "updated_at": now,
                },
            )
            self._db_log_event(
                "task_config_updated",
                f"Updated task config {title} ({task_id}); cleared self-check and approval (config_modified)",
                {"task_id": task_id, "config_sha256": new_sha256},
            )

        res = self.get_task_detail(task_id)
        self._notify_change(force=True)
        return res

    # ------------------------------------------------------------------
    # 0-CCU Local Self-Check
    # ------------------------------------------------------------------
    def _run_subprocess_text(self, cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> tuple[int, str]:
        proc = self._subprocess_runner(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        out = "\n".join(part for part in (proc.stdout or "", proc.stderr or "") if part).strip()
        return int(proc.returncode), out

    def run_self_check(self, task_id: str, *, shots_override: str | None = None) -> dict[str, Any]:
        with self._lock:
            row = self._db_get_task_raw(task_id)
            if str(row.get("status")) in ACTIVE_TASK_STATUSES:
                raise TaskError("task_running", "Task is currently running; self-check cannot be executed", status_code=409)

            cfg_path = self._task_config_path(row)
            if not cfg_path.is_file():
                raise TaskError("config_missing", f"Task config file not found: {cfg_path}", status_code=404)
            cfg = load_json_utf8(cfg_path)
            raw_bytes = cfg_path.read_bytes()
            current_sha = compute_sha256_bytes(raw_bytes)
            assets_dir = self._task_assets_dir(row)

            profile = str(row.get("profile") or "speed")
            shots_selection = str(shots_override or row.get("shots_selection") or "ALL")

        py_exe = self._resolve_python_exe()
        bootstrap_script = self.h3_dir / "g4_bootstrap_and_comfy.py"
        runner_script = self.h3_dir / "run_video_pipeline.py"

        # 1. verify-config subprocess
        verify_cmd = [
            py_exe,
            str(bootstrap_script),
            "--mode",
            "verify-config",
            "--config",
            str(cfg_path),
        ]
        if not bootstrap_script.is_file():
            rc_v, out_v = 1, f"verify-config script not found: {bootstrap_script}"
        else:
            try:
                rc_v, out_v = self._run_subprocess_text(verify_cmd, cwd=self.h3_dir)
            except Exception as exc:
                rc_v, out_v = 1, f"Failed to invoke verify-config: {exc}"
        verify_item = {
            "status": "pass" if rc_v == 0 else "fail",
            "passed": rc_v == 0,
            "exit_code": rc_v,
            "detail": "verify-config check passed" if rc_v == 0 else f"verify-config failed (exit={rc_v})",
            "log": out_v,
        }

        # 2. --dry-run subprocess inside temp dir
        if not runner_script.is_file():
            rc_d, out_d = 1, f"--dry-run runner script not found: {runner_script}"
        else:
            with tempfile.TemporaryDirectory(prefix=f"h3_dry_{task_id}_") as td_dir:
                dry_cmd = [
                    py_exe,
                    str(runner_script),
                    "--config",
                    str(cfg_path),
                    "--shots",
                    shots_selection,
                    "--profile",
                    profile,
                    "--dry-run",
                    "--output-root",
                    td_dir,
                ]
                try:
                    rc_d, out_d = self._run_subprocess_text(dry_cmd, cwd=self.h3_dir)
                except Exception as exc:
                    rc_d, out_d = 1, f"Failed to invoke --dry-run: {exc}"
        dry_item = {
            "status": "pass" if rc_d == 0 else "fail",
            "passed": rc_d == 0,
            "exit_code": rc_d,
            "detail": "Dry-run workflow compilation succeeded (0 CCU)" if rc_d == 0 else f"Dry-run compilation failed (exit={rc_d})",
            "log": out_d,
        }

        # 3. Storyboard guardrails re-check (17k+5, <=3 ref_images, <=3.6 chars/sec)
        shots = cfg.get("shots") or []
        all_ids = [str(s.get("shot_id") or "") for s in shots if s.get("shot_id")]
        try:
            selected_id_set = set(parse_shots_selection(shots_selection, all_ids))
        except TaskError:
            selected_id_set = set(all_ids)
        selected_shots = [s for s in shots if str(s.get("shot_id") or "") in selected_id_set]

        sb_failures: list[str] = []
        for s in selected_shots:
            sid = str(s.get("shot_id") or "")
            frames = int(s.get("frames") or 0)
            if not is_valid_frames(frames):
                sb_failures.append(f"{sid}: frames={frames} violates 17k+5 rule")
            refs = s.get("ref_images") or []
            if len(refs) > MAX_REF_IMAGES_PER_SHOT:
                sb_failures.append(f"{sid}: ref_images={len(refs)} exceeds limit of {MAX_REF_IMAGES_PER_SHOT}")
            dlg_text, _ = extract_shot_dialogue(s)
            metrics = compute_shot_metrics(frames, dlg_text)
            if metrics["over_speed"]:
                sb_failures.append(
                    f"{sid}: speech pace {metrics['chars_per_sec']} chars/sec exceeds 3.6 limit "
                    f"(current {frames} frames; recommended >= {metrics['recommended_frames']} frames)"
                )

        storyboard_item = {
            "status": "fail" if sb_failures else "pass",
            "detail": "Storyboard frames, reference image counts, and speech pacing all passed" if not sb_failures else "; ".join(sb_failures),
            "log": "\n".join(sb_failures) if sb_failures else f"Verified {len(selected_shots)} shot(s); all compliant.",
            "violations": sb_failures,
        }

        # 4. Local assets check (broken/undefined ref -> fail; defined ref missing local -> warn)
        assets_info = inspect_config_assets(cfg, assets_dir, selected_shots=selected_shots)
        if assets_info["broken_asset_refs"]:
            assets_status = "fail"
            assets_detail = (
                "Broken or undeclared asset references in config: " + ", ".join(assets_info["broken_asset_refs"])
            )
        elif assets_info["missing_local_files"]:
            assets_status = "warn"
            assets_detail = (
                "Config and dry-run passed; Place required files in local assets/ before real GPU run ("
                + ", ".join(assets_info["missing_local_files"])
                + ")"
            )
        else:
            assets_status = "pass"
            assets_detail = "All required local reference images and voice seeds are present"

        assets_item = {
            "status": assets_status,
            "detail": assets_detail,
            "log": assets_detail,
            "broken_asset_refs": assets_info["broken_asset_refs"],
            "missing_local_files": assets_info["missing_local_files"],
            "missing_placeholder_files": assets_info["missing_placeholder_files"],
            "missing_remote_backed_files": assets_info["missing_remote_backed_files"],
        }

        overall_passed = (
            verify_item["status"] == "pass"
            and dry_item["status"] == "pass"
            and storyboard_item["status"] == "pass"
            and assets_item["status"] in ("pass", "warn")
        )
        overall_status = "pass" if overall_passed else "fail"
        checked_at = self._now_iso()

        items_map = {
            "verify_config": verify_item,
            "dry_run": dry_item,
            "storyboard": storyboard_item,
            "assets": assets_item,
        }
        raw_output = "\n\n".join(
            part
            for part in (
                f"[verify-config exit={rc_v}]\n{out_v}".strip(),
                f"[--dry-run exit={rc_d}]\n{out_d}".strip(),
            )
            if part
        )
        self_check_report = {
            "overall": overall_status,
            "passed": overall_passed,
            "checked_at": checked_at,
            "config_sha256": current_sha,
            "items": items_map,
            "checks": items_map,
            "raw_output": raw_output,
        }

        with self._lock:
            latest_row = self._db_get_task_raw(task_id)
            old_status = str(latest_row.get("status") or "draft")
            old_app = self._ensure_json(latest_row.get("approval_json"), None)
            keep_approved = bool(
                old_status == "approved"
                and old_app
                and old_app.get("valid")
                and not old_app.get("consumed")
                and str(old_app.get("config_sha256") or "") == current_sha
            )
            if overall_passed:
                next_status = "approved" if keep_approved else "pending_approval"
            else:
                next_status = "self_check_failed"

            update_fields: dict[str, Any] = {
                "config_sha256": current_sha,
                "self_check_passed": 1 if overall_passed else 0,
                "self_check_at": checked_at,
                "self_check_json": json.dumps(self_check_report, ensure_ascii=False),
                "status": next_status,
                "updated_at": checked_at,
            }
            if not overall_passed and latest_row.get("approval_json"):
                old_app = self._ensure_json(latest_row.get("approval_json"), {})
                old_app["valid"] = False
                old_app["invalid_reason"] = "self_check_failed"
                update_fields["approval_json"] = json.dumps(old_app, ensure_ascii=False)

            updated_row = self._db_update_task(task_id, update_fields)
            self._db_log_event(
                "task_self_check",
                f"Task {task_id} self-check completed: {overall_status}",
                {"task_id": task_id, "passed": overall_passed},
            )
            res = {
                "self_check": self_check_report,
                "task": self._serialize_task_row(updated_row, cfg),
            }
        self._notify_change(force=True)
        return res

    # ------------------------------------------------------------------
    # Single-Task Approval Guardrails
    # ------------------------------------------------------------------
    def approve_task(self, task_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise TaskError("invalid_payload", "Request payload must be a JSON object", status_code=422)
        if "task_ids" in payload:
            raise TaskError("batch_approval_forbidden", "Batch approval is forbidden; tasks must be approved individually", status_code=422)

        raw_cap = payload.get("ccu_cap")
        if raw_cap is None or isinstance(raw_cap, bool) or not isinstance(raw_cap, (int, float)):
            raise TaskError("invalid_ccu_cap", "Explicit numeric ccu_cap > 0 is required", status_code=422)
        ccu_cap = float(raw_cap)
        if math.isnan(ccu_cap) or math.isinf(ccu_cap) or ccu_cap <= 0.0:
            raise TaskError("invalid_ccu_cap", f"ccu_cap must be a finite number > 0, got: {raw_cap!r}", status_code=422)

        confirmed_over_30 = payload.get("confirmed_over_30")
        if ccu_cap > OVER_30_CCU_THRESHOLD and confirmed_over_30 is not True:
            raise TaskError(
                "over_30_confirmation_required",
                f"ccu_cap={ccu_cap} exceeds the {OVER_30_CCU_THRESHOLD} CCU guardrail; pass confirmed_over_30=True to confirm",
                status_code=422,
                detail={"ccu_cap": ccu_cap, "threshold": OVER_30_CCU_THRESHOLD},
            )

        with self._lock:
            row = self._db_get_task_raw(task_id)
            if str(row.get("status")) in ACTIVE_TASK_STATUSES:
                raise TaskError("task_running", "Task is currently running and cannot be re-approved", status_code=409)

            cfg_path = self._task_config_path(row)
            if not cfg_path.is_file():
                raise TaskError("config_missing", "Task config file not found", status_code=404)
            current_sha = compute_sha256_bytes(cfg_path.read_bytes())

            sc = self._ensure_json(row.get("self_check_json"), None)
            sc_sha = str((sc or {}).get("config_sha256") or "")
            if not row.get("self_check_passed") or not sc or not sc.get("passed") or sc_sha != current_sha:
                raise TaskError(
                    "self_check_required",
                    "Pass the 0-CCU self-check on the current config version before approving",
                    status_code=422,
                    detail={"task_id": task_id, "current_sha256": current_sha, "self_check_sha256": sc_sha},
                )

            now = self._now_iso()
            approval = {
                "valid": True,
                "consumed": False,
                "ccu_cap": round(ccu_cap, 4),
                "confirmed_over_30": bool(confirmed_over_30 is True),
                "config_sha256": current_sha,
                "approved_at": now,
                "invalid_reason": None,
            }
            updated_row = self._db_update_task(
                task_id,
                {
                    "config_sha256": current_sha,
                    "approval_json": json.dumps(approval, ensure_ascii=False),
                    "status": "approved",
                    "updated_at": now,
                },
            )
            self._db_log_event(
                "task_approved",
                f"Task {task_id} approved for execution (ccu_cap={ccu_cap})",
                {"task_id": task_id, "ccu_cap": ccu_cap, "confirmed_over_30": bool(confirmed_over_30 is True)},
            )
            res = {"task": self._serialize_task_row(updated_row), "approval": approval}
        self._notify_change(force=True)
        return res

    def revoke_approval(self, task_id: str, reason: str = "manual_revoked") -> dict[str, Any]:
        with self._lock:
            row = self._db_get_task_raw(task_id)
            if str(row.get("status")) in ACTIVE_TASK_STATUSES:
                raise TaskError("task_running", "Task is currently running; use pause or abort instead", status_code=409)
            old_app = self._ensure_json(row.get("approval_json"), None)
            now = self._now_iso()
            new_app = None
            if old_app:
                new_app = {
                    **old_app,
                    "valid": False,
                    "invalid_reason": reason,
                    "invalidated_at": now,
                }
            next_status = "pending_approval" if row.get("self_check_passed") else "draft"
            updated_row = self._db_update_task(
                task_id,
                {
                    "approval_json": json.dumps(new_app, ensure_ascii=False) if new_app else None,
                    "status": next_status,
                    "updated_at": now,
                },
            )
            self._db_log_event("task_approval_revoked", f"Revoked approval for task {task_id}: {reason}", {"task_id": task_id})
            res = {"task": self._serialize_task_row(updated_row)}
        self._notify_change(force=True)
        return res

    # ------------------------------------------------------------------
    # Drive File ID & SHA-256 Backfill into Project Config
    # ------------------------------------------------------------------
    _BACKFILL_ACTIVE_RUN_STATUSES = frozenset(
        {"starting", "running", "queued", "pausing", "preparing", "stopping"}
    )
    _BACKFILL_TERMINAL_RUN_STATUSES = frozenset(
        {"completed", "aborted", "failed", "paused", "interrupted"}
    )
    _BACKFILL_ACTIVE_RUN_PHASES = frozenset(
        {
            "starting",
            "queued",
            "bootstrap",
            "bootstrap_ready",
            "running_shots",
            "stopping",
            "preparing",
            "running",
            "starting_session",
            "bootstrapping",
            "generating",
        }
    )

    def _is_task_active_for_backfill(self, task_id: str, row: dict[str, Any]) -> bool:
        """Check whether the task is running, has an active task_run, or is queued for post-boot auto-run."""
        task_status = str(row.get("status") or "").strip().lower()
        if task_status == "running" or task_id in self._active_controls:
            return True

        runs_to_check: list[dict[str, Any]] = []
        list_runs_fn = getattr(self.db, "list_task_runs", None)
        if callable(list_runs_fn):
            runs_to_check.extend(list_runs_fn(task_id=task_id, limit=50) or [])
        active_runs_fn = getattr(self.db, "active_task_runs", None)
        if callable(active_runs_fn):
            runs_to_check.extend(
                r for r in (active_runs_fn() or []) if str(r.get("task_id") or "") == task_id
            )

        for r in runs_to_check:
            r_status = str(r.get("status") or "").strip().lower()
            r_phase = str(r.get("phase") or "").strip().lower()
            if r_status in self._BACKFILL_ACTIVE_RUN_STATUSES:
                return True
            if (
                not r.get("finished_at")
                and r_status not in self._BACKFILL_TERMINAL_RUN_STATUSES
                and r_phase in self._BACKFILL_ACTIVE_RUN_PHASES
            ):
                return True

        if task_status == "approved":
            running_pj_fn = getattr(self.db, "running_power_jobs", None)
            if callable(running_pj_fn):
                for pj in running_pj_fn() or []:
                    if pj.get("status") == "running" and pj.get("run_approved_tasks"):
                        return True
            active_pj = getattr(self.power, "_active_power_job", None)
            if (
                isinstance(active_pj, dict)
                and active_pj.get("status") == "running"
                and active_pj.get("run_approved_tasks")
            ):
                return True
        return False

    @staticmethod
    def _apply_drive_updates_to_cfg(
        cfg: dict[str, Any],
        *,
        project_drive_folder_id: str | None,
        asset_updates: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Apply verified Drive project folder ID and asset IDs/SHA-256 hashes onto a config copy (dry-run)."""
        new_cfg = copy.deepcopy(cfg)
        clean_folder_id = str(project_drive_folder_id or "").strip()
        if clean_folder_id and not is_placeholder_value(clean_folder_id):
            new_cfg["project_drive_folder_id"] = clean_folder_id

        input_assets = new_cfg.get("input_assets")
        if not isinstance(input_assets, dict) or not asset_updates:
            return new_cfg

        images_map = input_assets.get("images") if isinstance(input_assets.get("images"), dict) else {}
        voices_map = input_assets.get("voice_seeds") if isinstance(input_assets.get("voice_seeds"), dict) else {}

        for upd in asset_updates:
            cat = str(upd.get("category") or "").strip().lower()
            if cat in ("raw_original", "precheck", "shot_raw", "preview", "delivery_9x16", "contact_sheet", "package_zip"):
                continue
            drive_file_id = str(upd.get("drive_file_id") or "").strip()
            sha_val = str(upd.get("sha256") or upd.get("local_sha256") or "").strip()
            role_key = str(upd.get("role_key") or "").strip()
            filename = str(upd.get("filename") or "").strip()

            if cat in ("portrait", "scene", "image", "images"):
                target_maps = [images_map]
            elif cat in ("voice", "voice_seed", "voice_seeds"):
                target_maps = [voices_map]
            else:
                target_maps = [images_map, voices_map]

            matched_entries: list[dict[str, Any]] = []
            if role_key:
                for tmap in target_maps:
                    cand = tmap.get(role_key)
                    if isinstance(cand, dict):
                        cand_fn = str(cand.get("filename") or "").strip()
                        if not filename or cand_fn == filename:
                            matched_entries.append(cand)
            if not matched_entries and filename:
                for tmap in target_maps:
                    for cand in tmap.values():
                        if isinstance(cand, dict) and str(cand.get("filename") or "").strip() == filename:
                            matched_entries.append(cand)

            for entry in matched_entries:
                entry["drive_file_id"] = drive_file_id
                if sha_val and not is_placeholder_value(sha_val):
                    entry["sha256"] = sha_val

        return new_cfg

    def backfill_drive_to_config(
        self,
        task_id: str,
        *,
        project_drive_folder_id: str | None = None,
        asset_updates: list[dict[str, Any]] | None = None,
        confirm_invalidate_approval: bool = False,
    ) -> dict[str, Any]:
        """Atomically backfill verified Drive file IDs and SHA-256 hashes into project_config.json with state locking."""
        valid_updates: list[dict[str, Any]] = []
        for item in asset_updates or []:
            if not isinstance(item, dict):
                continue
            algo = str(item.get("checksum_algo") or "").strip().lower()
            fid = str(item.get("drive_file_id") or "").strip()
            if algo == "unverified" or not fid or is_placeholder_value(fid):
                continue
            valid_updates.append(item)

        clean_folder_id = str(project_drive_folder_id or "").strip()
        has_valid_folder = bool(clean_folder_id and not is_placeholder_value(clean_folder_id))

        with self._lock:
            row = self._db_get_task_raw(task_id)
            if self._is_task_active_for_backfill(task_id, row):
                return {
                    "written": False,
                    "status": "skipped_active",
                    "message": "Task is running, queued, or booting; skipped config backfill (asset records preserved)",
                }

            if not has_valid_folder and not valid_updates:
                return {
                    "written": False,
                    "status": "unchanged",
                    "message": "No verified Drive file IDs or project folder ID available to backfill",
                }

            cfg_path = self._task_config_path(row)
            if not cfg_path.is_file():
                raise TaskError("config_missing", f"Task config file not found: {cfg_path}", status_code=404)
            cfg = load_json_utf8(cfg_path)
            new_cfg = self._apply_drive_updates_to_cfg(
                cfg,
                project_drive_folder_id=clean_folder_id if has_valid_folder else None,
                asset_updates=valid_updates,
            )
            if new_cfg == cfg:
                return {
                    "written": False,
                    "status": "unchanged",
                    "message": "Config file is already up to date; no backfill needed",
                }

            task_status = str(row.get("status") or "").strip().lower()
            approval = self._ensure_json(row.get("approval_json"), None)
            current_sha = compute_sha256_bytes(cfg_path.read_bytes())
            app_sha = str((approval or {}).get("config_sha256") or "")
            is_approved_valid = (
                task_status == "approved"
                and isinstance(approval, dict)
                and bool(approval.get("valid"))
                and not bool(approval.get("consumed"))
                and (not app_sha or app_sha == current_sha)
            )

            if is_approved_valid and not confirm_invalidate_approval:
                return {
                    "written": False,
                    "status": "requires_confirm",
                    "requires_confirmation": True,
                    "message": "Backfill will invalidate approval; you will need to re-run self-check and re-approve",
                }

            _, new_sha256 = save_json_utf8_no_bom(cfg_path, new_cfg)
            now = self._now_iso()

            if is_approved_valid and confirm_invalidate_approval:
                reason_msg = "Config modified by Drive file ID backfill; please re-run self-check and approve"
                new_approval = {
                    **approval,
                    "valid": False,
                    "invalid_reason": reason_msg,
                    "invalidated_at": now,
                }
                self._db_update_task(
                    task_id,
                    {
                        "config_sha256": new_sha256,
                        "status": "pending_approval",
                        "approval_json": json.dumps(new_approval, ensure_ascii=False),
                        "updated_at": now,
                    },
                )
                self._db_log_event(
                    "task_drive_backfill_invalidated",
                    f"Task {task_id} backfilled Drive IDs; previous approval invalidated (re-run self-check and approve)",
                    {"task_id": task_id, "config_sha256": new_sha256},
                )
                res: dict[str, Any] = {
                    "written": True,
                    "status": "written_approval_invalidated",
                    "config_sha256": new_sha256,
                    "message": reason_msg,
                }
            else:
                needs_recheck = task_status == "pending_approval" or bool(row.get("self_check_passed"))
                self._db_update_task(
                    task_id,
                    {
                        "config_sha256": new_sha256,
                        "updated_at": now,
                    },
                )
                msg = (
                    "Atomically backfilled Drive file IDs into project config; config hash updated - re-run self-check before approving"
                    if needs_recheck
                    else "Atomically backfilled Drive file IDs into project config"
                )
                self._db_log_event(
                    "task_drive_backfill",
                    f"Task {task_id}: {msg}",
                    {"task_id": task_id, "config_sha256": new_sha256, "recheck_required": needs_recheck},
                )
                res = {
                    "written": True,
                    "status": "written",
                    "config_sha256": new_sha256,
                    "recheck_required": needs_recheck,
                    "message": msg,
                }

        self._notify_change(force=True)
        return res

    # ------------------------------------------------------------------
    # Scan outputs/ and resume remaining shots on paused/interrupted task
    # ------------------------------------------------------------------
    def _scan_completed_qualified_shots(
        self,
        task_id: str,
        row: dict[str, Any],
        cfg: dict[str, Any],
    ) -> list[str]:
        """Scan outputs/ (and mock history) to identify shot IDs with valid 9:16 clips already generated."""
        all_ids = [str(s.get("shot_id") or "") for s in (cfg.get("shots") or []) if s.get("shot_id")]
        all_id_set = set(all_ids)
        outputs_dir = self._task_dir(task_id) / "outputs"
        passed_set: set[str] = set()
        explicit_failed: set[str] = set()
        found_any_mp4 = False

        if outputs_dir.is_dir():
            for sum_p in sorted(outputs_dir.rglob("qc_and_preview_summary.json"), key=lambda p: p.stat().st_mtime):
                try:
                    sdata = json.loads(sum_p.read_text(encoding="utf-8-sig"))
                except Exception:
                    continue
                for rep in sdata.get("qc_reports") or []:
                    if not isinstance(rep, dict):
                        continue
                    sid = str(rep.get("shot_id") or "").strip()
                    if sid not in all_id_set:
                        continue
                    clip = rep.get("mp4_9x16") or rep.get("clip") or rep.get("video_path")
                    clip_ok = False
                    if clip:
                        cp = Path(str(clip))
                        if not cp.is_absolute():
                            for cand in (sum_p.parent / cp, outputs_dir / cp, self._task_dir(task_id) / cp):
                                if cand.is_file() and cand.stat().st_size > 0:
                                    clip_ok = True
                                    break
                        elif cp.is_file() and cp.stat().st_size > 0:
                            clip_ok = True
                    if rep.get("passed") and (clip_ok or not clip):
                        passed_set.add(sid)
                        explicit_failed.discard(sid)
                    elif rep.get("passed") is False:
                        explicit_failed.add(sid)

            for mp4 in outputs_dir.rglob("*_9x16*.mp4"):
                if not mp4.is_file() or mp4.stat().st_size <= 0:
                    continue
                if "preview" in mp4.name.lower():
                    continue
                found_any_mp4 = True
                sid_hit: str | None = None
                for meta_p in mp4.parent.glob("*_meta.json"):
                    try:
                        mobj = json.loads(meta_p.read_text(encoding="utf-8-sig"))
                        msid = str(mobj.get("shot_id") or "").strip()
                        if msid in all_id_set:
                            sid_hit = msid
                            break
                    except Exception:
                        pass
                if not sid_hit:
                    parent_name = mp4.parent.name
                    stem_name = mp4.stem
                    for cand_sid in sorted(all_ids, key=len, reverse=True):
                        if (
                            parent_name == cand_sid
                            or parent_name.startswith(f"{cand_sid}_")
                            or stem_name.startswith(f"{cand_sid}_")
                        ):
                            sid_hit = cand_sid
                            break
                if sid_hit and sid_hit not in explicit_failed:
                    passed_set.add(sid_hit)

        last_run = self._get_latest_run_for_task(task_id)
        if not found_any_mp4 and last_run and str(last_run.get("mode") or "") == "mock":
            for sid in self._ensure_json(last_run.get("completed_shots_json"), []) or []:
                s = str(sid).strip()
                if s in all_id_set:
                    passed_set.add(s)
            for sid in self._ensure_json(row.get("completed_shots_json"), []) or []:
                s = str(sid).strip()
                if s in all_id_set:
                    passed_set.add(s)

        return [sid for sid in all_ids if sid in passed_set]

    def prepare_resume_remaining_shots(self, task_id: str) -> dict[str, Any]:
        """Filter out already-completed shots on a paused/interrupted task, update shots_selection to remaining shots, and clear old self-check/approval."""
        with self._lock:
            row = self._db_get_task_raw(task_id)
            cur_status = str(row.get("status") or "")
            if cur_status in ACTIVE_TASK_STATUSES:
                raise TaskError("task_running", "Task is running; pause or wait for interruption before resuming remaining shots", status_code=409)
            if cur_status not in ("paused", "interrupted"):
                raise TaskError(
                    "invalid_task_status_for_resume",
                    f"Resuming remaining shots requires paused or interrupted status; current status: {cur_status}",
                    status_code=422,
                )

            cfg_path = self._task_config_path(row)
            if not cfg_path.is_file():
                raise TaskError("config_missing", "Task config file not found", status_code=404)
            cfg = load_json_utf8(cfg_path)
            all_ids = [str(s.get("shot_id") or "") for s in (cfg.get("shots") or []) if s.get("shot_id")]
            target_ids = parse_shots_selection(str(row.get("shots_selection") or "ALL"), all_ids)
            completed_ordered = self._scan_completed_qualified_shots(task_id, row, cfg)
            completed_set = set(completed_ordered)
            remaining_ids = [sid for sid in target_ids if sid not in completed_set]
            if not remaining_ids:
                raise TaskError(
                    "no_remaining_shots",
                    "All selected shots already have valid clips in outputs/; no resume needed - proceed to review and delivery",
                    status_code=422,
                    detail={"completed_shots": completed_ordered},
                )

            new_selection = ",".join(remaining_ids)
            old_approval = self._ensure_json(row.get("approval_json"), None)
            new_approval = None
            if old_approval:
                new_approval = {
                    **old_approval,
                    "valid": False,
                    "invalid_reason": "resumed_remaining_shots",
                    "invalidated_at": self._now_iso(),
                }
            now = self._now_iso()
            updated_row = self._db_update_task(
                task_id,
                {
                    "shots_selection": new_selection,
                    "completed_shots_json": json.dumps(completed_ordered, ensure_ascii=False),
                    "self_check_passed": 0,
                    "self_check_at": None,
                    "self_check_json": None,
                    "approval_json": json.dumps(new_approval, ensure_ascii=False) if new_approval else None,
                    "status": "draft",
                    "updated_at": now,
                },
            )
            self._db_log_event(
                "task_resume_remaining_prepared",
                f"Task {task_id} filtered remaining shots [{new_selection}] (completed: {completed_ordered}); cleared old self-check and approval",
                {
                    "task_id": task_id,
                    "completed_shots": completed_ordered,
                    "remaining_shots": remaining_ids,
                },
            )
            task_info = self._serialize_task_row(updated_row, cfg)

        self._notify_change(force=True)
        return {
            "ok": True,
            "task": task_info,
            "completed_shots": completed_ordered,
            "remaining_shots": remaining_ids,
            "shots_selection": new_selection,
            "message": "Updated task with remaining shots and cleared previous self-check/approval; re-run 0-CCU self-check and approve to continue",
            "redirect_url": f"/tasks/{task_id}",
        }

    # ------------------------------------------------------------------
    # Run, Live Progress, Pause-After-Shot, Abort
    # ------------------------------------------------------------------
    def _check_no_conflicting_runs_or_sessions(
        self,
        task_id: str,
        mode: str,
        *,
        required_minutes: float | None = None,
        takeover_override: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Check concurrency locks and active remote session conflicts; return takeover G4 session info or None."""
        all_rows = self._db_list_tasks_raw()
        for r in all_rows:
            if str(r.get("status")) == "running":
                raise TaskError(
                    "another_task_running",
                    f"Another task is already running: {r.get('id')} ({r.get('title')}); concurrent runs are forbidden",
                    status_code=409,
                    detail={"running_task_id": r.get("id")},
                )
        if self._active_controls:
            active_ids = list(self._active_controls.keys())
            raise TaskError(
                "another_task_running",
                f"Active run control handles still present: {active_ids}",
                status_code=409,
            )
        if callable(self._external_gpu_busy_checker):
            busy_ext = self._external_gpu_busy_checker()
            if isinstance(busy_ext, dict) and busy_ext.get("busy"):
                raise TaskError(
                    "another_task_running",
                    str(busy_ext.get("message") or f"Image batch {busy_ext.get('batch_id')} is currently running; concurrent GPU runs are forbidden"),
                    status_code=409,
                    detail=busy_ext,
                )

        takeover_info = self._get_active_takeover_info()
        if takeover_info is None and takeover_override and takeover_override.get("session_name"):
            # Populate full managed session metadata from DB during immediate post-boot callback
            sname = str(takeover_override["session_name"])
            ms = self.power.db.get_managed_session(sname) if (self.power is not None and hasattr(self.power, "db")) else None
            if ms and str(ms.get("status") or "") == "running":
                deadline_at = ms.get("deadline_at") or takeover_override.get("keep_alive_until")
                rem_min = self._remaining_minutes_until(deadline_at)
                takeover_info = {
                    "takeover_active": True,
                    "session_name": sname,
                    "accelerator": str(ms.get("accelerator") or "G4").upper(),
                    "watchdog": bool(ms.get("watchdog")),
                    "keep_alive_until": deadline_at,
                    "auto_stop_at": deadline_at,
                    "sessions_config_path": ms.get("sessions_config_path") or takeover_override.get("sessions_config_path"),
                    "remaining_minutes": rem_min,
                }

        if takeover_info is not None:
            sname = str(takeover_info.get("session_name") or "").strip()
            # Ensure no other active or stopping managed session exists besides this takeover G4
            if self.power is not None and hasattr(self.power, "db"):
                others = [
                    m for m in self.power.db.active_managed_sessions()
                    if str(m.get("session_name") or "") != sname
                ]
                if others:
                    raise TaskError(
                        "active_colab_session_conflict",
                        f"Other active managed sessions detected ({[m.get('session_name') for m in others]}); cannot safely take over",
                        status_code=409,
                    )

            acc = str(takeover_info.get("accelerator") or "").strip().upper()
            if acc != "G4":
                raise TaskError(
                    "takeover_requires_g4",
                    f"Managed session [{sname}] has accelerator {acc or 'unknown'}; takeover requires a G4 machine",
                    status_code=422,
                )

            if mode == "real" and self.colab_adapter is not None:
                try:
                    live_list = self.colab_adapter.sessions()
                except Exception:
                    live_list = None
                if live_list is not None and not any(getattr(s, "name", None) == sname for s in live_list):
                    raise TaskError(
                        "takeover_session_offline",
                        f"Managed session [{sname}] is not present in remote colab sessions; cannot take over",
                        status_code=409,
                    )

            if not takeover_info.get("watchdog"):
                raise TaskError(
                    "takeover_watchdog_required",
                    f"Managed session [{sname}] was booted without watchdog auto-stop (watchdog=false); takeover blocked",
                    status_code=422,
                )

            req_min = float(required_minutes or 0.0)
            rem_min = self._remaining_minutes_until(takeover_info.get("keep_alive_until"))
            if rem_min is None or rem_min < req_min:
                rem_show = 0.0 if rem_min is None else round(rem_min, 1)
                raise TaskError(
                    "takeover_insufficient_remaining_time",
                    f"Machine [{sname}] has only {rem_show} min remaining, below required {round(req_min, 1)} min; stop and reboot or lower max_minutes",
                    status_code=422,
                    detail={"session_name": sname, "remaining_minutes": rem_min, "required_minutes": req_min},
                )
            return takeover_info

        if mode == "real" and self.power is not None:
            has_active_fn = getattr(self.power, "has_active_sessions", None)
            if callable(has_active_fn) and has_active_fn():
                raise TaskError(
                    "active_colab_session_conflict",
                    "Active or unverified Colab session already exists; opening a second machine is forbidden",
                    status_code=409,
                )
        return None

    def _launch_run_locked(
        self,
        task_id: str,
        run_mode: str,
        *,
        shots_override: str | None = None,
        max_minutes_override: float | None = None,
        reroll_id: str | None = None,
        takeover_override: dict[str, Any] | None = None,
        prev_task_status: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], threading.Thread]:
        """Under lock, validate preconditions, consume approval, record run row, and launch worker thread (shared by start_run and reroll)."""
        row = self._db_get_task_raw(task_id)
        cfg_path = self._task_config_path(row)
        if not cfg_path.is_file():
            raise TaskError("config_missing", "Task config file not found", status_code=404)
        cfg = load_json_utf8(cfg_path)
        current_sha = compute_sha256_bytes(cfg_path.read_bytes())

        eff_max_min = float(max_minutes_override if max_minutes_override is not None else (row.get("max_minutes") or 120))
        shots_arg_pre = str(shots_override or row.get("shots_selection") or "ALL")
        # Default task limits (90/120m): on warm-machine takeover, adaptively validate against estimated duration and clamp cap without invalidating approval;
        # if the user set an explicit non-default max_minutes budget, enforce that explicit lower bound strictly.
        use_adaptive_takeover = max_minutes_override is None and eff_max_min in (90.0, 120.0)
        if use_adaptive_takeover:
            est_takeover_pre = estimate_task_resources(
                cfg,
                str(row.get("profile") or "speed"),
                shots_arg_pre,
                takeover=True,
            )
            req_takeover_min = max(8.0, round(float(est_takeover_pre["est_minutes"]) * 1.2 + 3.0, 1))
        else:
            req_takeover_min = eff_max_min
        takeover_info = self._check_no_conflicting_runs_or_sessions(
            task_id,
            run_mode,
            required_minutes=req_takeover_min,
            takeover_override=takeover_override,
        )
        if takeover_info is not None and use_adaptive_takeover:
            rem_min = self._remaining_minutes_until(takeover_info.get("keep_alive_until"))
            if rem_min is not None:
                eff_max_min = round(min(eff_max_min, float(rem_min)), 1)

        approval = self._ensure_json(row.get("approval_json"), None)
        if not approval or not approval.get("valid"):
            reason = (approval or {}).get("invalid_reason") or "not approved"
            raise TaskError(
                "approval_required",
                f"Task does not have a valid approval ({reason})",
                status_code=422,
            )
        if approval.get("consumed"):
            raise TaskError(
                "approval_already_consumed",
                "This approval token has already been consumed; re-run self-check and approve again to rerun",
                status_code=409,
            )
        if str(approval.get("config_sha256") or "") != current_sha:
            raise TaskError(
                "approval_config_mismatch",
                "Config file was modified; previous approval is invalid - re-run self-check and approve again",
                status_code=422,
            )

        shots = cfg.get("shots") or []
        all_ids = [str(s.get("shot_id") or "") for s in shots if s.get("shot_id")]
        shots_arg = str(shots_override or row.get("shots_selection") or "ALL")
        selected_ids = parse_shots_selection(shots_arg, all_ids)
        selected_shots = [s for s in shots if str(s.get("shot_id") or "") in set(selected_ids)]
        assets_dir = self._task_assets_dir(row)

        if run_mode == "real":
            assets_info = inspect_config_assets(cfg, assets_dir, selected_shots=selected_shots)
            if assets_info["missing_for_real_run"]:
                raise TaskError(
                    "missing_local_assets",
                    "Real GPU run requires all local reference images and non-self-anchored voice seeds: "
                    + ", ".join(assets_info["missing_for_real_run"]),
                    status_code=422,
                    detail={"missing": assets_info["missing_for_real_run"]},
                )

        is_takeover = takeover_info is not None
        pre_balance_ccu: float | None = None
        if run_mode == "real":
            adapter_for_usage = self.colab_adapter
            if is_takeover and isinstance(self.colab_adapter, RealColab) and takeover_info.get("sessions_config_path"):
                tcfg = str(takeover_info["sessions_config_path"])
                if os.path.abspath(self.colab_adapter.config_path) != os.path.abspath(tcfg):
                    adapter_for_usage = RealColab(
                        exe=self.colab_adapter.exe,
                        config_path=tcfg,
                        timeout_sec=self.colab_adapter.timeout_sec,
                        runner=self.colab_adapter._runner,
                        cfg=self.panel_config,
                    )
            if adapter_for_usage is not None:
                try:
                    usage = adapter_for_usage.usage()
                    raw_bal = getattr(usage, "balance_ccu", None)
                    if raw_bal is None:
                        raw_bal = getattr(usage, "remaining_ccu", None)
                    if raw_bal is not None:
                        pre_balance_ccu = float(raw_bal)
                except Exception:
                    pre_balance_ccu = None

        run_id = f"run_{uuid.uuid4().hex[:10]}"
        now = self._now_iso()
        if is_takeover:
            sess_name = str(takeover_info["session_name"])
            sessions_cfg_path = str(
                takeover_info.get("sessions_config_path")
                or getattr(getattr(self.power, "panel", None), "colab_config", None)
                or (self.data_dir / "colab_sessions.json")
            )
            keep_alive_until = takeover_info.get("keep_alive_until")
        else:
            sess_name = f"h3-{task_id[-6:]}-{run_id[-4:]}"
            sessions_cfg_path = str(self._task_dir(task_id) / "colab_sessions.json")
            keep_alive_until = None

        est_info = estimate_task_resources(
            cfg,
            str(row.get("profile") or "speed"),
            shots_arg,
            takeover=is_takeover,
            shot_ids=selected_ids,
        )

        consumed_approval = {
            **approval,
            "consumed": True,
            "consumed_at": now,
            "consumed_by_run_id": run_id,
        }
        log_dir = self._task_dir(task_id) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{run_id}.log"

        run_row = self._db_create_run(
            {
                "id": run_id,
                "task_id": task_id,
                "mode": run_mode,
                "status": "starting",
                "phase": "starting",
                "session_name": sess_name,
                "sessions_config_path": sessions_cfg_path,
                "ccu_cap": float(approval["ccu_cap"]),
                "max_minutes": eff_max_min,
                "pre_balance_ccu": pre_balance_ccu,
                "est_used_ccu": float(est_info["est_ccu"]),
                "actual_ccu_is_estimate": 1 if is_takeover else 0,
                "is_takeover": 1 if is_takeover else 0,
                "shot_reroll_id": reroll_id,
                "shots_requested_json": json.dumps(selected_ids, ensure_ascii=False),
                "completed_shots_json": json.dumps([], ensure_ascii=False),
                "current_shot_id": selected_ids[0] if selected_ids else None,
                "qc_summary_json": json.dumps({}, ensure_ascii=False),
                "output_dir": str(self._task_dir(task_id) / "outputs"),
                "log_path": str(log_path),
                "log_tail_json": json.dumps([], ensure_ascii=False),
                "started_at": now,
            }
        )

        self._db_update_task(
            task_id,
            {
                "status": "running",
                "approval_json": json.dumps(consumed_approval, ensure_ascii=False),
                "last_run_id": run_id,
                "updated_at": now,
            },
        )

        ctrl: dict[str, Any] = {
            "task_id": task_id,
            "run_id": run_id,
            "mode": run_mode,
            "ccu_cap": float(approval["ccu_cap"]),
            "max_minutes": eff_max_min,
            "project_title": str(row.get("title") or task_id),
            "started_at": now,
            "start_monotonic": time.monotonic(),
            "session_name": sess_name,
            "sessions_config_path": sessions_cfg_path,
            "is_takeover": is_takeover,
            "keep_alive_until": keep_alive_until,
            "shots_arg": shots_arg,
            "shot_reroll_id": reroll_id,
            "prev_task_status": prev_task_status or str(row.get("status") or ""),
            "pause_after_shot": False,
            "abort_requested": False,
            "stop_machine_on_finish": False,
            "stop_machine_reason": None,
            "takeover_actual_ccu": None,
            "abort_event": threading.Event(),
            "pause_event": threading.Event(),
            "proc": None,
            "state": {
                "phase": "starting",
                "current_shot": selected_ids[0] if selected_ids else None,
                "completed_shots": [],
                "qc_reports": {},
                "session_name": sess_name,
                "takeover_usage": None,
            },
            "selected_ids": selected_ids,
            "log_path": log_path,
            "pre_balance_ccu": pre_balance_ccu,
        }
        self._active_controls[task_id] = ctrl

        if not is_takeover and run_mode == "real" and self.power is not None:
            reg_fn = getattr(self.power, "register_task_session", None)
            if callable(reg_fn):
                reg_fn(
                    session_name=sess_name,
                    accelerator="G4",
                    max_minutes=eff_max_min,
                    sessions_config_path=sessions_cfg_path,
                    pre_balance_ccu=pre_balance_ccu,
                    project_title=str(row.get("title") or task_id),
                    started_at=now,
                )

        mode_tag = f"takeover={sess_name}" if is_takeover else f"standalone={sess_name}"
        self._db_log_event(
            "task_run_started",
            f"Task {task_id} started ({run_id}, mode={run_mode}, {mode_tag})",
            {
                "task_id": task_id,
                "run_id": run_id,
                "session_name": sess_name,
                "is_takeover": is_takeover,
                "shot_reroll_id": reroll_id,
            },
        )

        t = threading.Thread(
            target=self._run_worker_entry,
            args=(task_id, row, cfg, ctrl),
            name=f"task-run-{run_id}",
            daemon=True,
        )
        self._run_threads[task_id] = t
        t.start()
        return row, cfg, run_row, t

    def start_run(
        self,
        task_id: str,
        *,
        wait: bool = False,
        mode: str | None = None,
        takeover_session: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        run_mode = (mode or self.runner_mode or "real").strip().lower()
        if run_mode not in ("mock", "real"):
            raise TaskError("invalid_run_mode", f"Invalid run mode: {run_mode}", status_code=422)

        if not self._active_run_lock.acquire(blocking=False):
            raise TaskError("run_start_busy", "Another task launch is in progress; please wait", status_code=409)

        try:
            with self._lock:
                _row, cfg, run_row, t = self._launch_run_locked(
                    task_id,
                    run_mode,
                    takeover_override=takeover_session,
                )
        finally:
            self._active_run_lock.release()

        if wait:
            t.join()
            return self.get_task_detail(task_id)
        self._notify_change(force=True)
        task_row = self._db_get_task_raw(task_id)
        latest_run = self._get_latest_run_for_task(task_id) or run_row
        return {
            "task": self._serialize_task_row(task_row, cfg),
            "run": self._serialize_run_row(latest_run, cfg=cfg, task_row=task_row),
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
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Single-shot rerun launcher (called by qc.py): enforces 0-CCU self-check + cap approval & consumption, with takeover support."""
        run_mode = (mode or self.runner_mode or "real").strip().lower()
        if run_mode not in ("mock", "real"):
            raise TaskError("invalid_run_mode", f"Invalid run mode: {run_mode}", status_code=422)

        prev_row = self._db_get_task_raw(task_id)
        prev_status = str(prev_row.get("status") or "")
        if prev_status in ACTIVE_TASK_STATUSES:
            raise TaskError("another_task_running", f"Task {task_id} is currently running", status_code=409)

        cfg_p = Path(config_path) if config_path else self._task_config_path(prev_row)
        if not cfg_p.is_file():
            raise TaskError("config_missing", f"Task config file not found: {cfg_p}", status_code=404)
        cfg = load_json_utf8(cfg_p)
        target_shot = next(
            (s for s in (cfg.get("shots") or []) if isinstance(s, dict) and str(s.get("shot_id") or "") == str(shot_id)),
            None,
        )
        if target_shot is None:
            raise TaskError("shot_not_found", f"Shot {shot_id} not found in task {task_id}", status_code=404)

        if new_seed is not None:
            target_shot["seeds"] = [int(new_seed)]
            _, new_sha = save_json_utf8_no_bom(cfg_p, cfg)
            self._db_update_task(task_id, {"config_sha256": new_sha, "updated_at": self._now_iso()})

        est_single = self.estimate_single_shot(task_id, shot_id)
        reroll_max_min = max(15.0, min(float(prev_row.get("max_minutes") or 120), round(est_single["est_minutes"] * 3.0 + 5.0, 1)))

        # Check concurrency/takeover eligibility for the single shot first, then run 0-CCU self-check and cap approval before mutating state
        with self._lock:
            self._check_no_conflicting_runs_or_sessions(
                task_id,
                run_mode,
                required_minutes=reroll_max_min,
            )

        try:
            sc_res = self.run_self_check(task_id, shots_override=str(shot_id))
            if not (sc_res.get("self_check") or {}).get("passed"):
                raise TaskError(
                    "self_check_failed",
                    f"Single-shot {shot_id} failed 0-CCU self-check; rerun blocked",
                    status_code=422,
                    detail={"self_check": sc_res.get("self_check")},
                )
            self.approve_task(
                task_id,
                {"ccu_cap": float(ccu_cap), "confirmed_over_30": bool(confirmed_over_30)},
            )
        except TaskError:
            if prev_status == "completed":
                self._db_update_task(task_id, {"status": "completed", "updated_at": self._now_iso()})
            raise

        if not self._active_run_lock.acquire(blocking=False):
            if prev_status == "completed":
                self._db_update_task(task_id, {"status": "completed", "updated_at": self._now_iso()})
            raise TaskError("run_start_busy", "Another task launch is in progress; please wait", status_code=409)

        try:
            with self._lock:
                _row, cfg_latest, run_row, t = self._launch_run_locked(
                    task_id,
                    run_mode,
                    shots_override=str(shot_id),
                    max_minutes_override=reroll_max_min,
                    reroll_id=reroll_id,
                    prev_task_status=prev_status,
                )
        except Exception:
            if prev_status == "completed":
                self._db_update_task(task_id, {"status": "completed", "updated_at": self._now_iso()})
            raise
        finally:
            self._active_run_lock.release()

        upd_rr = getattr(self.db, "update_shot_reroll", None)
        reroll_row = None
        if reroll_id and callable(upd_rr):
            reroll_row = upd_rr(reroll_id, run_id=run_row["id"], status="running")

        if wait:
            t.join()
            detail = self.get_task_detail(task_id)
            if reroll_id and callable(getattr(self.db, "get_shot_reroll", None)):
                reroll_row = self.db.get_shot_reroll(reroll_id)
            return {"ok": True, **detail, "reroll": reroll_row}

        self._notify_change(force=True)
        task_row = self._db_get_task_raw(task_id)
        latest_run = self._get_latest_run_for_task(task_id) or run_row
        return {
            "ok": True,
            "task": self._serialize_task_row(task_row, cfg_latest),
            "run": self._serialize_run_row(latest_run, cfg=cfg_latest, task_row=task_row),
            "reroll": reroll_row,
        }

    def pause_after_shot(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._db_get_task_raw(task_id)
            ctrl = self._active_controls.get(task_id)
            if str(row.get("status")) != "running" or not ctrl:
                raise TaskError("task_not_running", "Task is not running; cannot set pause-after-shot", status_code=409)
            ctrl["pause_after_shot"] = True
            ctrl["pause_event"].set()
            updated_run = self._db_update_run(
                ctrl["run_id"],
                {"pause_after_shot": 1},
            )
            self._db_log_event(
                "task_pause_requested",
                f"Task {task_id} marked to pause safely after current shot",
                {"task_id": task_id, "run_id": ctrl["run_id"]},
            )
            latest_row = self._db_get_task_raw(task_id)
            res = {
                "ok": True,
                "task_id": task_id,
                "run_id": ctrl["run_id"],
                "pause_after_shot": True,
                "task": self._serialize_task_row(latest_row),
                "run": self._serialize_run_row(updated_run, task_row=latest_row),
            }
        self._notify_change(force=True)
        return res

    def abort_run(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._db_get_task_raw(task_id)
            ctrl = self._active_controls.get(task_id)
            if str(row.get("status")) != "running" or not ctrl:
                raise TaskError("task_not_running", "Task is not running; cannot abort", status_code=409)
            ctrl["abort_requested"] = True
            if ctrl.get("is_takeover"):
                ctrl["stop_machine_on_finish"] = True
                ctrl["stop_machine_reason"] = "task_aborted"
            if self._auto_queue_session == ctrl.get("session_name"):
                self._auto_queue_session = None
            ctrl["abort_event"].set()
            proc = ctrl.get("proc")
            sess_name = ctrl.get("session_name")
            mode = ctrl.get("mode")
            updated_run = self._db_update_run(ctrl["run_id"], {"abort_requested": 1})

        if mode == "real":
            self._send_remote_interrupt_best_effort(ctrl)
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

        self._db_log_event(
            "task_abort_requested",
            f"Task {task_id} received immediate abort command",
            {"task_id": task_id, "run_id": ctrl["run_id"], "session_name": sess_name},
        )
        latest_row = self._db_get_task_raw(task_id)
        res = {
            "ok": True,
            "task_id": task_id,
            "run_id": ctrl["run_id"],
            "abort_requested": True,
            "task": self._serialize_task_row(latest_row),
            "run": self._serialize_run_row(updated_run, task_row=latest_row),
        }
        self._notify_change(force=True)
        return res

    def _send_remote_interrupt_best_effort(self, ctrl: dict[str, Any]) -> None:
        if self.colab_adapter is None:
            return
        sess = str(ctrl.get("session_name") or "")
        if not sess:
            return
        log_path = Path(ctrl["log_path"])
        stop_py = log_path.parent / f"interrupt_{ctrl['run_id']}.py"
        stop_py.write_text(
            "import os, signal, urllib.request\n"
            "try:\n"
            "    req = urllib.request.Request('http://127.0.0.1:8188/interrupt', data=b'{}', method='POST')\n"
            "    urllib.request.urlopen(req, timeout=5)\n"
            "except Exception:\n"
            "    pass\n"
            "for pf in ('/tmp/h3_runner_bg.pid', '/tmp/h3_runner.pid', '/tmp/h3_bootstrap.pid'):\n"
            "    if os.path.isfile(pf):\n"
            "        try:\n"
            "            pid = int(open(pf).read().strip())\n"
            "            os.kill(pid, signal.SIGTERM)\n"
            "        except Exception:\n"
            "            pass\n",
            encoding="utf-8",
        )
        adapter = self.colab_adapter
        task_cfg = str(ctrl.get("sessions_config_path") or "")
        if isinstance(adapter, RealColab) and task_cfg and os.path.abspath(adapter.config_path) != os.path.abspath(task_cfg):
            adapter = RealColab(
                exe=adapter.exe,
                config_path=task_cfg,
                timeout_sec=adapter.timeout_sec,
                runner=adapter._runner,
                cfg=self.panel_config,
            )
        try:
            adapter.exec_file(sess, str(stop_py), remote_timeout_sec=30, timeout_sec=45)
        except Exception:
            pass

    def _compute_takeover_actual_ccu(self, ctrl: dict[str, Any]) -> float:
        """Compute estimated CCU for a takeover task run (prefer TAKEOVER_USAGE.delta_est, then balance delta, then wall-time estimate)."""
        state = ctrl.get("state") or {}
        tu = state.get("takeover_usage") if isinstance(state, dict) else None
        if isinstance(tu, dict) and tu.get("delta_est") is not None:
            try:
                return round(max(0.0, float(tu["delta_est"])), 4)
            except (TypeError, ValueError):
                pass

        pre_bal = ctrl.get("pre_balance_ccu")
        if ctrl.get("mode") == "real" and pre_bal is not None and self.colab_adapter is not None:
            try:
                adapter = self.colab_adapter
                tcfg = str(ctrl.get("sessions_config_path") or "")
                if isinstance(adapter, RealColab) and tcfg and os.path.abspath(adapter.config_path) != os.path.abspath(tcfg):
                    adapter = RealColab(
                        exe=adapter.exe,
                        config_path=tcfg,
                        timeout_sec=adapter.timeout_sec,
                        runner=adapter._runner,
                        cfg=self.panel_config,
                    )
                usage = adapter.usage()
                post_bal = getattr(usage, "balance_ccu", None)
                if post_bal is None:
                    post_bal = getattr(usage, "remaining_ccu", None)
                if post_bal is not None:
                    return round(max(0.0, float(pre_bal) - float(post_bal)), 4)
            except Exception:
                pass

        if isinstance(tu, dict) and tu.get("wall_est_ccu") is not None:
            try:
                return round(max(0.0, float(tu["wall_est_ccu"])), 4)
            except (TypeError, ValueError):
                pass

        elapsed_sec = max(0.0, time.monotonic() - float(ctrl.get("start_monotonic") or time.monotonic()))
        return round(max(0.0, (elapsed_sec / 3600.0) * DEFAULT_G4_RATE_PER_HOUR), 4)

    def _stop_managed_session_via_power(
        self,
        task_id: str,
        ctrl: dict[str, Any],
        reason: str,
    ) -> int | None:
        if self.power is None:
            return None
        sess_name = str(ctrl.get("session_name") or "")
        project_title = str(ctrl.get("project_title") or task_id)
        stop_fn = getattr(self.power, "stop_session", None)
        if not callable(stop_fn):
            return None
        try:
            job_res = self._run_power_coro_sync(
                lambda: stop_fn(
                    sess_name,
                    trigger=reason,
                    wait=True,
                    usage_wait_sec=self._post_stop_wait_sec,
                    verify_interval_sec=self._verify_interval_sec,
                    project_title=project_title,
                ),
                timeout=180,
            )
            chk_id = ((job_res or {}).get("steps") or {}).get("step3_usage_ledger", {}).get("check_id")
            if chk_id is not None:
                return int(chk_id)
        except Exception as exc:
            self._db_log_event(
                "task_power_stop_fallback",
                f"Task {task_id} power-stop pipeline call failed: {exc}",
                {"task_id": task_id, "run_id": ctrl.get("run_id"), "session_name": sess_name},
            )
            raise
        return None

    def _finalize_real_power(self, task_id: str, ctrl: dict[str, Any], final_task_status: str) -> int | None:
        """Finalize power state after a run: takeover keeps machine alive without ledger entry unless aborted/tripped; standalone runs verify dual-table zero."""
        if self.power is None:
            return None

        sess_name = str(ctrl.get("session_name") or "")
        project_title = str(ctrl.get("project_title") or task_id)
        pre_bal = ctrl.get("pre_balance_ccu")
        started_at = ctrl.get("started_at")
        reason = {
            "aborted": "task_aborted",
            "paused": "task_paused",
            "completed": "task_finished",
            "failed": "task_failed",
        }.get(final_task_status, "task_finished")

        # Takeover mode: per-task estimated usage is stored in task_runs; never write a separate ledger row
        if ctrl.get("is_takeover"):
            ctrl["takeover_actual_ccu"] = self._compute_takeover_actual_ccu(ctrl)
            if ctrl.get("stop_machine_on_finish"):
                stop_reason = str(ctrl.get("stop_machine_reason") or reason)
                try:
                    self._stop_managed_session_via_power(task_id, ctrl, stop_reason)
                except Exception:
                    pass
                return None

            keepalive = self._get_machine_keepalive_info(sess_name)
            notice = (keepalive or {}).get("notice") or "Machine is still running"
            self._db_log_event(
                "takeover_machine_kept_alive",
                f"Takeover task {task_id} finished ({final_task_status}); {notice} (estimated task usage: {ctrl['takeover_actual_ccu']} CCU)",
                {
                    "task_id": task_id,
                    "run_id": ctrl.get("run_id"),
                    "session_name": sess_name,
                    "actual_ccu_est": ctrl["takeover_actual_ccu"],
                    "keep_alive_until": ctrl.get("keep_alive_until"),
                },
            )
            return None

        # Standalone run mode
        if ctrl.get("mode") != "real":
            return None

        # Before completing a standalone run (rc == 0), verify zero twice across default and task session tables; if residual remains, run 3-step shutdown
        if final_task_status == "completed":
            verify_fn = getattr(self.power, "verify_session_absent_dual_configs", None)
            still_alive = False
            if callable(verify_fn):
                try:
                    res = self._run_power_coro_sync(
                        lambda: verify_fn(
                            sess_name,
                            ctrl.get("sessions_config_path"),
                            verify_interval_sec=self._verify_interval_sec,
                        ),
                        timeout=60,
                    )
                    if isinstance(res, tuple):
                        absent, _matches = res
                        still_alive = not bool(absent)
                except Exception:
                    still_alive = True

            if not still_alive:
                post_stop_fn = getattr(self.power, "schedule_task_post_stop_ledger", None)
                if callable(post_stop_fn):
                    res = post_stop_fn(
                        session_name=sess_name,
                        pre_balance_ccu=pre_bal,
                        project_title=project_title,
                        accelerator="G4",
                        reason=reason,
                        started_at=started_at,
                        wait_sec=self._post_stop_wait_sec,
                    )
                    if isinstance(res, dict) and res.get("check_id") is not None:
                        return int(res["check_id"])
                return None

            # Residual remote instance found -> escalate into the mandatory 3-step shutdown flow below
            reason = "task_finished_residual"

        # Abnormal exit/pause/abort or residual found on completion -> stop isolated session config first, then run full 3-step shutdown
        task_cfg = str(ctrl.get("sessions_config_path") or "")
        if isinstance(self.colab_adapter, RealColab) and task_cfg and os.path.isfile(task_cfg):
            try:
                iso_colab = RealColab(
                    exe=self.colab_adapter.exe,
                    config_path=task_cfg,
                    timeout_sec=self.colab_adapter.timeout_sec,
                    runner=self.colab_adapter._runner,
                    cfg=self.panel_config,
                )
                iso_colab.stop_session(sess_name, timeout_sec=60)
            except Exception:
                pass

        try:
            chk_id = self._stop_managed_session_via_power(task_id, ctrl, reason)
            if chk_id is not None:
                return chk_id
        except Exception:
            pass

        post_stop_fn = getattr(self.power, "schedule_task_post_stop_ledger", None)
        if callable(post_stop_fn):
            res = post_stop_fn(
                session_name=sess_name,
                pre_balance_ccu=pre_bal,
                project_title=project_title,
                accelerator="G4",
                reason=reason,
                started_at=started_at,
                wait_sec=self._post_stop_wait_sec,
            )
            if isinstance(res, dict) and res.get("check_id") is not None:
                return int(res["check_id"])
        return None

    def _run_worker_entry(
        self,
        task_id: str,
        row: dict[str, Any],
        cfg: dict[str, Any],
        ctrl: dict[str, Any],
    ) -> None:
        run_id = ctrl["run_id"]
        mode = ctrl["mode"]
        final_task_status = "failed"
        final_run_status = "failed"
        error_msg: str | None = None
        post_stop_check_id: int | None = None

        try:
            if mode == "mock":
                final_task_status, final_run_status, error_msg = self._execute_mock_run(task_id, cfg, ctrl)
            else:
                final_task_status, final_run_status, error_msg = self._execute_real_run(task_id, row, cfg, ctrl)
        except Exception as exc:
            final_task_status = "failed"
            final_run_status = "failed"
            error_msg = str(exc)
        finally:
            if self.power is not None and (mode == "real" or ctrl.get("is_takeover")):
                try:
                    post_stop_check_id = self._finalize_real_power(task_id, ctrl, final_task_status)
                except Exception as exc:
                    self._db_log_event(
                        "task_post_stop_error",
                        f"Task {task_id} post-stop and reconciliation finalization failed: {exc}",
                        {"task_id": task_id, "run_id": run_id},
                    )
            if ctrl.get("is_takeover") and ctrl.get("takeover_actual_ccu") is None:
                ctrl["takeover_actual_ccu"] = self._compute_takeover_actual_ccu(ctrl)

            state = ctrl["state"]
            ended_at = self._now_iso()
            log_tail: list[str] = []
            lp = Path(ctrl["log_path"])
            if lp.is_file():
                try:
                    log_tail = lp.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
                except Exception:
                    log_tail = []

            prev_completed = self._ensure_json(row.get("completed_shots_json"), []) or []
            merged_completed = list(dict.fromkeys([str(x) for x in prev_completed] + [str(x) for x in (state.get("completed_shots") or [])]))
            completed_json = json.dumps(state.get("completed_shots") or [], ensure_ascii=False)
            task_completed_json = (
                json.dumps(merged_completed, ensure_ascii=False)
                if ctrl.get("shot_reroll_id")
                else completed_json
            )

            persisted_task_status = final_task_status
            if ctrl.get("shot_reroll_id") and ctrl.get("prev_task_status") == "completed":
                persisted_task_status = "completed"
            elif final_task_status == "paused" and ctrl.get("is_takeover"):
                if self._auto_queue_session == ctrl.get("session_name"):
                    self._auto_queue_session = None

            with self._lock:
                existing_run = None
                get_run_fn = getattr(self.db, "get_task_run", None)
                if callable(get_run_fn):
                    existing_run = get_run_fn(run_id)
                already_backfilled = bool(existing_run and existing_run.get("actual_ccu") is not None)
                end_phase = final_run_status
                if not ctrl.get("is_takeover") and post_stop_check_id is not None and not already_backfilled:
                    end_phase = "stopping"
                elif existing_run and existing_run.get("phase") == "completed":
                    end_phase = "completed"
                run_update: dict[str, Any] = {
                    "status": final_run_status,
                    "phase": end_phase,
                    "current_shot_id": state.get("current_shot"),
                    "completed_shots_json": completed_json,
                    "qc_summary_json": json.dumps(state.get("qc_reports") or {}, ensure_ascii=False),
                    "log_tail_json": json.dumps(log_tail, ensure_ascii=False),
                    "error": error_msg,
                    "finished_at": ended_at,
                }
                if post_stop_check_id is not None:
                    run_update["post_stop_check_id"] = post_stop_check_id
                if ctrl.get("is_takeover"):
                    run_update["actual_ccu"] = ctrl.get("takeover_actual_ccu")
                    run_update["actual_ccu_is_estimate"] = 1
                self._db_update_run(run_id, run_update)
                self._db_update_task(
                    task_id,
                    {
                        "status": persisted_task_status,
                        "completed_shots_json": task_completed_json,
                        "updated_at": ended_at,
                    },
                )
                reroll_id = ctrl.get("shot_reroll_id")
                upd_rr = getattr(self.db, "update_shot_reroll", None)
                if reroll_id and callable(upd_rr):
                    try:
                        upd_rr(str(reroll_id), status=final_run_status)
                    except Exception:
                        pass
                self._active_controls.pop(task_id, None)
                self._db_log_event(
                    "task_run_finished",
                    f"Task {task_id} run finished: {final_task_status}",
                    {
                        "task_id": task_id,
                        "run_id": run_id,
                        "status": final_task_status,
                        "is_takeover": bool(ctrl.get("is_takeover")),
                        "completed_shots": state.get("completed_shots") or [],
                        "error": error_msg,
                    },
                )
            self._notify_change(force=True)

            # If launched via post-boot auto-run and completed while keeping the machine alive, trigger the next queued approved task
            if (
                ctrl.get("is_takeover")
                and not ctrl.get("stop_machine_on_finish")
                and final_task_status == "completed"
                and self._auto_queue_session == ctrl.get("session_name")
            ):
                sess = str(ctrl.get("session_name") or "")
                scfg = ctrl.get("sessions_config_path")
                dl = ctrl.get("keep_alive_until")
                threading.Thread(
                    target=self.run_next_approved_tasks,
                    args=(sess,),
                    kwargs={"sessions_config_path": scfg, "deadline_at": dl},
                    name=f"task-autoqueue-{sess}",
                    daemon=True,
                ).start()
            elif ctrl.get("is_takeover") and (
                ctrl.get("stop_machine_on_finish") or final_task_status != "completed"
            ):
                if self._auto_queue_session == ctrl.get("session_name"):
                    self._auto_queue_session = None

    def _execute_mock_run(
        self,
        task_id: str,
        cfg: dict[str, Any],
        ctrl: dict[str, Any],
    ) -> tuple[str, str, str | None]:
        run_id = ctrl["run_id"]
        state = ctrl["state"]
        selected_ids: list[str] = ctrl["selected_ids"]
        log_path = Path(ctrl["log_path"])

        def _append_log(line: str) -> None:
            with log_path.open("a", encoding="utf-8") as fp:
                fp.write(line + "\n")
            parse_orchestrator_log_line(line, state)

        _append_log(f"Bootstrap READY in 0.1s (mock session={ctrl['session_name']})")
        self._db_update_run(run_id, {"status": "running", "phase": "bootstrap_ready"})
        self._notify_change(force=True)

        shots_by_id = {str(s.get("shot_id")): s for s in (cfg.get("shots") or []) if isinstance(s, dict)}
        for sid in selected_ids:
            if ctrl["abort_requested"]:
                _append_log(f"Aborted before shot {sid}")
                return "aborted", "aborted", "Task aborted by user"

            state["phase"] = "running_shots"
            state["current_shot"] = sid
            _append_log(f"--- Running shots {sid}")
            self._db_update_run(run_id, {"phase": "running_shots", "current_shot_id": sid})
            self._notify_change()

            step_slices = 4
            per_slice = max(0.005, self.mock_shot_delay_sec / step_slices)
            for _ in range(step_slices):
                if ctrl["abort_event"].wait(timeout=per_slice):
                    _append_log(f"Aborted during shot {sid}")
                    return "aborted", "aborted", "Task immediately aborted by user"

            frames = int((shots_by_id.get(sid) or {}).get("frames") or 73)
            _append_log(f"[ORCH] QC [{sid}_s1001]: passed=True, frames={frames}/{frames}, res=832x480, dur=3.0s")
            self._db_update_run(
                run_id,
                {
                    "current_shot_id": sid,
                    "completed_shots_json": json.dumps(state["completed_shots"], ensure_ascii=False),
                    "qc_summary_json": json.dumps(state["qc_reports"], ensure_ascii=False),
                },
            )
            self._notify_change(force=True)

            if ctrl["pause_after_shot"]:
                _append_log(f"Pause-after-shot triggered right after {sid}")
                return "paused", "paused", None

        return "completed", "completed", None

    def _execute_real_run(
        self,
        task_id: str,
        row: dict[str, Any],
        cfg: dict[str, Any],
        ctrl: dict[str, Any],
    ) -> tuple[str, str, str | None]:
        run_id = ctrl["run_id"]
        state = ctrl["state"]
        log_path = Path(ctrl["log_path"])

        py_exe = self._resolve_python_exe()
        orch_script = self.h3_dir / "orchestrate_g4.py"
        cfg_path = self._task_config_path(row)
        colab_exe = self._resolve_colab_exe()

        shots_arg = str(ctrl.get("shots_arg") or row.get("shots_selection") or "ALL")
        ccu_cap_val = float(ctrl.get("ccu_cap") or self._ensure_json(row.get("approval_json"), {}).get("ccu_cap") or 30.0)
        max_minutes_val = float(ctrl.get("max_minutes") or row.get("max_minutes") or 120)

        cmd = [
            py_exe,
            str(orch_script),
            "--config",
            str(cfg_path),
            "--shots",
            shots_arg,
            "--profile",
            str(row.get("profile") or "speed"),
            "--ccu-cap",
            str(ccu_cap_val),
            "--max-minutes",
            str(int(math.ceil(max_minutes_val))),
        ]
        if ctrl.get("is_takeover"):
            cmd.extend(["--reuse-session", ctrl["session_name"]])
            if ctrl.get("sessions_config_path"):
                cmd.extend(["--sessions-config", str(ctrl["sessions_config_path"])])
        else:
            cmd.extend(["--session-name", ctrl["session_name"], "--post-stop-usage-wait-sec", "0"])
        if colab_exe:
            cmd.extend(["--colab-exe", str(colab_exe)])

        env = self._resolve_media_env()
        env["PYTHONUNBUFFERED"] = "1"

        popen_kwargs: dict[str, Any] = {
            "cwd": str(cfg_path.parent),
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if _is_posix():
            try:
                sig = inspect.signature(self._popen_factory)
                accepts_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                )
                if accepts_var_kw or "start_new_session" in sig.parameters:
                    popen_kwargs["start_new_session"] = True
            except (TypeError, ValueError):
                pass

        proc_started_epoch = round(time.time(), 3)
        proc = self._popen_factory(cmd, **popen_kwargs)
        ctrl["proc"] = proc
        self._db_update_run(
            run_id,
            {
                "status": "running",
                "data_json": json.dumps(
                    {
                        "pid": getattr(proc, "pid", None),
                        "proc_started_epoch": proc_started_epoch,
                        "script": "orchestrate_g4.py",
                    },
                    ensure_ascii=False,
                ),
            },
        )

        paused_after_shot = False
        timed_out_guard = False

        def _on_max_minutes_timeout() -> None:
            nonlocal timed_out_guard
            timed_out_guard = True
            if ctrl.get("is_takeover"):
                ctrl["stop_machine_on_finish"] = True
                ctrl["stop_machine_reason"] = "max_minutes_exceeded"
            self._send_remote_interrupt_best_effort(ctrl)
            try:
                proc.terminate()
            except Exception:
                pass

        max_sec = max(0.05, max_minutes_val * 60.0)
        timeout_timer: threading.Timer | None = None
        if ctrl.get("is_takeover"):
            timeout_timer = threading.Timer(max_sec, _on_max_minutes_timeout)
            timeout_timer.daemon = True
            timeout_timer.start()

        try:
            stdout_stream = getattr(proc, "stdout", None)
            if stdout_stream is not None:
                for raw_line in stdout_stream:
                    line = raw_line.rstrip("\r\n")
                    with log_path.open("a", encoding="utf-8") as fp:
                        fp.write(line + "\n")
                    updates = parse_orchestrator_log_line(line, state)

                    low = line.lower()
                    if "ccu budget cap reached" in low or "ccu_cap exceeded" in low:
                        if ctrl.get("is_takeover"):
                            ctrl["stop_machine_on_finish"] = True
                            ctrl["stop_machine_reason"] = "ccu_cap_exceeded"
                    elif "exceeded --max-minutes" in low or "wall-clock limit" in low:
                        if ctrl.get("is_takeover"):
                            ctrl["stop_machine_on_finish"] = True
                            ctrl["stop_machine_reason"] = "max_minutes_exceeded"

                    tu = updates.get("takeover_usage")
                    if isinstance(tu, dict) and ctrl.get("is_takeover"):
                        d_est = tu.get("delta_est")
                        if d_est is not None and float(d_est) > ccu_cap_val:
                            ctrl["stop_machine_on_finish"] = True
                            ctrl["stop_machine_reason"] = "ccu_cap_exceeded"

                    if updates:
                        self._db_update_run(
                            run_id,
                            {
                                "phase": state.get("phase"),
                                "current_shot_id": state.get("current_shot"),
                                "completed_shots_json": json.dumps(state.get("completed_shots") or [], ensure_ascii=False),
                                "qc_summary_json": json.dumps(state.get("qc_reports") or {}, ensure_ascii=False),
                            },
                        )
                        self._notify_change(force=bool(updates.get("qc_completed")))
                    else:
                        self._notify_change()

                    if updates.get("qc_completed") and ctrl["pause_after_shot"]:
                        paused_after_shot = True
                        self._send_remote_interrupt_best_effort(ctrl)
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        break

                    if ctrl["abort_requested"] or timed_out_guard:
                        break

            rc = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                rc = proc.wait(timeout=10)
            except Exception:
                rc = -9
        finally:
            if timeout_timer is not None:
                timeout_timer.cancel()

        if ctrl["abort_requested"]:
            return "aborted", "aborted", "Task aborted by user"
        if timed_out_guard:
            return "failed", "failed", f"Run exceeded task max duration ({max_minutes_val} min); force-aborted and stopped machine"
        if paused_after_shot:
            return "paused", "paused", None
        if rc == 0 and not ctrl.get("stop_machine_on_finish"):
            return "completed", "completed", None
        if ctrl.get("stop_machine_on_finish"):
            reason = str(ctrl.get("stop_machine_reason") or "budget_or_timeout")
            return "failed", "failed", f"Takeover run hit safety circuit breaker ({reason}); machine stopped immediately"
        return "failed", "failed", f"orchestrate_g4.py exited with code {rc}"
