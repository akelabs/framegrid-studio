"""FrameGrid Studio Engine: global subject shelf, dual-track @ prompt compiler,
GPU image generation batches, 0-CCU media utilities, and 2D node canvas backend.

Core safety invariants:
1. Zero hardcoded personal paths, drive letters, usernames, or secrets; Vertex AI
   defaults to us-central1-aiplatform.googleapis.com and falls back seamlessly to
   the local deterministic structured compiler when no API key is configured.
2. Three isolated compilation tracks:
   - h3_image: single-paragraph plain English Picture + Subject trilogy with
     post-regex stripping of forbidden 16MP artifact terms (`stripped_forbidden_terms`);
   - external_image: standalone single-frame fallback prompt (9:16, matte skin,
     no collage/text);
   - h3_video_ref2va: expands subject portrait + full-body + voice anchors into
     structured 6-part video prompts, enforcing a strict 422 limit above 3 ref images.
3. Strict budget approval and workspace isolation:
   - Image batches require explicit per-batch positive ccu_cap approval (single-use)
     and share the global GPU mutex lock with video tasks;
   - Standalone studio assets default to the built-in `studio_workspace` container
     and reuse DriveManager's read/write sandbox;
   - Uploads, generations, grid splits, local paste-backs, and frame extractions
     only touch `media_assets` and never silently mutate approved task configs.
"""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime
import hashlib
import importlib.util
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tarfile
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request
import uuid
import wave

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from .config import (
    STUDIO_WORKSPACE_TASK_ID,
    resolve_colab_exe,
    resolve_h3_dir,
    resolve_media_bin,
    resolve_python_for_colab,
    resolve_sample_demo_config,
    resolve_studio_samples_dir,
    resolve_vertex_ai_config,
)
from .db import TZ, now_iso
from .drive import (
    IMAGE_EXTENSIONS,
    _atomic_write_bytes,
    _decode_json_field,
    _guess_mime_type,
    _parse_bool,
    _parse_multipart_upload,
    compute_file_hashes,
    inspect_local_media_spec,
    validate_upload_extension,
)
from .tasks import (
    DEFAULT_G4_RATE_PER_HOUR,
    MAX_REF_IMAGES_PER_SHOT,
    OVER_30_CCU_THRESHOLD,
    TaskError,
    compute_sha256_bytes,
    extract_shot_dialogue,
    inspect_config_assets,
    is_placeholder_value,
    is_valid_asset_filename,
    is_valid_frames,
    load_json_utf8,
    recommended_frames_for_chars,
    save_json_utf8_no_bom,
    write_dialogue_to_prompt,
)

try:
    from PIL import Image, ImageDraw
except ImportError:  # pragma: no cover
    Image = None
    ImageDraw = None

log = logging.getLogger("panel.studio")

STUDIO_IMAGE_PRESETS = {
    "encoder_profiles": [
        {
            "value": "shared_heretic_nvfp4",
            "label": "Shared Uncensored NVFP4 (saves 20GB download)",
            "is_default": True,
        },
        {
            "value": "official_nvfp4",
            "label": "Comfy-Org Official NVFP4",
            "is_default": False,
        },
    ],
    "resolutions": [
        {"id": "4mp_9x16", "width": 1440, "height": 2560, "label": "1440x2560 (4MP Keyframe Recommended)", "aspect": "9:16"},
        {"id": "14mp_9x16", "width": 2880, "height": 5120, "label": "2880x5120 (HD Vertical)", "aspect": "9:16"},
        {"id": "16mp_poster", "width": 3072, "height": 5472, "label": "3072x5472 (16.8MP Poster Master)", "aspect": "9:16"},
        {"id": "16mp_grid", "width": 4096, "height": 4096, "label": "4096x4096 (Square Storyboard Grid)", "aspect": "1:1"},
    ],
    "slash_commands": [
        {"cmd": "/grid2x2", "label": "/grid2x2 (2x2 sequential storyboard grid)"},
        {"cmd": "/grid3x3", "label": "/grid3x3 (3x3 multi-angle camera sheet)"},
        {"cmd": "/real_skin", "label": "/real_skin (natural unretouched skin & daylight)"},
    ],
    "channels": [
        {"value": "h3_image", "label": "Remote GPU Image Gen (CCU billing)"},
        {"value": "external_image", "label": "External Single-Frame Prompt Template"},
    ],
    "suggested_ccu_cap": 1.5,
}

DEMO_SUBJECT_ID = "subj_nova"
DEMO_SHORT_NAME = "Nova"
DEMO_IDENTITY_EN = (
    "a young studio presenter in her mid-twenties with natural expressive features, "
    "dark wavy hair styled neatly back, and a confident cinematic screen presence"
)
DEMO_RETENTION_EN = (
    "only facial identity, hairstyle and specified current outfit are preserved from these reference photos; "
    "their close-up studio framing and plain grey background are NOT copied"
)

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")
_AT_MENTION_RE = re.compile(r"@([A-Za-z0-9_\-]{1,48})")
# Allow cyber/2088/holographic terms only when sci-fi theme is explicitly requested or allow_cyber=True
_CYBER_INTENT_RE = re.compile(r"(sci-fi\s+theme|cyberpunk\s+theme|futuristic\s+sci-fi)", re.IGNORECASE)

# Forbidden artifact terms stripped from 16MP image generation prompts (label, compiled regex)
_H3_IMAGE_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("matte skin", re.compile(r"\b(?:natural\s+soft\s+)?matte\s+skin(?:\s+texture)?\b", re.IGNORECASE)),
    ("fine pores", re.compile(r"\bfine\s+(?:skin\s+)?pores\b", re.IGNORECASE)),
    ("peach fuzz", re.compile(r"\bpeach\s+fuzz\b", re.IGNORECASE)),
    ("Kodak", re.compile(r"\bkodak(?:\s+portra(?:\s*\d+)?)?\b", re.IGNORECASE)),
)
_H3_IMAGE_CYBER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("cyber", re.compile(r"\bcyber(?:punk)?\b", re.IGNORECASE)),
    ("2088", re.compile(r"\b2088\b", re.IGNORECASE)),
    ("holographic", re.compile(r"\bholographic\b", re.IGNORECASE)),
)

_SLASH_SYNONYMS: dict[str, str] = {
    "/grid2x2": "/grid2x2",
    "/2x2": "/grid2x2",
    "/storyboard2x2": "/grid2x2",
    "/grid3x3": "/grid3x3",
    "/3x3": "/grid3x3",
    "/multicam3x3": "/grid3x3",
    "/real_skin": "/real_skin",
    "/natural_portrait": "/real_skin",
}


class StudioError(TaskError):
    """Domain exception for Studio, prompt compiler, and 2D node canvas with HTTP status and machine-readable code."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status_code=status_code, detail=detail)


def align_to_32(value: Any, default: int = 1440, minimum: int = 256, maximum: int = 8192) -> int:
    """Align image width/height to the nearest multiple of 32 within bounds."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        v = default
    v = max(minimum, min(maximum, v))
    aligned = int(round(v / 32.0)) * 32
    if aligned < minimum:
        aligned = ((minimum + 31) // 32) * 32
    return aligned


def sanitize_h3_image_prompt(text: str, *, allow_cyber: bool = False) -> tuple[str, list[str]]:
    """Post-regex sanitizer: flatten prompt to a single clean English paragraph and strip forbidden 16MP terms."""
    raw = str(text or "")
    stripped: list[str] = []

    # 1. Strip markdown bullets and collapse newlines into a single paragraph
    lines: list[str] = []
    for ln in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        cleaned_ln = re.sub(r"^\s*(?:[-*]+|\d+[.)])\s*", "", ln).strip()
        if cleaned_ln:
            lines.append(cleaned_ln)
    merged = " ".join(lines)

    # 2. Scan and remove forbidden artifact terms
    patterns = list(_H3_IMAGE_FORBIDDEN_PATTERNS)
    if not allow_cyber:
        patterns.extend(_H3_IMAGE_CYBER_PATTERNS)

    for label, pat in patterns:
        if pat.search(merged):
            if label not in stripped:
                stripped.append(label)
            merged = pat.sub("", merged)

    # 3. Strip non-Latin full-width punctuation/CJK blocks and normalize spacing
    merged = re.sub(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]+", " ", merged)
    merged = re.sub(r"\s*,\s*,+", ", ", merged)
    merged = re.sub(r"\(\s*\)", "", merged)
    merged = re.sub(r"\b(?:with|and|in|of)\s*(?=[,.])", "", merged, flags=re.IGNORECASE)
    merged = re.sub(r"\s+([,.;:!?])", r"\1", merged)
    merged = re.sub(r"([,.;:])\s*\1+", r"\1", merged)
    merged = re.sub(r"\s{2,}", " ", merged).strip(" ,;-")
    if merged and merged[-1] not in ".!?":
        merged += "."
    return merged, stripped


def _extract_intent_en(raw_text: str) -> str:
    """Deterministic local intent extractor: preserves natural English clauses and expands common framing cues."""
    txt = str(raw_text or "")
    txt = _AT_MENTION_RE.sub(" ", txt)
    for k in _SLASH_SYNONYMS:
        txt = txt.replace(k, " ")

    en_phrases: list[str] = []
    ascii_chunks = re.findall(r"[A-Za-z0-9][A-Za-z0-9 ,.'\"\-:/]{2,}", txt)
    for ch in ascii_chunks:
        c = ch.strip(" ,.-:/")
        if len(c) >= 3:
            en_phrases.append(c)

    if not en_phrases:
        if txt.strip():
            en_phrases.append(
                "standing naturally at eye level in a well-lit real-world environment with authentic posture and expression"
            )
        else:
            en_phrases.append("natural eye-level portrait in soft balanced daylight")
    return ", ".join(en_phrases)


def _create_silent_or_tone_wav(dest: Path, duration_sec: float = 3.0, sample_rate: int = 32000) -> None:
    """Generate a clean reference voice WAV meeting ingest specs (2.5-4.0s, 32000Hz, 2ch, pcm_s16le)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    nframes = int(round(duration_sec * sample_rate))
    buf = bytearray()
    for i in range(nframes):
        t = i / float(sample_rate)
        env = min(1.0, i / 640.0, (nframes - 1 - i) / 1600.0)
        sample = int(round(3200.0 * env * math.sin(2.0 * math.pi * 220.0 * t)))
        buf.extend(struct.pack("<hh", sample, sample))
    with wave.open(str(dest), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))


def _render_pop_placeholder_png(
    dest: Path,
    *,
    width: int,
    height: int,
    title: str,
    subtitle: str = "",
    seed: int = 2026120501,
    version_num: int = 1,
    accent_rgb: tuple[int, int, int] = (255, 210, 63),
    grid_cells: int = 1,
) -> None:
    """Render a crisp Pop Studio raster PNG on a neutral light frame with framing guides,
    subject silhouette, and metadata badge (passes grayscale separation precheck).
    """
    if Image is None or ImageDraw is None:  # pragma: no cover
        raise StudioError("pillow_missing", "Pillow is required to render PNG images", 500)
    dest.parent.mkdir(parents=True, exist_ok=True)
    w = max(64, int(width))
    h = max(64, int(height))
    im = Image.new("RGB", (w, h), (242, 242, 240))
    draw = ImageDraw.Draw(im)

    # Subtle engineering grid background
    step = max(24, min(w, h) // 18)
    for gx in range(step, w, step):
        draw.line([(gx, 0), (gx, h)], fill=(228, 228, 224), width=1)
    for gy in range(step, h, step):
        draw.line([(0, gy), (w, gy)], fill=(228, 228, 224), width=1)

    border = max(4, min(w, h) // 160)
    draw.rectangle([border, border, w - 1 - border, h - 1 - border], outline=(17, 17, 17), width=border)

    header_h = max(48, min(180, h // 9))
    draw.rectangle([border, border, w - 1 - border, border + header_h], fill=accent_rgb, outline=(17, 17, 17), width=border)

    if grid_cells == 4:
        # 2x2 storyboard grid layout
        pad = border * 3
        top_y = border + header_h + pad
        bot_y = h - border * 5 - 24
        mid_x = w // 2
        mid_y = (top_y + bot_y) // 2
        palette = [(42, 75, 138), (196, 62, 108), (38, 128, 114), (218, 118, 42)]
        panels = [
            (pad, top_y, mid_x - pad // 2, mid_y - pad // 2, "PANEL 1 | WIDE"),
            (mid_x + pad // 2, top_y, w - pad, mid_y - pad // 2, "PANEL 2 | MED"),
            (pad, mid_y + pad // 2, mid_x - pad // 2, bot_y, "PANEL 3 | OTS"),
            (mid_x + pad // 2, mid_y + pad // 2, w - pad, bot_y, "PANEL 4 | CLOSE"),
        ]
        for idx, (x1, y1, x2, y2, plabel) in enumerate(panels):
            if x2 > x1 + 16 and y2 > y1 + 16:
                draw.rectangle([x1, y1, x2, y2], fill=(248, 248, 245), outline=(17, 17, 17), width=max(2, border // 2))
                pcx, pcy = (x1 + x2) // 2, (y1 + y2) // 2
                pw, ph = max(20, (x2 - x1) // 3), max(24, (y2 - y1) // 3)
                draw.rounded_rectangle(
                    [pcx - pw // 2, pcy - ph // 4, pcx + pw // 2, pcy + ph],
                    radius=max(6, pw // 6),
                    fill=palette[idx % len(palette)],
                    outline=(17, 17, 17),
                    width=max(2, border // 3),
                )
                hr = max(10, min(pw, ph) // 3)
                draw.ellipse(
                    [pcx - hr, pcy - ph // 4 - hr * 2 - 4, pcx + hr, pcy - ph // 4 - 4],
                    fill=(228, 198, 176),
                    outline=(17, 17, 17),
                    width=max(2, border // 3),
                )
                draw.text((x1 + 10, y1 + 8), plabel, fill=(17, 17, 17))
    else:
        # Geometric studio subject / framing silhouette for foreground-background separation
        cx, cy = w // 2, int(h * 0.54)
        body_w = max(32, int(w * 0.38))
        body_h = max(48, int(h * 0.42))
        head_r = max(16, int(min(w, h) * 0.09))
        variant_shift = (int(seed) % 37) - 18
        # Soft framing backdrop card
        card_pad = max(16, w // 10)
        draw.rectangle(
            [card_pad, border + header_h + max(16, h // 24), w - card_pad, h - border * 5 - 24],
            fill=(250, 250, 248),
            outline=(17, 17, 17),
            width=max(2, border // 2),
        )
        torso_color = (
            max(30, min(210, 58 + (version_num * 28) % 120)),
            max(30, min(210, 92 + (int(seed) % 70))),
            max(40, min(220, 145 - (version_num * 15) % 80)),
        )
        draw.rounded_rectangle(
            [cx - body_w // 2 + variant_shift, cy - body_h // 4, cx + body_w // 2 + variant_shift, cy + body_h],
            radius=max(8, body_w // 6),
            fill=torso_color,
            outline=(17, 17, 17),
            width=max(2, border // 2),
        )
        draw.ellipse(
            [cx - head_r + variant_shift, cy - body_h // 4 - head_r * 2 - 8, cx + head_r + variant_shift, cy - body_h // 4 - 8],
            fill=(228, 198, 176),
            outline=(17, 17, 17),
            width=max(2, border // 2),
        )

    ascii_title = re.sub(r"[^\x20-\x7E]", "", title).strip() or "FRAMEGRID STUDIO"
    line1 = f"{ascii_title[:36]} | v{int(version_num)}"
    line2 = f"{w}x{h} | seed={int(seed)}"
    line3 = re.sub(r"[^\x20-\x7E]", "", subtitle).strip()[:56]
    draw.text((border * 3, border + 10), line1, fill=(17, 17, 17))
    draw.text((border * 3, border + 28), line2, fill=(17, 17, 17))
    if line3:
        draw.text((border * 3, h - border * 4 - 16), line3, fill=(45, 45, 45))

    tmp_p = dest.parent / f".tmp_{dest.name}_{uuid.uuid4().hex[:8]}.png"
    try:
        im.save(tmp_p, format="PNG")
        os.replace(tmp_p, dest)
    finally:
        if tmp_p.exists():
            try:
                tmp_p.unlink()
            except OSError:
                pass


def center_crop_to_4x7(src_path: Path, dest_path: Path, *, target_width: int = 1536, target_height: int = 2688) -> dict[str, Any]:
    """Proportionally center-crop a non-4:7 keyframe to exact 4:7 (default 1536x2688) with zero stretching."""
    if Image is None:  # pragma: no cover
        raise StudioError("pillow_missing", "Pillow is required for 4:7 proportional center cropping", 500)
    with Image.open(src_path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        target_ratio = 4.0 / 7.0
        cur_ratio = w / float(max(1, h))
        if abs(cur_ratio - target_ratio) / target_ratio <= 0.005:
            out_im = rgb
            crop_box = [0, 0, w, h]
        else:
            if cur_ratio > target_ratio:
                new_w = max(4, int(round(h * target_ratio)))
                x0 = max(0, (w - new_w) // 2)
                crop_box = [x0, 0, x0 + new_w, h]
            else:
                new_h = max(7, int(round(w / target_ratio)))
                y0 = max(0, (h - new_h) // 2)
                crop_box = [0, y0, w, y0 + new_h]
            cropped = rgb.crop(tuple(crop_box))
            if cropped.size[0] >= target_width and cropped.size[1] >= target_height:
                out_im = cropped.resize((target_width, target_height), Image.Resampling.LANCZOS)
            else:
                cw = max(64, (cropped.size[0] // 4) * 4)
                ch = max(112, int(round(cw * 7.0 / 4.0)))
                out_im = cropped.resize((cw, ch), Image.Resampling.LANCZOS)

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_p = dest_path.parent / f".tmp_4x7_{uuid.uuid4().hex[:8]}.png"
        try:
            out_im.save(tmp_p, format="PNG")
            os.replace(tmp_p, dest_path)
        finally:
            if tmp_p.exists():
                try:
                    tmp_p.unlink()
                except OSError:
                    pass
        final_w, final_h = out_im.size
    return {
        "source_size": [w, h],
        "crop_box": crop_box,
        "output_size": [final_w, final_h],
        "aspect_ratio": round(final_w / float(max(1, final_h)), 6),
    }


class StudioManager:
    """FrameGrid Studio manager: subjects, versioned assets, dual-track @ compiler, image batches, 0-CCU tools, and 2D node canvases."""

    def __init__(
        self,
        *,
        db: Any,
        tasks: Any,
        drive: Any,
        power: Any = None,
        colab_adapter: Any = None,
        data_dir: str | Path,
        project_dir: str | Path | None = None,
        runner_mode: str = "mock",
        cfg_getter: Callable[[], dict[str, Any]] | None = None,
        on_change: Callable[[], None] | None = None,
        vertex_requester: Callable[[str, dict[str, Any], float], dict[str, Any]] | None = None,
    ) -> None:
        self.db = db
        self.tasks = tasks
        self.drive = drive
        self.power = power
        self.colab_adapter = colab_adapter
        self.data_dir = Path(os.path.abspath(os.fspath(data_dir)))
        self.project_dir = (
            Path(os.path.abspath(os.fspath(project_dir)))
            if project_dir is not None
            else Path(__file__).resolve().parent.parent.parent
        )
        self.runner_mode = (runner_mode or "mock").strip().lower()
        self._cfg_getter = cfg_getter
        self._on_change = on_change
        self._vertex_requester = vertex_requester

        self._lock = threading.RLock()
        self._batch_threads: dict[str, threading.Thread] = {}
        self._active_batch_id: str | None = None

        if self.tasks is not None:
            ensure_ws = getattr(self.tasks, "ensure_studio_workspace", None)
            if callable(ensure_ws):
                ensure_ws()
            set_gpu_chk = getattr(self.tasks, "set_external_gpu_busy_checker", None)
            if callable(set_gpu_chk):
                set_gpu_chk(self.gpu_busy_status)
            set_prov = getattr(self.tasks, "set_studio_provider", None)
            if callable(set_prov):
                set_prov(self)

    def _get_cfg(self) -> dict[str, Any]:
        if callable(self._cfg_getter):
            try:
                val = self._cfg_getter()
                if isinstance(val, dict):
                    return val
            except Exception:
                pass
        return {}

    def _notify_change(self) -> None:
        if callable(self._on_change):
            try:
                self._on_change()
            except Exception:
                pass

    def recover_on_startup(self) -> int:
        """Startup recovery: mark batches interrupted in starting/running/stopping as interrupted."""
        ts = now_iso()
        active = self.db.active_image_batches()
        for row in active:
            self.db.update_image_batch(
                str(row["batch_id"]),
                status="interrupted",
                phase="interrupted",
                error="Image generation batch interrupted by workbench restart",
                finished_at=ts,
                updated_at=ts,
            )
        return len(active)

    def shutdown(self, timeout: float = 2.0) -> None:
        with self._lock:
            threads = list(self._batch_threads.values())
        deadline = time.monotonic() + max(0.1, float(timeout))
        for th in threads:
            th.join(timeout=max(0.05, deadline - time.monotonic()))

    def gpu_busy_status(self) -> dict[str, Any] | None:
        """Called by TaskManager mutex check: returns busy details if an image batch is running."""
        with self._lock:
            if self._active_batch_id:
                row = self.db.get_image_batch(self._active_batch_id)
                if row and str(row.get("status") or "") in ("starting", "running", "stopping"):
                    return {
                        "busy": True,
                        "batch_id": row["batch_id"],
                        "title": row.get("title"),
                        "message": f"Image generation batch {row['batch_id']} ({row.get('title') or ''}) is currently running; concurrent GPU runs are blocked",
                    }
            active = self.db.active_image_batches()
            if active:
                r0 = active[0]
                return {
                    "busy": True,
                    "batch_id": r0["batch_id"],
                    "title": r0.get("title"),
                    "message": f"Image generation batch {r0['batch_id']} is currently running; concurrent GPU runs are blocked",
                }
        return None

    def sse_summary_payload(self) -> dict[str, Any]:
        """Build lightweight Studio summary attached to /api/stream status payloads."""
        recent = [self._format_batch_public(r) for r in self.db.list_image_batches(limit=8)]
        active = next((b for b in recent if b["status"] in ("starting", "running", "stopping")), None)
        pending_cnt = len(self.db.list_image_batches(status=("pending_approval", "approved"), limit=200))
        return {
            "workspace_task_id": STUDIO_WORKSPACE_TASK_ID,
            "active_batch": active,
            "pending_approval_count": pending_cnt,
            "recent_batches": recent[:5],
            "subjects_count": len(self.db.list_subjects()),
        }

    # ==================================================================
    # 1. Asset Formatting, Version Grouping & Safe Disk Storage
    # ==================================================================
    def _build_version_index(self, rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        groups: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            vg = str(r.get("version_group_id") or "").strip()
            if not vg:
                continue
            groups.setdefault(vg, []).append(r)
        for vg, items in groups.items():
            items.sort(key=lambda x: (int(x.get("version_num") or 1), str(x.get("created_at") or ""), str(x.get("asset_id") or "")))
        return groups

    def _format_asset_with_versions(
        self,
        row: dict[str, Any],
        vgroups: dict[str, list[dict[str, Any]]] | None = None,
        *,
        include_siblings: bool = False,
    ) -> dict[str, Any]:
        base = self.drive._format_asset_public(row)
        aid = base["asset_id"]
        ext = Path(base["filename"]).suffix.lower()
        if ext in IMAGE_EXTENSIONS and not base.get("thumb_url"):
            base["thumb_url"] = f"/api/studio/assets/{aid}/file"
        base["file_url"] = f"/api/studio/assets/{aid}/file"
        meta = base.get("media_meta") or {}
        base["width"] = meta.get("width")
        base["height"] = meta.get("height")

        vg = base["version_group_id"]
        vnum = int(base["version_num"] or 1)
        has_newer = False
        newer_id: str | None = None
        newer_vnum: int | None = None
        siblings_brief: list[dict[str, Any]] = []

        if vg and vgroups and vg in vgroups:
            grp_rows = vgroups[vg]
            if grp_rows:
                latest = grp_rows[-1]
                latest_vnum = int(latest.get("version_num") or 1)
                if latest["asset_id"] != aid and latest_vnum > vnum:
                    has_newer = True
                    newer_id = str(latest["asset_id"])
                    newer_vnum = latest_vnum
                if include_siblings:
                    for sr in grp_rows:
                        said = str(sr["asset_id"])
                        sext = Path(str(sr.get("filename") or "")).suffix.lower()
                        smeta = _decode_json_field(sr.get("media_meta_json"), {})
                        siblings_brief.append(
                            {
                                "asset_id": said,
                                "version_num": int(sr.get("version_num") or 1),
                                "is_starred": bool(sr.get("is_starred")),
                                "filename": str(sr.get("filename") or ""),
                                "short_alias": str(sr.get("short_alias") or ""),
                                "width": smeta.get("width") if isinstance(smeta, dict) else None,
                                "height": smeta.get("height") if isinstance(smeta, dict) else None,
                                "thumb_url": f"/api/studio/assets/{said}/file" if sext in IMAGE_EXTENSIONS else None,
                                "file_url": f"/api/studio/assets/{said}/file",
                                "created_at": sr.get("created_at"),
                            }
                        )

        base["has_newer_version"] = has_newer
        base["newer_asset_id"] = newer_id
        base["newer_version_num"] = newer_vnum
        if include_siblings:
            base["versions"] = siblings_brief
        return base

    def _task_assets_dir(self, task_id: str) -> Path:
        tid = str(task_id or STUDIO_WORKSPACE_TASK_ID).strip() or STUDIO_WORKSPACE_TASK_ID
        if tid == STUDIO_WORKSPACE_TASK_ID and self.tasks is not None:
            self.tasks.ensure_studio_workspace()
        trow = self.db.get_task(tid)
        if not trow:
            raise StudioError("task_not_found", f"Target task not found: {tid}", 404)
        raw = trow.get("assets_dir")
        p = Path(str(raw)) if raw else (self.data_dir / "tasks" / tid / "assets")
        p.mkdir(parents=True, exist_ok=True)
        return Path(os.path.realpath(p))

    def _unique_dest_path(self, base_dir: Path, filename: str, content_sha256: str | None = None) -> Path:
        base_dir.mkdir(parents=True, exist_ok=True)
        cand = base_dir / filename
        if not cand.exists():
            return cand
        if content_sha256 and cand.is_file():
            _, ex_sha, _ = compute_file_hashes(cand)
            if ex_sha == content_sha256:
                return cand
        stem = Path(filename).stem
        ext = Path(filename).suffix
        idx = 2
        while True:
            alt = base_dir / f"{stem}_v{idx}{ext}"
            if not alt.exists():
                return alt
            idx += 1

    def _register_file_as_asset(
        self,
        *,
        file_path: Path,
        task_id: str = STUDIO_WORKSPACE_TASK_ID,
        category: str = "portrait",
        asset_usage_role: str = "",
        role_key: str = "",
        short_alias: str = "",
        version_group_id: str = "",
        version_num: int | None = None,
        is_starred: bool = False,
        parent_asset_ids: list[str] | None = None,
        gen_meta: dict[str, Any] | None = None,
        asset_id: str | None = None,
    ) -> dict[str, Any]:
        """Inspect saved file specs and persist to media_assets (never modifies task project_config.json)."""
        real_p = Path(os.path.realpath(file_path))
        fbytes, sha256_val, md5_val = compute_file_hashes(real_p)
        spec = inspect_local_media_spec(real_p, category, cfg=self._get_cfg())
        vgroup = str(version_group_id or "").strip()
        if not vgroup:
            vgroup = f"vg_{uuid.uuid4().hex[:10]}"
        eff_vnum = int(version_num) if version_num is not None else self.db.next_asset_version_num(vgroup)
        usage = str(asset_usage_role or "").strip()
        if not usage:
            usage = "voice" if category == "voice" else ("scene" if category == "scene" else "character")

        saved = self.db.create_media_asset(
            {
                "asset_id": asset_id or f"ast_{uuid.uuid4().hex[:12]}",
                "task_id": str(task_id or STUDIO_WORKSPACE_TASK_ID),
                "category": category,
                "role_key": role_key or short_alias,
                "short_alias": short_alias,
                "asset_usage_role": usage,
                "version_group_id": vgroup,
                "version_num": eff_vnum,
                "is_starred": bool(is_starred),
                "parent_asset_ids_json": list(parent_asset_ids or []),
                "gen_meta_json": dict(gen_meta or {}),
                "filename": real_p.name,
                "local_path": str(real_p),
                "file_bytes": fbytes,
                "local_sha256": sha256_val,
                "local_md5": md5_val,
                "mime_type": _guess_mime_type(real_p.name),
                "media_meta_json": spec["media_meta"],
                "spec_ok": spec["spec_ok"],
                "spec_level": spec["spec_level"],
                "spec_issues_json": spec["spec_issues"],
                "sync_status": "local_only",
            }
        )
        all_rows = self.db.list_media_assets(version_group_id=vgroup)
        return self._format_asset_with_versions(saved, {vgroup: all_rows}, include_siblings=True)

    # ==================================================================
    # 2. Global Subject Shelf & Demo Subject Seeding (@Nova / seed-demo)
    # ==================================================================
    def _format_subject_public(self, row: dict[str, Any], all_assets_by_id: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        anchor_ids = _decode_json_field(row.get("anchor_asset_ids_json"), [])
        if not isinstance(anchor_ids, list):
            anchor_ids = []
        anchor_ids = [str(x) for x in anchor_ids if x]

        anchor_assets: list[dict[str, Any]] = []
        for aid in anchor_ids:
            arow = (all_assets_by_id or {}).get(aid) or self.db.get_media_asset(aid)
            if arow:
                anchor_assets.append(self._format_asset_with_versions(arow))

        voice_id = str(row.get("default_voice_asset_id") or "").strip()
        voice_asset = None
        if voice_id:
            vrow = (all_assets_by_id or {}).get(voice_id) or self.db.get_media_asset(voice_id)
            if vrow:
                voice_asset = self._format_asset_with_versions(vrow)

        short_name = str(row.get("short_name") or "").strip().lstrip("@")
        return {
            "subject_id": str(row.get("subject_id") or ""),
            "short_name": short_name,
            "at_tag": f"@{short_name}" if short_name else "",
            "subject_type": str(row.get("subject_type") or "person"),
            "anchor_asset_ids": anchor_ids,
            "anchor_assets": anchor_assets,
            "default_voice_asset_id": voice_id or None,
            "default_voice_asset": voice_asset,
            "identity_desc_en": str(row.get("identity_desc_en") or ""),
            "retention_rule_en": str(row.get("retention_rule_en") or ""),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }

    def list_subjects(self) -> dict[str, Any]:
        rows = self.db.list_subjects()
        all_assets = {str(a["asset_id"]): a for a in self.db.list_media_assets()}
        return {"subjects": [self._format_subject_public(r, all_assets) for r in rows]}

    def upsert_subject(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise StudioError("invalid_payload", "Request body must be a JSON object", 422)
        short_name = str(payload.get("short_name") or "").strip().lstrip("@")
        if not short_name:
            raise StudioError("missing_short_name", "Subject short_name (e.g., Nova) cannot be empty", 422)
        stype = str(payload.get("subject_type") or "person").strip().lower()
        if stype not in ("person", "scene", "prop", "style"):
            raise StudioError("invalid_subject_type", f"Unsupported subject_type: {stype}", 422)

        anchor_ids = payload.get("anchor_asset_ids")
        if anchor_ids is not None:
            if not isinstance(anchor_ids, list):
                raise StudioError("invalid_anchor_asset_ids", "anchor_asset_ids must be a list", 422)
            for aid in anchor_ids:
                if aid and not self.db.get_media_asset(str(aid)):
                    raise StudioError("anchor_asset_not_found", f"Anchor asset not found: {aid}", 404)

        voice_id = payload.get("default_voice_asset_id")
        if voice_id:
            if not self.db.get_media_asset(str(voice_id)):
                raise StudioError("voice_asset_not_found", f"Default voice asset not found: {voice_id}", 404)

        saved = self.db.upsert_subject(
            {
                "subject_id": payload.get("subject_id"),
                "short_name": short_name,
                "subject_type": stype,
                "anchor_asset_ids": anchor_ids,
                "default_voice_asset_id": str(voice_id or "") if "default_voice_asset_id" in payload else None,
                "identity_desc_en": payload.get("identity_desc_en", ""),
                "retention_rule_en": payload.get("retention_rule_en", ""),
            }
        )
        self._notify_change()
        return {"ok": True, "subject": self._format_subject_public(saved)}

    def seed_demo_subject(self, *, samples_dir_override: str | Path | None = None) -> dict[str, Any]:
        """Idempotently seed the @Nova demo subject with face + full-body anchors, voice WAV, and retention rule."""
        with self._lock:
            ws_assets_dir = self._task_assets_dir(STUDIO_WORKSPACE_TASK_ID)
            voice_dir = ws_assets_dir / "voice"
            voice_dir.mkdir(parents=True, exist_ok=True)

            cfg = self._get_cfg()
            samples_dir = (
                Path(samples_dir_override)
                if samples_dir_override is not None
                else Path(resolve_studio_samples_dir(self.data_dir, cfg))
            )
            demo_cfg_p = Path(resolve_sample_demo_config(cfg, project_dir=str(self.project_dir)))
            search_dirs = [
                samples_dir,
                demo_cfg_p.parent / "assets",
                demo_cfg_p.parent,
                ws_assets_dir,
            ]

            def _ensure_seed_file(fname: str, dest_dir: Path, kind: str) -> Path:
                dest = dest_dir / fname
                for sd in search_dirs:
                    if os.path.normcase(os.path.abspath(sd)) == os.path.normcase(os.path.abspath(dest_dir)):
                        continue
                    for cand in (sd / "inputs" / fname, sd / fname, sd / "voice" / fname, sd / "images" / fname):
                        if cand.is_file() and cand.stat().st_size > 0:
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            if not dest.is_file() or compute_file_hashes(cand)[1] != compute_file_hashes(dest)[1]:
                                shutil.copy2(cand, dest)
                            return dest
                if dest.is_file() and dest.stat().st_size > 0:
                    return dest
                if kind == "face":
                    _render_pop_placeholder_png(
                        dest,
                        width=1440,
                        height=2560,
                        title="NOVA FACE ANCHOR",
                        subtitle="01-nova-host-face.png (9:16 portrait)",
                        seed=2026120101,
                        version_num=1,
                        accent_rgb=(255, 210, 63),
                    )
                elif kind == "full":
                    _render_pop_placeholder_png(
                        dest,
                        width=1440,
                        height=2560,
                        title="NOVA FULL BODY ANCHOR",
                        subtitle="01-nova-host-full.png (9:16 full body)",
                        seed=2026120102,
                        version_num=1,
                        accent_rgb=(255, 107, 157),
                    )
                else:
                    _create_silent_or_tone_wav(dest, duration_sec=3.0, sample_rate=32000)
                return dest

            face_p = _ensure_seed_file("01-nova-host-face.png", ws_assets_dir, "face")
            full_p = _ensure_seed_file("01-nova-host-full.png", ws_assets_dir, "full")
            voice_p = _ensure_seed_file("nova_voice_seed.wav", voice_dir, "voice")

            def _upsert_seed_asset(
                aid: str,
                fpath: Path,
                cat: str,
                usage_role: str,
                role_key: str,
                alias: str,
                vgroup: str,
            ) -> dict[str, Any]:
                existing = self.db.get_media_asset(aid)
                if existing and Path(str(existing.get("local_path") or "")).is_file():
                    _, cur_sha, _ = compute_file_hashes(fpath)
                    if str(existing.get("local_sha256") or "") == cur_sha:
                        return self._format_asset_with_versions(existing)
                    fbytes, sha256_val, md5_val = compute_file_hashes(fpath)
                    spec = inspect_local_media_spec(fpath, cat, cfg=self._get_cfg())
                    updated_row = self.db.update_media_asset(
                        aid,
                        local_path=str(os.path.realpath(fpath)),
                        file_bytes=fbytes,
                        local_sha256=sha256_val,
                        local_md5=md5_val,
                        media_meta_json=spec["media_meta"],
                        spec_ok=spec["spec_ok"],
                        spec_level=spec["spec_level"],
                        spec_issues_json=spec["spec_issues"],
                    )
                    return self._format_asset_with_versions(updated_row or existing)
                return self._register_file_as_asset(
                    asset_id=aid,
                    file_path=fpath,
                    task_id=STUDIO_WORKSPACE_TASK_ID,
                    category=cat,
                    asset_usage_role=usage_role,
                    role_key=role_key,
                    short_alias=alias,
                    version_group_id=vgroup,
                    version_num=1,
                    is_starred=True,
                    gen_meta={"seeded": "demo_subject_anchor"},
                )

            face_asset = _upsert_seed_asset(
                "ast_nova_face_v1",
                face_p,
                "portrait",
                "character",
                "A_FACE",
                "NovaFace",
                "vg_nova_face",
            )
            full_asset = _upsert_seed_asset(
                "ast_nova_full_v1",
                full_p,
                "portrait",
                "character",
                "A_FULL",
                "NovaFull",
                "vg_nova_full",
            )
            voice_asset = _upsert_seed_asset(
                "ast_nova_voice_seed",
                voice_p,
                "voice",
                "voice",
                "A_2",
                "NovaVoice",
                "vg_nova_voice",
            )

            subj_row = self.db.upsert_subject(
                {
                    "subject_id": DEMO_SUBJECT_ID,
                    "short_name": DEMO_SHORT_NAME,
                    "subject_type": "person",
                    "anchor_asset_ids": [face_asset["asset_id"], full_asset["asset_id"]],
                    "default_voice_asset_id": voice_asset["asset_id"],
                    "identity_desc_en": DEMO_IDENTITY_EN,
                    "retention_rule_en": DEMO_RETENTION_EN,
                }
            )
            self._notify_change()
            return {
                "ok": True,
                "subject": self._format_subject_public(subj_row),
                "seeded_assets": [face_asset, full_asset, voice_asset],
            }

    # ==================================================================
    # 3. Studio Assets Query, Upload, Streaming, Starring & Candidate Pool
    # ==================================================================
    def list_studio_assets(
        self,
        *,
        task_id: str | None = None,
        usage_role: str | None = None,
        starred_only: bool = False,
        collapse_versions: bool = False,
    ) -> dict[str, Any]:
        eff_tid = str(task_id).strip() if task_id is not None and str(task_id).strip() else None
        if eff_tid:
            self.drive.sync_task_local_assets(eff_tid)
        self.drive.sync_task_local_assets(STUDIO_WORKSPACE_TASK_ID)

        all_rows = self.drive._dedupe_assets_by_key(self.db.list_media_assets())
        vgroups = self._build_version_index(all_rows)
        subjects_raw = self.db.list_subjects()
        anchor_id_set: set[str] = set()
        for s in subjects_raw:
            for aid in _decode_json_field(s.get("anchor_asset_ids_json"), []) or []:
                anchor_id_set.add(str(aid))
            if s.get("default_voice_asset_id"):
                anchor_id_set.add(str(s["default_voice_asset_id"]))

        if eff_tid and eff_tid != STUDIO_WORKSPACE_TASK_ID:
            scoped_rows = [
                r
                for r in all_rows
                if str(r.get("task_id") or "") in (eff_tid, STUDIO_WORKSPACE_TASK_ID)
                or str(r.get("asset_id") or "") in anchor_id_set
            ]
        elif eff_tid == STUDIO_WORKSPACE_TASK_ID:
            scoped_rows = [
                r
                for r in all_rows
                if str(r.get("task_id") or "") == STUDIO_WORKSPACE_TASK_ID
                or str(r.get("asset_id") or "") in anchor_id_set
            ]
        else:
            scoped_rows = list(all_rows)

        if usage_role:
            ur = str(usage_role).strip().lower()
            scoped_rows = [
                r for r in scoped_rows if str(r.get("asset_usage_role") or "").lower() == ur or str(r.get("category") or "").lower() == ur
            ]
        if starred_only:
            scoped_rows = [r for r in scoped_rows if bool(r.get("is_starred"))]

        formatted = [self._format_asset_with_versions(r, vgroups, include_siblings=True) for r in scoped_rows]

        # Group by version_groups so the UI renders v1 | v2 | v3 starred fold cards
        group_cards: list[dict[str, Any]] = []
        seen_vg: set[str] = set()
        collapsed_assets: list[dict[str, Any]] = []
        for item in formatted:
            vg = item["version_group_id"]
            if not vg:
                collapsed_assets.append(item)
                continue
            if vg in seen_vg:
                continue
            seen_vg.add(vg)
            grp_items = [x for x in formatted if x["version_group_id"] == vg]
            grp_items.sort(key=lambda x: (int(x.get("version_num") or 1), str(x.get("created_at") or "")))
            starred_hit = [x for x in grp_items if x.get("is_starred")]
            primary = starred_hit[-1] if starred_hit else grp_items[-1]
            collapsed_assets.append(primary)
            group_cards.append(
                {
                    "version_group_id": vg,
                    "active_asset_id": primary["asset_id"],
                    "active_asset": primary,
                    "version_count": len(grp_items),
                    "versions": grp_items,
                }
            )

        all_by_id = {str(a["asset_id"]): a for a in all_rows}
        subjects_pub = [self._format_subject_public(s, all_by_id) for s in subjects_raw]
        return {
            "workspace_task_id": STUDIO_WORKSPACE_TASK_ID,
            "task_id": eff_tid,
            "assets": collapsed_assets if collapse_versions else formatted,
            "all_assets": formatted,
            "version_groups": group_cards,
            "subjects": subjects_pub,
        }

    def build_task_candidate_pool(
        self,
        task_id: str,
        *,
        cfg: dict[str, Any] | None = None,
        assets_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build merged candidate pool for shot editor: task input_assets + task media_assets + studio_workspace + global subjects."""
        data = self.list_studio_assets(task_id=task_id)
        if cfg is None:
            trow = self.db.get_task(task_id)
            if trow and trow.get("config_path") and Path(str(trow["config_path"])).is_file():
                cfg = load_json_utf8(Path(str(trow["config_path"])))
            else:
                cfg = {}
        if assets_info is None:
            assets_dir = self._task_assets_dir(task_id)
            assets_info = inspect_config_assets(cfg, assets_dir)

        return {
            "task_id": task_id,
            "workspace_task_id": STUDIO_WORKSPACE_TASK_ID,
            "input_images": assets_info.get("available_images") or [],
            "input_voice_seeds": assets_info.get("available_voice_seeds") or [],
            "media_assets": data["assets"],
            "version_groups": data["version_groups"],
            "subjects": data["subjects"],
        }

    def upload_studio_asset(
        self,
        *,
        filename: str,
        content: bytes,
        task_id: str | None = None,
        category: str = "portrait",
        asset_usage_role: str = "",
        short_alias: str = "",
        version_group_id: str = "",
    ) -> dict[str, Any]:
        """Upload asset into workspace or task directory and persist only to media_assets (never alters approved configs)."""
        tid = str(task_id or STUDIO_WORKSPACE_TASK_ID).strip() or STUDIO_WORKSPACE_TASK_ID
        raw_fn = Path(str(filename or "")).name.strip()
        ext = validate_upload_extension(raw_fn)
        cat = str(category or "").strip().lower() or ("voice" if ext == ".wav" else "portrait")
        if cat not in ("portrait", "scene", "voice", "raw_original"):
            raise StudioError("invalid_asset_category", f"Unsupported upload category: {cat}", 422)
        if not content:
            raise StudioError("empty_file", "Empty file uploads are not allowed", 422)

        assets_dir = self._task_assets_dir(tid)
        sub_dir = (
            assets_dir / "voice"
            if cat == "voice"
            else (assets_dir / "raw_original" if cat == "raw_original" else assets_dir)
        )
        content_sha = compute_sha256_bytes(content)
        dest = self._unique_dest_path(sub_dir, raw_fn, content_sha256=content_sha)
        _atomic_write_bytes(dest, content)

        asset_pub = self._register_file_as_asset(
            file_path=dest,
            task_id=tid,
            category=cat,
            asset_usage_role=asset_usage_role,
            role_key=short_alias,
            short_alias=short_alias,
            version_group_id=version_group_id,
            gen_meta={"source": "studio_local_upload"},
        )
        self._notify_change()
        return {"ok": True, "asset": asset_pub}

    def resolve_asset_file_path(self, asset_id: str) -> tuple[Path, str]:
        aid = str(asset_id or "").strip()
        if not aid or not _SAFE_TOKEN_RE.match(aid):
            raise StudioError("invalid_asset_id", f"Invalid asset_id: {asset_id}", 400)
        row = self.db.get_media_asset(aid)
        if not row or not row.get("local_path"):
            raise StudioError("asset_not_found", f"Asset not found: {aid}", 404)
        cand = Path(os.path.realpath(str(row["local_path"])))
        allowed_roots = [
            Path(os.path.realpath(self.data_dir)),
            Path(os.path.realpath(resolve_studio_samples_dir(self.data_dir, self._get_cfg()))),
        ]
        inside = False
        for root in allowed_roots:
            try:
                if os.path.commonpath([str(root), str(cand)]) == str(root) and cand != root:
                    inside = True
                    break
            except ValueError:
                continue
        if not inside:
            raise StudioError("path_traversal_denied", "Asset file path escapes allowed directory", 403)
        if not cand.is_file():
            raise StudioError("asset_file_missing", f"Local asset file not found: {cand.name}", 404)
        return cand, _guess_mime_type(cand.name)

    def star_asset(self, asset_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        cur = self.db.get_media_asset(asset_id)
        if not cur:
            raise StudioError("asset_not_found", f"Asset not found: {asset_id}", 404)
        if "starred" in payload and payload["starred"] is not None:
            starred = _parse_bool(payload["starred"], True)
        else:
            starred = not bool(cur.get("is_starred"))
        exclusive = _parse_bool(payload.get("exclusive"), True)
        updated = self.db.star_media_asset(asset_id, starred=starred, exclusive_in_group=exclusive)
        vg = str((updated or {}).get("version_group_id") or "").strip()
        grp_rows = self.db.list_media_assets(version_group_id=vg) if vg else ([updated] if updated else [])
        vmap = {vg: grp_rows} if vg else {}
        asset_pub = self._format_asset_with_versions(updated or cur, vmap, include_siblings=True)
        self._notify_change()
        return {
            "ok": True,
            "asset": asset_pub,
            "group_versions": asset_pub.get("versions") or [asset_pub],
        }

    # ==================================================================
    # 4. Dual-Track @ Prompt Compiler (h3_image / external_image / h3_video_ref2va)
    # ==================================================================
    def _resolve_at_tokens(
        self,
        raw_prompt: str,
        explicit_refs: list[Any] | None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve @mentions in raw_prompt and explicit at_refs into ordered image refs, audio refs, and subject definitions."""
        subjects = self.db.list_subjects()
        subj_by_id = {str(s["subject_id"]): s for s in subjects}
        subj_by_name = {str(s["short_name"]).strip().lower(): s for s in subjects if s.get("short_name")}

        all_assets = self.drive._dedupe_assets_by_key(self.db.list_media_assets())
        # Prefer assets belonging to the active task, starred versions, and latest versions
        eff_tid = str(task_id or STUDIO_WORKSPACE_TASK_ID)
        all_assets.sort(
            key=lambda a: (
                1 if str(a.get("task_id") or "") == eff_tid else 0,
                1 if a.get("is_starred") else 0,
                int(a.get("version_num") or 1),
                str(a.get("updated_at") or ""),
            ),
            reverse=True,
        )
        asset_by_id = {str(a["asset_id"]): a for a in all_assets}

        def _find_asset_by_token(tok: str) -> dict[str, Any] | None:
            clean = tok.strip().lstrip("@")
            if not clean:
                return None
            if clean in asset_by_id:
                return asset_by_id[clean]
            low = clean.lower()
            for a in all_assets:
                if str(a.get("short_alias") or "").strip().lower() == low:
                    return a
            for a in all_assets:
                if str(a.get("role_key") or "").strip().lower() == low:
                    return a
            for a in all_assets:
                fn = str(a.get("filename") or "")
                if fn.lower() == low or Path(fn).stem.lower() == low:
                    return a
            return None

        # Extract /slash commands
        slash_applied: list[str] = []
        low_prompt = str(raw_prompt or "").lower()
        for tok, canonical in _SLASH_SYNONYMS.items():
            if tok.lower() in low_prompt and canonical not in slash_applied:
                slash_applied.append(canonical)

        # Merge explicit references and inline @mentions preserving appearance order
        ordered_specs: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        for item in explicit_refs or []:
            if isinstance(item, dict):
                sid = str(item.get("subject_id") or "").strip()
                aid = str(item.get("asset_id") or "").strip()
                tok = str(item.get("token") or item.get("short_name") or item.get("at") or "").strip().lstrip("@")
                role_hint = str(item.get("role") or item.get("usage") or "").strip().lower()
                if sid and f"subj:{sid}" not in seen_keys and sid in subj_by_id:
                    seen_keys.add(f"subj:{sid}")
                    ordered_specs.append({"kind": "subject", "subject": subj_by_id[sid], "role_hint": role_hint})
                elif aid and f"ast:{aid}" not in seen_keys and aid in asset_by_id:
                    seen_keys.add(f"ast:{aid}")
                    ordered_specs.append({"kind": "asset", "asset": asset_by_id[aid], "role_hint": role_hint})
                elif tok:
                    s_hit = subj_by_name.get(tok.lower()) or subj_by_id.get(tok)
                    if s_hit and f"subj:{s_hit['subject_id']}" not in seen_keys:
                        seen_keys.add(f"subj:{s_hit['subject_id']}")
                        ordered_specs.append({"kind": "subject", "subject": s_hit, "role_hint": role_hint})
                    else:
                        a_hit = _find_asset_by_token(tok)
                        if a_hit and f"ast:{a_hit['asset_id']}" not in seen_keys:
                            seen_keys.add(f"ast:{a_hit['asset_id']}")
                            ordered_specs.append({"kind": "asset", "asset": a_hit, "role_hint": role_hint})
            elif isinstance(item, str) and item.strip():
                tok = item.strip().lstrip("@")
                s_hit = subj_by_name.get(tok.lower()) or subj_by_id.get(tok)
                if s_hit and f"subj:{s_hit['subject_id']}" not in seen_keys:
                    seen_keys.add(f"subj:{s_hit['subject_id']}")
                    ordered_specs.append({"kind": "subject", "subject": s_hit, "role_hint": ""})
                else:
                    a_hit = _find_asset_by_token(tok)
                    if a_hit and f"ast:{a_hit['asset_id']}" not in seen_keys:
                        seen_keys.add(f"ast:{a_hit['asset_id']}")
                        ordered_specs.append({"kind": "asset", "asset": a_hit, "role_hint": ""})

        for m in _AT_MENTION_RE.finditer(str(raw_prompt or "")):
            tok = m.group(1).strip()
            s_hit = subj_by_name.get(tok.lower()) or subj_by_id.get(tok)
            if s_hit:
                if f"subj:{s_hit['subject_id']}" not in seen_keys:
                    seen_keys.add(f"subj:{s_hit['subject_id']}")
                    ordered_specs.append({"kind": "subject", "subject": s_hit, "role_hint": ""})
                continue
            a_hit = _find_asset_by_token(tok)
            if a_hit and f"ast:{a_hit['asset_id']}" not in seen_keys:
                seen_keys.add(f"ast:{a_hit['asset_id']}")
                ordered_specs.append({"kind": "asset", "asset": a_hit, "role_hint": ""})

        image_bindings: list[dict[str, Any]] = []
        audio_bindings: list[dict[str, Any]] = []
        subject_defs: list[dict[str, Any]] = []
        seen_img_aids: set[str] = set()
        seen_aud_aids: set[str] = set()

        subj_seq = 0
        for spec in ordered_specs:
            if spec["kind"] == "subject":
                srow = spec["subject"]
                subj_seq += 1
                stag = f"<Subject {subj_seq}>"
                pic_tags: list[str] = []
                anchor_ids = _decode_json_field(srow.get("anchor_asset_ids_json"), []) or []
                for idx_a, aid in enumerate(anchor_ids):
                    arow = asset_by_id.get(str(aid)) or self.db.get_media_asset(str(aid))
                    if not arow or str(arow["asset_id"]) in seen_img_aids:
                        continue
                    seen_img_aids.add(str(arow["asset_id"]))
                    p_idx = len(image_bindings) + 1
                    ptag = f"<Picture {p_idx}>"
                    pic_tags.append(ptag)
                    image_bindings.append(
                        {
                            "index": p_idx,
                            "pic_tag": ptag,
                            "subject_tag": stag,
                            "subject_id": str(srow["subject_id"]),
                            "subject_name": str(srow["short_name"]),
                            "asset_id": str(arow["asset_id"]),
                            "filename": str(arow["filename"]),
                            "local_path": str(arow.get("local_path") or ""),
                            "role": "face_anchor" if idx_a == 0 else "full_body_anchor",
                            "thumb_url": f"/api/studio/assets/{arow['asset_id']}/file",
                        }
                    )
                aud_tag: str | None = None
                vid = str(srow.get("default_voice_asset_id") or "").strip()
                if vid and vid not in seen_aud_aids:
                    vrow = asset_by_id.get(vid) or self.db.get_media_asset(vid)
                    if vrow:
                        seen_aud_aids.add(vid)
                        a_idx = len(audio_bindings) + 1
                        aud_tag = f"<Audio {a_idx}>"
                        audio_bindings.append(
                            {
                                "index": a_idx,
                                "audio_tag": aud_tag,
                                "subject_tag": stag,
                                "subject_id": str(srow["subject_id"]),
                                "asset_id": str(vrow["asset_id"]),
                                "filename": str(vrow["filename"]),
                                "local_path": str(vrow.get("local_path") or ""),
                            }
                        )
                subject_defs.append(
                    {
                        "subject_seq": subj_seq,
                        "subject_tag": stag,
                        "subject_id": str(srow["subject_id"]),
                        "short_name": str(srow["short_name"]),
                        "subject_type": str(srow.get("subject_type") or "person"),
                        "pic_tags": pic_tags,
                        "audio_tag": aud_tag,
                        "identity_desc_en": str(srow.get("identity_desc_en") or DEMO_IDENTITY_EN),
                        "retention_rule_en": str(srow.get("retention_rule_en") or DEMO_RETENTION_EN),
                    }
                )
            else:
                arow = spec["asset"]
                aid_s = str(arow["asset_id"])
                cat = str(arow.get("category") or "").lower()
                ext = Path(str(arow.get("filename") or "")).suffix.lower()
                role_hint = spec.get("role_hint") or str(arow.get("asset_usage_role") or "").lower()
                if cat == "voice" or ext == ".wav" or role_hint == "voice":
                    if aid_s not in seen_aud_aids:
                        seen_aud_aids.add(aid_s)
                        a_idx = len(audio_bindings) + 1
                        audio_bindings.append(
                            {
                                "index": a_idx,
                                "audio_tag": f"<Audio {a_idx}>",
                                "subject_tag": "<Subject 1>",
                                "subject_id": None,
                                "asset_id": aid_s,
                                "filename": str(arow["filename"]),
                                "local_path": str(arow.get("local_path") or ""),
                            }
                        )
                else:
                    if aid_s not in seen_img_aids:
                        seen_img_aids.add(aid_s)
                        p_idx = len(image_bindings) + 1
                        ptag = f"<Picture {p_idx}>"
                        eff_role = role_hint or ("scene" if cat == "scene" else "character")
                        stag_for_img: str | None = None
                        if eff_role in ("character", "person", "subject") and not subject_defs:
                            subj_seq += 1
                            stag_for_img = f"<Subject {subj_seq}>"
                            subject_defs.append(
                                {
                                    "subject_seq": subj_seq,
                                    "subject_tag": stag_for_img,
                                    "subject_id": None,
                                    "short_name": str(arow.get("short_alias") or Path(str(arow["filename"])).stem),
                                    "subject_type": "person",
                                    "pic_tags": [ptag],
                                    "audio_tag": None,
                                    "identity_desc_en": "the person shown in the reference portrait",
                                    "retention_rule_en": "facial identity and hairstyle are preserved while studio background is not copied",
                                }
                            )
                        image_bindings.append(
                            {
                                "index": p_idx,
                                "pic_tag": ptag,
                                "subject_tag": stag_for_img,
                                "subject_id": None,
                                "subject_name": str(arow.get("short_alias") or ""),
                                "asset_id": aid_s,
                                "filename": str(arow["filename"]),
                                "local_path": str(arow.get("local_path") or ""),
                                "role": eff_role,
                                "thumb_url": f"/api/studio/assets/{aid_s}/file",
                            }
                        )

        return {
            "image_bindings": image_bindings,
            "audio_bindings": audio_bindings,
            "subject_defs": subject_defs,
            "slash_commands": slash_applied,
        }

    def _try_vertex_compile(self, system_instruction: str, user_prompt: str) -> str | None:
        """Attempt structured English compilation via Vertex AI (us-central1); return None silently to fall back locally."""
        vcfg = resolve_vertex_ai_config(self._get_cfg())
        if not vcfg["enabled"]:
            return None
        url = (
            f"https://{vcfg['host']}/v1/publishers/google/models/"
            f"{vcfg['model']}:generateContent?key={vcfg['api_key']}"
        )
        body = {
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 1024},
        }
        try:
            if callable(self._vertex_requester):
                resp_obj = self._vertex_requester(url, body, float(vcfg["timeout_sec"]))
            else:
                req = urllib.request.Request(
                    url,
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=float(vcfg["timeout_sec"])) as resp:
                    resp_obj = json.loads(resp.read().decode("utf-8"))
            for cand in resp_obj.get("candidates") or []:
                for part in (cand.get("content") or {}).get("parts") or []:
                    txt = part.get("text")
                    if isinstance(txt, str) and txt.strip():
                        return txt.strip()
        except Exception as exc:
            # Never log URLs containing API keys
            log.warning("Vertex AI compiler falling back to local structured compiler (%s)", type(exc).__name__)
        return None

    def compile_prompt(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Entry point for dual-track image and 6-part video @ prompt compiler."""
        if not isinstance(payload, dict):
            raise StudioError("invalid_payload", "Request body must be a JSON object", 422)

        target = str(payload.get("target") or "h3_image").strip().lower()
        if target not in ("h3_image", "external_image", "h3_video_ref2va"):
            raise StudioError(
                "invalid_compile_target",
                f"Unsupported compile target={target!r} (expected h3_image, external_image, or h3_video_ref2va)",
                422,
            )

        raw_prompt = str(payload.get("raw_prompt") or "").strip()
        at_refs = payload.get("at_refs") if isinstance(payload.get("at_refs"), list) else []
        task_id = str(payload.get("task_id") or STUDIO_WORKSPACE_TASK_ID).strip()
        width = align_to_32(payload.get("width"), 1440)
        height = align_to_32(payload.get("height"), 2560)

        resolved = self._resolve_at_tokens(raw_prompt, at_refs, task_id=task_id)
        img_bindings = resolved["image_bindings"]
        aud_bindings = resolved["audio_bindings"]
        subj_defs = resolved["subject_defs"]
        slash_cmds = resolved["slash_commands"]
        intent_en = _extract_intent_en(raw_prompt)
        allow_cyber = bool(payload.get("allow_cyber") is True or _CYBER_INTENT_RE.search(raw_prompt))

        # ----------------------------------------------------------
        # Track A: Remote GPU Image Gen (single-paragraph English Picture + Subject trilogy + sanitizer)
        # ----------------------------------------------------------
        if target == "h3_image":
            # 1) Reference & Subject Trilogy Part 1
            part1_clauses: list[str] = []
            for sd in subj_defs:
                ptags = " and ".join(sd["pic_tags"]) if sd["pic_tags"] else "the reference portrait"
                part1_clauses.append(
                    f"In reference to {ptags}, {sd['subject_tag']} is {sd['identity_desc_en']}, "
                    f"where {sd['retention_rule_en']}"
                )
            for ib in img_bindings:
                if ib["subject_tag"] is None:
                    if ib["role"] == "first_frame":
                        part1_clauses.append(f"{ib['pic_tag']} serves as the structural composition anchor")
                    elif ib["role"] == "style":
                        part1_clauses.append(f"{ib['pic_tag']} provides the color palette and lighting mood reference")
                    else:
                        part1_clauses.append(
                            f"{ib['pic_tag']} establishes the real-world environment layout, background depth, and ambient lighting"
                        )
            if not part1_clauses:
                part1_clauses.append("A single-subject live-action portrait")

            # 2) Trilogy Part 2: Scene, Action, Outfit & Slash Grid Directives
            lead_tag = subj_defs[0]["subject_tag"] if subj_defs else "The subject"
            grid_clause = ""
            if "/grid2x2" in slash_cmds:
                grid_clause = (
                    " Arranged as a clean 2x2 four-panel storyboard contact sheet with thin crisp dividers, "
                    f"showing {lead_tag} with consistent identity and outfit across four sequential camera framings."
                )
            elif "/grid3x3" in slash_cmds:
                grid_clause = (
                    " Arranged as a clean 3x3 nine-panel multi-angle photography sheet, "
                    f"capturing {lead_tag} with identical facial features and wardrobe from nine distinct camera angles."
                )
            part2 = f"{lead_tag} is depicted {intent_en}.{grid_clause}"

            # 3) Trilogy Part 3: Clean Live-Action Photography Spec (zero forbidden 16MP terms)
            skin_clause = (
                "authentic unretouched human skin under soft natural daylight, zero plastic smoothing, "
                if "/real_skin" in slash_cmds
                else "authentic natural skin tone and realistic fabric weave, "
            )
            part3 = (
                f"Captured as high-resolution live-action photography ({width}x{height}), "
                f"{skin_clause}balanced directional lighting, natural depth of field, "
                "and a clean frame with no text, no subtitles, no logos, and no watermarks."
            )
            local_draft = f"{'. '.join(part1_clauses)}. {part2} {part3}"
            # Include raw ASCII probe tokens so the sanitizer captures any pasted forbidden keywords
            raw_ascii_probe = " ".join(re.findall(r"[A-Za-z0-9][A-Za-z0-9 \-]*", raw_prompt))
            draft_for_clean = f"{local_draft} {raw_ascii_probe}".strip() if raw_ascii_probe else local_draft

            vertex_text = self._try_vertex_compile(
                system_instruction=(
                    "You are an expert prompt compiler for high-resolution studio image generation. "
                    "Output EXACTLY ONE single paragraph in English with NO line breaks and NO bullet lists, "
                    "following the Picture + Subject trilogy: (1) <Picture N> & <Subject M> identity/environment mapping, "
                    "(2) concrete outfit, pose, and scene composition, (3) natural live-action lighting. "
                    "NEVER use matte skin, fine pores, peach fuzz, Kodak, cyber, 2088, or holographic."
                ),
                user_prompt=f"User request: {raw_prompt}\nStructured baseline: {local_draft}",
            )
            backend_used = "vertex_ai" if vertex_text else "local_structured"
            source_text = f"{vertex_text} {raw_ascii_probe}" if vertex_text else draft_for_clean
            # Record stripped hits across raw probe tokens while keeping the compiled body clean
            _, probe_hits = sanitize_h3_image_prompt(source_text, allow_cyber=allow_cyber)
            compiled, body_hits = sanitize_h3_image_prompt(vertex_text or local_draft, allow_cyber=allow_cyber)
            all_stripped = list(dict.fromkeys(body_hits + probe_hits))

            return {
                "ok": True,
                "target": "h3_image",
                "compiler_backend": backend_used,
                "compiled_prompt": compiled,
                "stripped_forbidden_terms": all_stripped,
                "resolved_refs": img_bindings,
                "ref_images": [b["filename"] for b in img_bindings],
                "ref_audios": [],
                "slash_commands_applied": slash_cmds,
                "warnings": [],
            }

        # ----------------------------------------------------------
        # Track B: Standalone external single-frame template (strictly isolated from h3_image)
        # ----------------------------------------------------------
        if target == "external_image":
            subj_clause = (
                f"Single-person portrait of {subj_defs[0]['identity_desc_en']} ({intent_en})"
                if subj_defs
                else f"Live-action reference photograph ({intent_en})"
            )
            ext_prompt = (
                f"Vertical 9:16 aspect ratio (recommended 1440x2560), {subj_clause}. "
                "Authentic natural daylight live-action photography, natural matte skin texture, "
                "visible skin pores, zero plastic skin smoothing, realistic clothing folds and clean natural lighting. "
                "Strictly a single unified camera frame: NO collage, NO split-screen, NO multi-view turnaround sheet. "
                "Strictly NO text, NO store signage, NO price tags, NO subtitles, NO watermarks, and NO logos."
            )
            return {
                "ok": True,
                "target": "external_image",
                "compiler_backend": "local_external_template",
                "compiled_prompt": ext_prompt,
                "stripped_forbidden_terms": [],
                "resolved_refs": img_bindings,
                "ref_images": [b["filename"] for b in img_bindings],
                "ref_audios": [],
                "slash_commands_applied": slash_cmds,
                "warnings": [],
            }

        # ----------------------------------------------------------
        # Track C: Ref2VA 6-part video prompt (enforces strict 422 limit above 3 ref images)
        # ----------------------------------------------------------
        if len(img_bindings) > MAX_REF_IMAGES_PER_SHOT:
            raise StudioError(
                "too_many_ref_images",
                f"Shot expands to {len(img_bindings)} reference images, exceeding the Ref2VA hard cap of {MAX_REF_IMAGES_PER_SHOT} (reduce scene or subject anchor images)",
                422,
                detail={
                    "count": len(img_bindings),
                    "max": MAX_REF_IMAGES_PER_SHOT,
                    "ref_images": [b["filename"] for b in img_bindings],
                },
            )

        dialogue_text = str(payload.get("dialogue_text") or "").strip()
        lang_tag = str(payload.get("lang_tag") or "[English]").strip() or "[English]"
        if not lang_tag.startswith("["):
            lang_tag = f"[{lang_tag}]"

        # Attach default subject voice only when dialogue is present or audio is explicitly bound
        eff_audios = list(aud_bindings[:2])
        has_audio = len(eff_audios) > 0

        sub_lines: list[str] = []
        ret_lines: list[str] = []
        if subj_defs:
            for sd in subj_defs:
                ptags = " and ".join(sd["pic_tags"]) if sd["pic_tags"] else "<Picture 1>"
                slash_ptags = "/".join(sd["pic_tags"]) if sd["pic_tags"] else "<Picture 1>"
                sub_lines.append(f"{sd['subject_tag']} is {sd['identity_desc_en']} from {ptags}.")
                ret_lines.append(
                    f"{slash_ptags}: fully_preserved - facial features, hairstyle and outfit of {sd['subject_tag']}; "
                    f"{sd['retention_rule_en']}"
                )
        elif img_bindings:
            sub_lines.append(f"<Subject 1> is the subject from {img_bindings[0]['pic_tag']}.")
            ret_lines.append(f"{img_bindings[0]['pic_tag']}: fully_preserved - identity and appearance of <Subject 1>")
        else:
            sub_lines.append("<Subject 1> is the main on-camera host.")
            ret_lines.append("<Subject 1>: consistent live-action appearance throughout the shot")

        for ib in img_bindings:
            if ib["subject_tag"] is None:
                sub_lines.append(f"{ib['pic_tag']} is the environment reference: real-world scene layout and lighting.")
                ret_lines.append(
                    f"{ib['pic_tag']}: partially_preserved - environment layout and lighting; camera framing is not copied"
                )

        for ab in eff_audios:
            sub_lines.append(f"{ab['audio_tag']} is the voice-timbre reference for {ab['subject_tag']} (S1).")
            ret_lines.append(
                f"{ab['audio_tag']}: reference - {ab['subject_tag']} uses ONLY the vocal identity and timbre reference "
                f"in {ab['audio_tag']}; the recording is not the target dialogue and does not lock its delivery."
            )

        summary_tag = "[reference generation + audio reference]" if has_audio else "[reference generation]"
        lead_subj = subj_defs[0]["subject_tag"] if subj_defs else "<Subject 1>"
        if dialogue_text:
            dlg_block = f"<d>{lang_tag}{dialogue_text}</d>"
            action_tail = (
                f"At 00:00.300 {lead_subj} (S1) speaks naturally to the camera, {dlg_block} "
                f"After finishing the line, {lead_subj} closes the lips naturally and holds a warm expression. "
                f"Only {lead_subj} speaks; there is no off-screen voice."
            )
        else:
            action_tail = f"{lead_subj} performs the action smoothly with natural breathing and subtle eye movement."

        six_part_prompt = (
            "subject_definitions:\n"
            + "\n".join(sub_lines)
            + f"\n\nsummary: {summary_tag} A vertical 9:16 live-action shot where {lead_subj} is {intent_en}.\n\n"
            + "retention_analysis:\n"
            + "\n".join(ret_lines)
            + "\n\ndetailed_description: Live-action, balanced natural lighting, natural soft matte skin texture with fine pores, "
            + f"zero plastic smoothing. [Shot 1] Vertical eye-level framing: {lead_subj} ({intent_en}). "
            + f"{action_tail} Clean unobstructed camera frame with clear subject focus throughout.\n\n"
            + "overall_soundscape: Clean natural room tone and subtle ambient sound.\n\n"
            + "non_diegetic_music: N/A"
        )

        binding_parts = [f"{b['pic_tag']}={b['filename']}" for b in img_bindings] + [
            f"{a['audio_tag']}={a['filename']}" for a in eff_audios
        ]
        return {
            "ok": True,
            "target": "h3_video_ref2va",
            "compiler_backend": "local_structured",
            "compiled_prompt": six_part_prompt,
            "stripped_forbidden_terms": [],
            "resolved_refs": img_bindings,
            "resolved_audio_refs": eff_audios,
            "ref_images": [b["filename"] for b in img_bindings],
            "ref_audios": [a["filename"] for a in eff_audios],
            "binding_notes": ", ".join(binding_parts),
            "slash_commands_applied": slash_cmds,
            "warnings": [],
        }

    # ==================================================================
    # 5. Image Generation Batches (Per-batch CCU Approval Gate + Mock/Real Warm-Reuse Execution)
    # ==================================================================
    @staticmethod
    def estimate_image_batch_resources(
        items: list[dict[str, Any]],
        *,
        takeover: bool = False,
        rate_per_hour: float = DEFAULT_G4_RATE_PER_HOUR,
    ) -> dict[str, Any]:
        total_images = 0
        gen_min = 0.0
        base_pixels = 1440.0 * 2560.0
        for it in items:
            w = align_to_32(it.get("width"), 1440)
            h = align_to_32(it.get("height"), 2560)
            seeds = it.get("seeds") if isinstance(it.get("seeds"), list) and it.get("seeds") else [2026111801]
            cnt = len(seeds)
            total_images += cnt
            area_mult = max(0.6, (w * h) / base_pixels)
            gen_min += cnt * 0.45 * area_mult
        boot_min = 0.6 if takeover else 4.2
        if total_images == 0:
            boot_min = 0.0
        est_minutes = round(boot_min + gen_min, 1)
        est_ccu = round((est_minutes / 60.0) * float(rate_per_hour), 2)
        return {
            "item_count": len(items),
            "image_count": total_images,
            "bootstrap_minutes": round(boot_min, 1),
            "gen_minutes": round(gen_min, 1),
            "est_minutes": est_minutes,
            "est_ccu": max(0.05, est_ccu) if total_images > 0 else 0.0,
            "suggested_ccu_cap": max(1.5, round(est_ccu * 1.8, 1)) if total_images > 0 else 1.5,
            "takeover": bool(takeover),
            "is_estimate": True,
            "rate_per_hour": float(rate_per_hour),
        }

    def _format_batch_public(self, row: dict[str, Any]) -> dict[str, Any]:
        items = _decode_json_field(row.get("items_json"), [])
        outputs = _decode_json_field(row.get("outputs_json"), [])
        approval = _decode_json_field(row.get("approval_json"), None)
        takeover_active = bool(self.power and self.power.get_active_takeover_session())
        est = self.estimate_image_batch_resources(items if isinstance(items, list) else [], takeover=takeover_active)
        return {
            "batch_id": str(row["batch_id"]),
            "task_id": str(row.get("task_id") or STUDIO_WORKSPACE_TASK_ID),
            "canvas_id": str(row.get("canvas_id") or "") or None,
            "canvas_node_id": str(row.get("canvas_node_id") or "") or None,
            "title": str(row.get("title") or ""),
            "encoder_profile": str(row.get("encoder_profile") or "shared_heretic_nvfp4"),
            "status": str(row.get("status") or "pending_approval"),
            "phase": str(row.get("phase") or ""),
            "mode": str(row.get("mode") or self.runner_mode),
            "session_name": str(row.get("session_name") or "") or None,
            "is_takeover": bool(row.get("is_takeover")),
            "max_minutes": float(row.get("max_minutes") or 30.0),
            "ccu_cap": row.get("ccu_cap"),
            "pre_balance_ccu": row.get("pre_balance_ccu"),
            "est_minutes": float(row.get("est_minutes") or est["est_minutes"]),
            "est_ccu": float(row.get("est_ccu") or est["est_ccu"]),
            "estimate": est,
            "actual_ccu": row.get("actual_ccu"),
            "actual_ccu_is_estimate": bool(row.get("actual_ccu_is_estimate", True)),
            "items": items if isinstance(items, list) else [],
            "outputs": outputs if isinstance(outputs, list) else [],
            "approval": approval,
            "vram_peak_mib": row.get("vram_peak_mib"),
            "error": str(row.get("error") or "") or None,
            "created_at": row.get("created_at"),
            "started_at": row.get("started_at"),
            "finished_at": row.get("finished_at"),
            "updated_at": row.get("updated_at"),
        }

    @staticmethod
    def _batch_items_sha256(encoder_profile: str, items: list[dict[str, Any]]) -> str:
        canonical = json.dumps(
            {"encoder_profile": encoder_profile, "items": items},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return compute_sha256_bytes(canonical.encode("utf-8"))

    def list_batches(
        self,
        *,
        task_id: str | None = None,
        canvas_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        rows = self.db.list_image_batches(
            task_id=task_id if task_id else None,
            canvas_id=canvas_id if canvas_id else None,
            status=status if status else None,
            limit=limit,
        )
        batches = [self._format_batch_public(r) for r in rows]
        active = next((b for b in batches if b["status"] in ("starting", "running", "stopping")), None)
        return {
            "batches": batches,
            "active_batch": active,
            "presets": STUDIO_IMAGE_PRESETS,
        }

    def create_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise StudioError("invalid_payload", "Request body must be a JSON object", 422)
        tid = str(payload.get("task_id") or STUDIO_WORKSPACE_TASK_ID).strip() or STUDIO_WORKSPACE_TASK_ID
        self._task_assets_dir(tid)

        enc_prof = str(payload.get("encoder_profile") or "shared_heretic_nvfp4").strip()
        if enc_prof not in ("shared_heretic_nvfp4", "official_nvfp4"):
            raise StudioError("invalid_encoder_profile", f"Unsupported encoder profile: {enc_prof}", 422)

        raw_items = payload.get("items")
        if not raw_items and (payload.get("raw_prompt") or payload.get("compiled_prompt") or payload.get("prompt")):
            raw_items = [payload]
        if not isinstance(raw_items, list) or not raw_items:
            raise StudioError("empty_batch_items", "Image batch items cannot be empty", 422)

        try:
            max_minutes = float(payload.get("max_minutes") or 30.0)
        except (TypeError, ValueError) as exc:
            raise StudioError("invalid_max_minutes", "max_minutes must be a positive number", 422) from exc
        if max_minutes <= 0 or max_minutes > 360:
            raise StudioError("invalid_max_minutes", "max_minutes must be in range (0, 360]", 422)

        normalized_items: list[dict[str, Any]] = []
        for idx, raw_it in enumerate(raw_items, start=1):
            if not isinstance(raw_it, dict):
                raise StudioError("invalid_batch_item", f"items[{idx - 1}] must be an object", 422)
            item_id = str(raw_it.get("item_id") or f"item_{idx:02d}").strip()
            raw_p = str(raw_it.get("raw_prompt") or raw_it.get("prompt") or "").strip()
            at_refs = list(raw_it.get("at_refs") or [])
            ref_aids = [str(x) for x in (raw_it.get("ref_asset_ids") or []) if x]
            for aid in ref_aids:
                if aid not in at_refs:
                    at_refs.append(aid)
            w = align_to_32(raw_it.get("width"), 1440)
            h = align_to_32(raw_it.get("height"), 2560)

            comp_res = self.compile_prompt(
                {
                    "target": "h3_image",
                    "raw_prompt": raw_p,
                    "at_refs": at_refs,
                    "task_id": tid,
                    "width": w,
                    "height": h,
                }
            )
            explicit_compiled = str(raw_it.get("compiled_prompt") or "").strip()
            if explicit_compiled:
                final_prompt, stripped = sanitize_h3_image_prompt(
                    explicit_compiled,
                    allow_cyber=bool(_CYBER_INTENT_RE.search(raw_p or explicit_compiled)),
                )
            else:
                final_prompt = comp_res["compiled_prompt"]
                stripped = comp_res["stripped_forbidden_terms"]

            raw_seeds = raw_it.get("seeds")
            if isinstance(raw_seeds, list) and raw_seeds:
                seeds = [int(s) for s in raw_seeds]
            elif raw_it.get("seed") is not None:
                seeds = [int(raw_it["seed"])]
            else:
                seeds = [int(datetime.now(TZ).strftime("%m%d%H%M")) * 10 + idx]

            resolved_aids = [r["asset_id"] for r in comp_res["resolved_refs"]]
            vgroup = str(raw_it.get("version_group_id") or "").strip() or f"vg_{uuid.uuid4().hex[:10]}"
            normalized_items.append(
                {
                    "item_id": item_id,
                    "raw_prompt": raw_p,
                    "compiled_prompt": final_prompt,
                    "stripped_forbidden_terms": stripped,
                    "at_refs": at_refs,
                    "ref_asset_ids": resolved_aids,
                    "ref_filenames": [r["filename"] for r in comp_res["resolved_refs"]],
                    "width": w,
                    "height": h,
                    "seeds": seeds,
                    "version_group_id": vgroup,
                    "asset_usage_role": str(raw_it.get("asset_usage_role") or "character"),
                    "category": str(raw_it.get("category") or "portrait"),
                    "short_alias": str(raw_it.get("short_alias") or ""),
                }
            )

        takeover_active = bool(self.power and self.power.get_active_takeover_session())
        est = self.estimate_image_batch_resources(normalized_items, takeover=takeover_active)
        title = str(payload.get("title") or normalized_items[0]["raw_prompt"][:28] or "Image Generation Batch").strip()

        row = self.db.create_image_batch(
            {
                "task_id": tid,
                "canvas_id": str(payload.get("canvas_id") or ""),
                "canvas_node_id": str(payload.get("canvas_node_id") or ""),
                "title": title,
                "encoder_profile": enc_prof,
                "status": "pending_approval",
                "phase": "pending_approval",
                "mode": self.runner_mode,
                "max_minutes": max_minutes,
                "est_minutes": est["est_minutes"],
                "est_ccu": est["est_ccu"],
                "items_json": normalized_items,
                "outputs_json": [],
            }
        )
        self.db.add_event("studio_batch_created", f"Created image batch: {title} ({row['batch_id']}, est {est['est_ccu']} CCU)")
        self._notify_change()
        return {"ok": True, "batch": self._format_batch_public(row)}

    def approve_batch(self, batch_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Single-batch budget approval gate: requires positive ccu_cap, secondary confirmation over 30 CCU, single-use token."""
        if not isinstance(payload, dict):
            raise StudioError("invalid_payload", "Request body must be a JSON object", 422)
        if "batch_ids" in payload or "task_ids" in payload:
            raise StudioError("batch_approval_forbidden", "Safety guardrail: bulk approval is forbidden; approve each batch with an explicit ccu_cap", 422)

        raw_cap = payload.get("ccu_cap")
        if raw_cap is None or isinstance(raw_cap, bool) or not isinstance(raw_cap, (int, float)):
            raise StudioError("invalid_ccu_cap", "Safety guardrail: approval requires a numeric ccu_cap > 0", 422)
        ccu_cap = float(raw_cap)
        if not math.isfinite(ccu_cap) or ccu_cap <= 0.0:
            raise StudioError("invalid_ccu_cap", f"ccu_cap must be greater than 0, got: {raw_cap!r}", 422)
        confirmed_over_30 = payload.get("confirmed_over_30")
        if ccu_cap > OVER_30_CCU_THRESHOLD and confirmed_over_30 is not True:
            raise StudioError(
                "over_30_confirmation_required",
                f"ccu_cap={ccu_cap} exceeds the {OVER_30_CCU_THRESHOLD} CCU safety threshold; pass confirmed_over_30=True to confirm",
                422,
                detail={"ccu_cap": ccu_cap, "threshold": OVER_30_CCU_THRESHOLD},
            )

        with self._lock:
            row = self.db.get_image_batch(batch_id)
            if not row:
                raise StudioError("batch_not_found", f"Image batch not found: {batch_id}", 404)
            if str(row.get("status") or "") in ("starting", "running", "stopping"):
                raise StudioError("batch_running", "Image batch is currently running and cannot be re-approved", 409)

            items = _decode_json_field(row.get("items_json"), [])
            items_sha = self._batch_items_sha256(str(row.get("encoder_profile") or "shared_heretic_nvfp4"), items)
            ts = now_iso()
            approval = {
                "valid": True,
                "consumed": False,
                "ccu_cap": round(ccu_cap, 4),
                "confirmed_over_30": bool(confirmed_over_30 is True),
                "items_sha256": items_sha,
                "approved_at": ts,
            }
            updated = self.db.update_image_batch(
                batch_id,
                ccu_cap=round(ccu_cap, 4),
                approval_json=approval,
                status="approved",
                phase="approved",
                error="",
                updated_at=ts,
            )
            self.db.add_event(
                "studio_batch_approved",
                f"Approved image batch {batch_id} (cap {ccu_cap:g} CCU)",
                {"batch_id": batch_id, "ccu_cap": round(ccu_cap, 4)},
            )
        self._notify_change()
        return {"ok": True, "batch": self._format_batch_public(updated or row), "approval": approval}

    def run_batch(self, batch_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Start an approved image batch: shares global GPU mutex with video tasks, supports warm reuse and mock PNG rendering."""
        payload = payload or {}
        wait_flag = _parse_bool(payload.get("wait"), False)
        reuse_flag = _parse_bool(payload.get("reuse_session"), True)
        run_mode = str(payload.get("mode") or self.runner_mode or "mock").strip().lower()
        if run_mode not in ("mock", "real"):
            raise StudioError("invalid_run_mode", f"Unsupported run mode: {run_mode}", 422)

        run_lock = getattr(self.tasks, "_active_run_lock", None)
        task_state_lock = getattr(self.tasks, "_lock", self._lock)
        if run_lock is not None and not run_lock.acquire(blocking=False):
            raise StudioError("run_start_busy", "Global GPU scheduler is busy; please retry shortly", 409)

        try:
            with task_state_lock, self._lock:
                row = self.db.get_image_batch(batch_id)
                if not row:
                    raise StudioError("batch_not_found", f"Image batch not found: {batch_id}", 404)
                if str(row.get("status") or "") in ("starting", "running", "stopping"):
                    raise StudioError("batch_already_running", f"Image batch {batch_id} is already running", 409)

                # Mutual exclusion check: verify no other image batch or video task is running
                if self._active_batch_id or self.db.active_image_batches():
                    raise StudioError("another_batch_running", "Another image batch is already running; concurrent GPU runs are forbidden", 409)
                if self.tasks is not None:
                    running_video_tasks = [
                        r for r in self.tasks._db_list_tasks_raw() if str(r.get("status") or "") == "running"
                    ]
                    if running_video_tasks or getattr(self.tasks, "_active_controls", {}):
                        raise StudioError("video_task_running", "A video production task is currently using the GPU; concurrent execution is forbidden", 409)

                approval = _decode_json_field(row.get("approval_json"), None)
                if not isinstance(approval, dict) or not approval.get("valid"):
                    raise StudioError("approval_required", "Safety guardrail: image batch has not been approved with a ccu_cap", 422)
                if approval.get("consumed"):
                    raise StudioError("approval_already_consumed", "Image batch approval token was already consumed; re-approve to run again", 409)

                items = _decode_json_field(row.get("items_json"), [])
                cur_sha = self._batch_items_sha256(str(row.get("encoder_profile") or "shared_heretic_nvfp4"), items)
                if str(approval.get("items_sha256") or "") != cur_sha:
                    raise StudioError("approval_mismatch", "Batch parameters changed after approval; please re-approve", 422)

                takeover_info = None
                if reuse_flag and self.power is not None:
                    tk = self.power.get_active_takeover_session()
                    if isinstance(tk, dict) and tk.get("takeover_active"):
                        if not tk.get("watchdog"):
                            raise StudioError("takeover_watchdog_required", "Active session does not have watchdog enabled; takeover refused", 422)
                        est_tk = self.estimate_image_batch_resources(items, takeover=True)
                        req_min = max(4.0, round(est_tk["est_minutes"] * 1.2 + 1.5, 1))
                        rem_min = float(tk.get("remaining_minutes") or 0.0)
                        if rem_min < req_min:
                            raise StudioError(
                                "takeover_insufficient_remaining_time",
                                f"Active G4 has only {rem_min:.1f} min remaining, insufficient for batch requirement of {req_min:.1f} min",
                                422,
                                detail={"remaining_minutes": rem_min, "required_minutes": req_min},
                            )
                        takeover_info = tk

                if takeover_info is None and run_mode == "real" and self.power is not None:
                    if self.power.has_active_sessions():
                        raise StudioError("active_colab_session_conflict", "Another active Colab session is already running; concurrent sessions are forbidden", 409)

                ts = now_iso()
                is_takeover = takeover_info is not None
                sess_name = (
                    str(takeover_info["session_name"])
                    if is_takeover
                    else f"img-{batch_id[-6:].lower()}-{uuid.uuid4().hex[:4]}"
                )
                eff_max_min = float(row.get("max_minutes") or 30.0)
                if is_takeover and takeover_info.get("remaining_minutes") is not None:
                    eff_max_min = round(min(eff_max_min, float(takeover_info["remaining_minutes"])), 1)

                consumed_app = {**approval, "consumed": True, "consumed_at": ts}
                updated = self.db.update_image_batch(
                    batch_id,
                    status="running",
                    phase="starting",
                    mode=run_mode,
                    session_name=sess_name,
                    is_takeover=is_takeover,
                    max_minutes=eff_max_min,
                    approval_json=consumed_app,
                    started_at=ts,
                    error="",
                    updated_at=ts,
                )
                self._active_batch_id = batch_id
                th = threading.Thread(
                    target=self._batch_worker,
                    args=(batch_id, run_mode, items, sess_name, is_takeover, takeover_info),
                    name=f"studio-batch-{batch_id}",
                    daemon=True,
                )
                self._batch_threads[batch_id] = th
                th.start()
        finally:
            if run_lock is not None:
                run_lock.release()

        if wait_flag:
            th.join()
            final_row = self.db.get_image_batch(batch_id) or updated
            return {"ok": True, "batch": self._format_batch_public(final_row)}

        self._notify_change()
        return {"ok": True, "batch": self._format_batch_public(updated)}

    def _append_assets_to_canvas_node(self, canvas_id: str, node_id: str, new_asset_ids: list[str]) -> None:
        if not canvas_id or not node_id or not new_asset_ids:
            return
        crow = self.db.get_canvas(canvas_id)
        if not crow:
            return
        nodes = _decode_json_field(crow.get("nodes_json"), [])
        if not isinstance(nodes, list):
            return
        changed = False
        for node in nodes:
            if not isinstance(node, dict):
                continue
            nid = str(node.get("id") or node.get("node_id") or "")
            if nid == node_id:
                stack = list(node.get("stack_asset_ids") or [])
                if node.get("asset_id") and node["asset_id"] not in stack:
                    stack.append(str(node["asset_id"]))
                for aid in new_asset_ids:
                    if aid not in stack:
                        stack.append(aid)
                node["stack_asset_ids"] = stack
                node["active_asset_id"] = new_asset_ids[-1]
                node["asset_id"] = new_asset_ids[-1]
                changed = True
                break
        if changed:
            self.db.update_canvas(canvas_id, nodes_json=nodes)

    def _batch_worker(
        self,
        batch_id: str,
        run_mode: str,
        items: list[dict[str, Any]],
        session_name: str,
        is_takeover: bool,
        takeover_info: dict[str, Any] | None,
    ) -> None:
        row = self.db.get_image_batch(batch_id) or {}
        tid = str(row.get("task_id") or STUDIO_WORKSPACE_TASK_ID)
        canvas_id = str(row.get("canvas_id") or "")
        canvas_node_id = str(row.get("canvas_node_id") or "")
        enc_prof = str(row.get("encoder_profile") or "shared_heretic_nvfp4")
        outputs_collected: list[dict[str, Any]] = []
        created_asset_ids: list[str] = []
        allocated_standalone = False

        try:
            assets_dir = self._task_assets_dir(tid)
            if run_mode == "mock":
                self.db.update_image_batch(batch_id, phase="generating_mock")
                self._notify_change()
                palette = ((255, 210, 63), (255, 107, 157), (43, 182, 115), (61, 90, 254))
                for idx_i, item in enumerate(items):
                    w = align_to_32(item.get("width"), 1440)
                    h = align_to_32(item.get("height"), 2560)
                    vgroup = str(item.get("version_group_id") or f"vg_{uuid.uuid4().hex[:10]}")
                    seeds = item.get("seeds") or [2026111801]
                    for s_idx, seed in enumerate(seeds):
                        vnum = self.db.next_asset_version_num(vgroup)
                        fname = f"{batch_id.lower()}_{item['item_id']}_{int(seed)}_v{vnum}.png"
                        dest = self._unique_dest_path(assets_dir, fname)
                        _render_pop_placeholder_png(
                            dest,
                            width=w,
                            height=h,
                            title=str(row.get("title") or item["item_id"]),
                            subtitle=str(item.get("compiled_prompt") or "")[:64],
                            seed=int(seed),
                            version_num=vnum,
                            accent_rgb=palette[(idx_i + s_idx) % len(palette)],
                        )
                        asset_pub = self._register_file_as_asset(
                            file_path=dest,
                            task_id=tid,
                            category=str(item.get("category") or "portrait"),
                            asset_usage_role=str(item.get("asset_usage_role") or "character"),
                            role_key=str(item.get("short_alias") or item["item_id"]),
                            short_alias=str(item.get("short_alias") or ""),
                            version_group_id=vgroup,
                            version_num=vnum,
                            parent_asset_ids=list(item.get("ref_asset_ids") or []),
                            gen_meta={
                                "generator": "h3_image_mock",
                                "batch_id": batch_id,
                                "item_id": item["item_id"],
                                "seed": int(seed),
                                "width": w,
                                "height": h,
                                "encoder_profile": enc_prof,
                                "compiled_prompt": item.get("compiled_prompt"),
                                "raw_prompt": item.get("raw_prompt"),
                            },
                        )
                        created_asset_ids.append(asset_pub["asset_id"])
                        outputs_collected.append(
                            {
                                "item_id": item["item_id"],
                                "seed": int(seed),
                                "asset_id": asset_pub["asset_id"],
                                "filename": asset_pub["filename"],
                                "file_url": asset_pub["file_url"],
                                "thumb_url": asset_pub["thumb_url"],
                                "version_group_id": vgroup,
                                "version_num": vnum,
                                "width": w,
                                "height": h,
                                "elapsed_sec": 0.1,
                            }
                        )

                if canvas_id and canvas_node_id and created_asset_ids:
                    self._append_assets_to_canvas_node(canvas_id, canvas_node_id, created_asset_ids)

                est = self.estimate_image_batch_resources(items, takeover=is_takeover)
                self.db.update_image_batch(
                    batch_id,
                    status="completed",
                    phase="completed",
                    outputs_json=outputs_collected,
                    actual_ccu=est["est_ccu"],
                    actual_ccu_is_estimate=True,
                    vram_peak_mib=34800.0,
                    finished_at=now_iso(),
                )
                self.db.add_event(
                    "studio_batch_completed",
                    f"Image batch {batch_id} (mock 0-CCU) completed with {len(outputs_collected)} PNG(s)",
                    {"batch_id": batch_id, "count": len(outputs_collected)},
                )
                return

            # Real mode: invoke remote g4_bootstrap_and_comfy.py --pipeline-mode h3_image + run_h3_image.py
            self._execute_real_h3_image_batch(
                batch_id=batch_id,
                row=row,
                tid=tid,
                assets_dir=assets_dir,
                items=items,
                enc_prof=enc_prof,
                session_name=session_name,
                is_takeover=is_takeover,
                outputs_collected=outputs_collected,
                created_asset_ids=created_asset_ids,
            )
            allocated_standalone = not is_takeover
            if canvas_id and canvas_node_id and created_asset_ids:
                self._append_assets_to_canvas_node(canvas_id, canvas_node_id, created_asset_ids)
        except Exception as exc:
            log.warning("Image batch %s failed: %s", batch_id, exc)
            self.db.update_image_batch(
                batch_id,
                status="failed",
                phase="failed",
                error=str(exc),
                finished_at=now_iso(),
            )
            self.db.add_event("studio_batch_failed", f"Image batch {batch_id} failed: {exc}", {"batch_id": batch_id})
        finally:
            if allocated_standalone and run_mode == "real" and self.power is not None:
                loop = getattr(self.power, "_loop", None)
                if loop is not None and loop.is_running():
                    try:
                        fut = asyncio.run_coroutine_threadsafe(
                            self.power.stop_session(
                                session_name,
                                trigger="image_batch_done",
                                wait=False,
                                project_title=str(row.get("title") or batch_id),
                            ),
                            loop,
                        )
                        fut.result(timeout=60)
                    except Exception as stop_exc:
                        log.warning("Auto-stop after image batch [%s] raised error: %s", session_name, stop_exc)
            with self._lock:
                if self._active_batch_id == batch_id:
                    self._active_batch_id = None
                self._batch_threads.pop(batch_id, None)
            self._notify_change()

    def _execute_real_h3_image_batch(
        self,
        *,
        batch_id: str,
        row: dict[str, Any],
        tid: str,
        assets_dir: Path,
        items: list[dict[str, Any]],
        enc_prof: str,
        session_name: str,
        is_takeover: bool,
        outputs_collected: list[dict[str, Any]],
        created_asset_ids: list[str],
    ) -> None:
        if self.colab_adapter is None:
            raise StudioError("colab_adapter_missing", "ColabAdapter is required for real mode", 500)
        cfg = self._get_cfg()
        h3_dir = Path(resolve_h3_dir(cfg, project_dir=str(self.project_dir)))
        boot_py = h3_dir / "g4_bootstrap_and_comfy.py"
        runner_py = h3_dir / "run_h3_image.py"
        tmpl_cfg = h3_dir / "template_project_config.json"
        if not boot_py.is_file() or not runner_py.is_file():
            raise StudioError("h3_image_scripts_missing", f"Remote image generation scripts not found in: {h3_dir}", 422)

        work_dir = self.data_dir / "studio_runs" / batch_id
        work_dir.mkdir(parents=True, exist_ok=True)

        pre_bal: float | None = None
        try:
            u = self.colab_adapter.usage()
            pre_bal = getattr(u, "balance_ccu", None)
        except Exception:
            pre_bal = None

        if not is_takeover:
            self.db.update_image_batch(batch_id, phase="allocating_g4", pre_balance_ccu=pre_bal)
            self._notify_change()
            self.colab_adapter.new_session(session_name, "G4", 420.0)
            if self.power is not None:
                from datetime import timedelta

                now_s = now_iso()
                dl_s = (datetime.now(TZ) + timedelta(minutes=float(row.get("max_minutes") or 30.0))).isoformat(
                    timespec="milliseconds"
                )
                self.db.upsert_managed_session(
                    session_name=session_name,
                    accelerator="G4",
                    endpoint=None,
                    max_minutes=float(row.get("max_minutes") or 30.0),
                    watchdog=True,
                    bootstrap_comfy=True,
                    bootstrap_mode="image",
                    run_approved_tasks=False,
                    pre_balance_ccu=pre_bal,
                    started_at=now_s,
                    deadline_at=dl_s,
                    status="running",
                    project_title=str(row.get("title") or batch_id),
                )

        # Assemble batch.json and package reference images
        remote_items: list[dict[str, Any]] = []
        ref_files_to_pack: list[tuple[Path, str]] = []
        seen_pack: set[str] = set()
        for it in items:
            remote_refs: list[str] = []
            for aid in it.get("ref_asset_ids") or []:
                arow = self.db.get_media_asset(str(aid))
                if arow and arow.get("local_path") and Path(str(arow["local_path"])).is_file():
                    lp = Path(str(arow["local_path"]))
                    arc = f"refs/{aid}_{lp.name}"
                    remote_refs.append(f"/content/h3_image_work/{arc}")
                    if arc not in seen_pack:
                        seen_pack.add(arc)
                        ref_files_to_pack.append((lp, arc))
            remote_items.append(
                {
                    "item_id": it["item_id"],
                    "prompt": it["compiled_prompt"],
                    "width": it["width"],
                    "height": it["height"],
                    "seeds": it["seeds"],
                    "ref_images": remote_refs,
                }
            )

        batch_json_path = work_dir / "batch.json"
        save_json_utf8_no_bom(
            batch_json_path,
            {"batch_id": batch_id, "encoder_profile": enc_prof, "items": remote_items},
        )
        tar_path = work_dir / "h3_image_payload.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(boot_py, arcname="g4_bootstrap_and_comfy.py")
            tf.add(runner_py, arcname="run_h3_image.py")
            if tmpl_cfg.is_file():
                tf.add(tmpl_cfg, arcname="template_project_config.json")
            tf.add(batch_json_path, arcname="batch.json")
            for lp, arc in ref_files_to_pack:
                tf.add(lp, arcname=arc)

        self.db.update_image_batch(batch_id, phase="bootstrapping_comfy")
        self._notify_change()
        self.colab_adapter.upload_file(session_name, str(tar_path), "content/h3_image_payload.tar.gz", 300)

        launch_py = work_dir / "remote_run_image.py"
        launch_py.write_text(
            "import json, os, subprocess, tarfile\n"
            "os.makedirs('/content/h3_image_work/out', exist_ok=True)\n"
            "with tarfile.open('/content/h3_image_payload.tar.gz', 'r:gz') as tf:\n"
            "    tf.extractall('/content/h3_image_work')\n"
            "subprocess.run([\n"
            "    'python3', '/content/h3_image_work/g4_bootstrap_and_comfy.py',\n"
            "    '--mode', 'g4-launch', '--pipeline-mode', 'h3_image',\n"
            f"    '--encoder-profile', {enc_prof!r},\n"
            "    '--config', '/content/h3_image_work/template_project_config.json',\n"
            "    '--reuse-comfyui',\n"
            "], check=True)\n"
            "subprocess.run([\n"
            "    'python3', '/content/h3_image_work/run_h3_image.py',\n"
            "    '--batch-json', '/content/h3_image_work/batch.json',\n"
            "    '--output-root', '/content/h3_image_work/out',\n"
            "    '--status-file', '/tmp/h3_image_run_status.json',\n"
            "], check=True)\n"
            "with open('/tmp/h3_image_run_status.json', 'r', encoding='utf-8') as f:\n"
            "    print('H3_IMAGE_STATUS:' + json.dumps(json.load(f), ensure_ascii=False))\n",
            encoding="utf-8",
        )
        self.db.update_image_batch(batch_id, phase="generating")
        self._notify_change()
        exec_out = self.colab_adapter.exec_file(session_name, str(launch_py), 1800, None, 1860)

        status_obj: dict[str, Any] = {}
        for ln in exec_out.splitlines():
            if ln.startswith("H3_IMAGE_STATUS:"):
                status_obj = json.loads(ln[len("H3_IMAGE_STATUS:") :])

        item_map = {it["item_id"]: it for it in items}
        for out_rec in status_obj.get("outputs") or []:
            iid = str(out_rec.get("item_id") or "")
            seed = int(out_rec.get("seed") or 0)
            it_cfg = item_map.get(iid) or items[0]
            vgroup = str(it_cfg.get("version_group_id") or f"vg_{uuid.uuid4().hex[:10]}")
            vnum = self.db.next_asset_version_num(vgroup)
            remote_file = str(out_rec.get("output_file") or f"/content/h3_image_work/out/{iid}_{seed}.png")
            rel_remote = remote_file.lstrip("/")
            local_dest = self._unique_dest_path(assets_dir, f"{batch_id.lower()}_{iid}_{seed}_v{vnum}.png")
            self.colab_adapter.download_file(session_name, rel_remote, str(local_dest), 300)
            asset_pub = self._register_file_as_asset(
                file_path=local_dest,
                task_id=tid,
                category=str(it_cfg.get("category") or "portrait"),
                asset_usage_role=str(it_cfg.get("asset_usage_role") or "character"),
                role_key=str(it_cfg.get("short_alias") or iid),
                short_alias=str(it_cfg.get("short_alias") or ""),
                version_group_id=vgroup,
                version_num=vnum,
                parent_asset_ids=list(it_cfg.get("ref_asset_ids") or []),
                gen_meta={
                    "generator": "h3_image_real",
                    "batch_id": batch_id,
                    "item_id": iid,
                    "seed": seed,
                    "elapsed_sec": out_rec.get("elapsed_sec"),
                    "encoder_profile": enc_prof,
                    "compiled_prompt": it_cfg.get("compiled_prompt"),
                },
            )
            created_asset_ids.append(asset_pub["asset_id"])
            outputs_collected.append(
                {
                    "item_id": iid,
                    "seed": seed,
                    "asset_id": asset_pub["asset_id"],
                    "filename": asset_pub["filename"],
                    "file_url": asset_pub["file_url"],
                    "thumb_url": asset_pub["thumb_url"],
                    "version_group_id": vgroup,
                    "version_num": vnum,
                    "width": out_rec.get("width") or it_cfg["width"],
                    "height": out_rec.get("height") or it_cfg["height"],
                    "elapsed_sec": out_rec.get("elapsed_sec"),
                }
            )

        post_bal: float | None = None
        try:
            u2 = self.colab_adapter.usage()
            post_bal = getattr(u2, "balance_ccu", None)
        except Exception:
            post_bal = None
        est_delta = (
            round(max(0.0, float(pre_bal) - float(post_bal)), 4)
            if (pre_bal is not None and post_bal is not None)
            else self.estimate_image_batch_resources(items, takeover=is_takeover)["est_ccu"]
        )
        self.db.update_image_batch(
            batch_id,
            status="completed",
            phase="completed" if is_takeover else "stopping",
            outputs_json=outputs_collected,
            actual_ccu=est_delta if is_takeover else None,
            actual_ccu_is_estimate=True,
            vram_peak_mib=status_obj.get("vram_peak_mib"),
            finished_at=now_iso(),
        )

    # ==================================================================
    # 6. Zero-CCU Media Utilities (Grid Split / Feathered Paste-Back / Lossless Frame Extraction)
    # ==================================================================
    def split_grid(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Split a 2x2 or 3x3 storyboard grid into 4 or 9 individual PNG assets with lineage tracking."""
        if Image is None:  # pragma: no cover
            raise StudioError("pillow_missing", "Pillow is required to split grid images", 500)
        asset_id = str((payload or {}).get("asset_id") or "").strip()
        grid = str((payload or {}).get("grid") or "2x2").strip().lower()
        if grid not in ("2x2", "3x3"):
            raise StudioError("invalid_grid", f"Only 2x2 or 3x3 grid splitting is supported, got: {grid!r}", 422)
        src_row = self.db.get_media_asset(asset_id)
        if not src_row:
            raise StudioError("asset_not_found", f"Source asset not found: {asset_id}", 404)
        src_path, _ = self.resolve_asset_file_path(asset_id)

        tid = str((payload or {}).get("task_id") or src_row.get("task_id") or STUDIO_WORKSPACE_TASK_ID).strip()
        assets_dir = self._task_assets_dir(tid)
        n = 2 if grid == "2x2" else 3

        children: list[dict[str, Any]] = []
        with Image.open(src_path) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            if w < n * 16 or h < n * 16:
                raise StudioError("image_too_small", f"Source image {w}x{h} is too small for {grid} split", 422)
            cell_w = w // n
            cell_h = h // n
            stem = src_path.stem
            base_alias = str(src_row.get("short_alias") or stem)
            idx = 0
            for r in range(n):
                for c in range(n):
                    idx += 1
                    x0 = c * cell_w
                    y0 = r * cell_h
                    x1 = w if c == n - 1 else (c + 1) * cell_w
                    y1 = h if r == n - 1 else (r + 1) * cell_h
                    tile = rgb.crop((x0, y0, x1, y1))
                    out_fn = f"{stem}_{grid}_p{idx:02d}.png"
                    dest = self._unique_dest_path(assets_dir, out_fn)
                    tile.save(dest, format="PNG")
                    child_pub = self._register_file_as_asset(
                        file_path=dest,
                        task_id=tid,
                        category=str(src_row.get("category") or "portrait"),
                        asset_usage_role=str(src_row.get("asset_usage_role") or "character"),
                        role_key=f"{base_alias}_{idx}",
                        short_alias=f"{base_alias}_tile{idx}",
                        parent_asset_ids=[asset_id],
                        gen_meta={
                            "tool": "split_grid",
                            "grid": grid,
                            "row": r + 1,
                            "col": c + 1,
                            "panel_index": idx,
                            "source_asset_id": asset_id,
                        },
                    )
                    children.append(child_pub)

        self.db.add_event(
            "studio_split_grid",
            f"0-CCU grid split: {src_row.get('filename')} -> {grid} ({len(children)} tiles)",
            {"source_asset_id": asset_id, "grid": grid},
        )
        self._notify_change()
        return {
            "ok": True,
            "source_asset_id": asset_id,
            "grid": grid,
            "children": children,
        }

    def paste_back(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Invoke paste_back_local_edit from precheck_assets.py for feathered local paste-back with pixel-exact exterior preservation."""
        data = payload or {}
        orig_aid = str(data.get("orig_asset_id") or "").strip()
        edit_aid = str(data.get("edited_asset_id") or "").strip()
        if not orig_aid or not edit_aid:
            raise StudioError("missing_asset_ids", "Both orig_asset_id and edited_asset_id are required", 422)

        orig_row = self.db.get_media_asset(orig_aid)
        edit_row = self.db.get_media_asset(edit_aid)
        if not orig_row or not edit_row:
            raise StudioError("asset_not_found", "Original or edited asset not found", 404)
        orig_path, _ = self.resolve_asset_file_path(orig_aid)
        edit_path, _ = self.resolve_asset_file_path(edit_aid)

        bbox_raw = data.get("bbox")
        bbox_tuple: tuple[int, int, int, int] | None = None
        if bbox_raw is not None:
            if isinstance(bbox_raw, str) and "," in bbox_raw:
                parts = [int(x.strip()) for x in bbox_raw.split(",")]
            elif isinstance(bbox_raw, (list, tuple)):
                parts = [int(x) for x in bbox_raw]
            else:
                raise StudioError("invalid_bbox", "bbox must be a 4-integer list [x1, y1, x2, y2]", 422)
            if len(parts) != 4:
                raise StudioError("invalid_bbox", "bbox must contain 4 integers [x1, y1, x2, y2]", 422)
            bbox_tuple = (parts[0], parts[1], parts[2], parts[3])

        try:
            feather_radius = max(0, min(128, int(data.get("feather_radius", 12))))
        except (TypeError, ValueError) as exc:
            raise StudioError("invalid_feather_radius", "feather_radius must be an integer", 422) from exc

        h3_dir = Path(resolve_h3_dir(self._get_cfg(), project_dir=str(self.project_dir)))
        precheck_script = h3_dir / "precheck_assets.py"
        if not precheck_script.is_file():
            raise StudioError("precheck_script_missing", f"precheck_assets.py not found in: {h3_dir}", 422)

        spec = importlib.util.spec_from_file_location(f"_framegrid_pasteback_{uuid.uuid4().hex[:8]}", str(precheck_script))
        if spec is None or spec.loader is None:
            raise StudioError("precheck_load_failed", "Failed to load precheck_assets.py", 500)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        paste_fn = getattr(mod, "paste_back_local_edit", None)
        if not callable(paste_fn):
            raise StudioError("paste_back_entry_missing", "precheck_assets.py is missing paste_back_local_edit", 500)

        tid = str(data.get("task_id") or orig_row.get("task_id") or STUDIO_WORKSPACE_TASK_ID).strip()
        assets_dir = self._task_assets_dir(tid)
        vgroup = str(
            data.get("version_group_id") or orig_row.get("version_group_id") or f"vg_{uuid.uuid4().hex[:10]}"
        ).strip()
        vnum = self.db.next_asset_version_num(vgroup)
        dest = self._unique_dest_path(assets_dir, f"{orig_path.stem}_pasteback_v{vnum}.png")

        report = paste_fn(
            str(orig_path),
            str(edit_path),
            str(dest),
            bbox=bbox_tuple,
            feather_radius=feather_radius,
        )
        if int(report.get("outside_max_abs_diff", 1)) != 0:
            raise StudioError("paste_back_outside_modified", "Local paste-back verification failed: exterior pixels changed", 500)

        asset_pub = self._register_file_as_asset(
            file_path=dest,
            task_id=tid,
            category=str(orig_row.get("category") or "portrait"),
            asset_usage_role=str(orig_row.get("asset_usage_role") or "character"),
            role_key=str(orig_row.get("role_key") or ""),
            short_alias=str(orig_row.get("short_alias") or ""),
            version_group_id=vgroup,
            version_num=vnum,
            parent_asset_ids=[orig_aid, edit_aid],
            gen_meta={
                "tool": "paste_back_local_edit",
                "bbox": report.get("bbox"),
                "feather_radius": feather_radius,
                "outside_max_abs_diff": report.get("outside_max_abs_diff"),
            },
        )
        self.db.add_event("studio_paste_back", f"0-CCU feathered paste-back saved v{vnum}: {dest.name}")
        self._notify_change()
        return {"ok": True, "asset": asset_pub, "paste_report": report}

    def _resolve_video_for_frame_extract(self, data: dict[str, Any]) -> tuple[Path, str, list[str]]:
        """Resolve local video path for frame extraction (by asset_id or task_id + shot_run_id)."""
        aid = str(data.get("asset_id") or "").strip()
        if aid:
            vpath, _ = self.resolve_asset_file_path(aid)
            arow = self.db.get_media_asset(aid) or {}
            return vpath, str(arow.get("task_id") or STUDIO_WORKSPACE_TASK_ID), [aid]

        tid = str(data.get("task_id") or "").strip()
        shot_run_id = str(data.get("shot_run_id") or "").strip()
        variant = str(data.get("video_variant") or "9x16").strip().lower()
        if not tid or not _SAFE_TOKEN_RE.match(tid):
            raise StudioError("missing_video_source", "Provide asset_id or a valid task_id + shot_run_id", 422)
        if not shot_run_id or not _SAFE_TOKEN_RE.match(shot_run_id):
            raise StudioError("invalid_shot_run_id", f"Invalid shot_run_id: {shot_run_id}", 422)

        outputs_root = Path(os.path.realpath(self.data_dir / "tasks" / tid / "outputs"))
        if not outputs_root.is_dir():
            raise StudioError("video_not_found", f"Task {tid} has no output clips directory yet", 404)

        candidates: list[Path] = []
        for mp4 in sorted(outputs_root.rglob("*.mp4")):
            if mp4.parent.name == shot_run_id or mp4.name.startswith(f"{shot_run_id}_"):
                candidates.append(mp4)
        if not candidates:
            raise StudioError("video_not_found", f"Shot output video not found: {shot_run_id}", 404)

        chosen = candidates[0]
        if variant == "raw":
            for c in candidates:
                if "_raw" in c.name:
                    chosen = c
                    break
        else:
            for c in candidates:
                if "9x16" in c.name:
                    chosen = c
                    break

        real_c = Path(os.path.realpath(chosen))
        if os.path.commonpath([str(outputs_root), str(real_c)]) != str(outputs_root):
            raise StudioError("path_traversal_denied", "Video path escapes allowed directory", 403)
        return real_c, tid, []

    def extract_frame(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Extract first/last/timestamp PNG frame losslessly via local ffmpeg and register into media_assets."""
        data = payload or {}
        cfg = self._get_cfg()
        ffmpeg_bin = resolve_media_bin("ffmpeg", cfg)
        ffprobe_bin = resolve_media_bin("ffprobe", cfg)
        if not ffmpeg_bin:
            raise StudioError("ffmpeg_missing", "Local ffmpeg executable not found; cannot extract frame", 422)

        video_path, src_tid, parent_aids = self._resolve_video_for_frame_extract(data)
        pos = str(data.get("position") or "first").strip().lower()
        if pos not in ("first", "last", "timestamp", "current"):
            raise StudioError("invalid_position", f"Unsupported extraction position={pos!r} (expected first/last/timestamp)", 422)

        dur_sec: float | None = None
        if ffprobe_bin:
            try:
                pr = subprocess.run(
                    [
                        ffprobe_bin,
                        "-v",
                        "quiet",
                        "-print_format",
                        "json",
                        "-show_format",
                        "-show_streams",
                        str(video_path),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                if pr.returncode == 0 and pr.stdout.strip():
                    pobj = json.loads(pr.stdout)
                    raw_d = (pobj.get("format") or {}).get("duration")
                    if raw_d is not None:
                        dur_sec = float(raw_d)
            except Exception:
                dur_sec = None

        target_tid = str(data.get("target_task_id") or src_tid or STUDIO_WORKSPACE_TASK_ID).strip()
        assets_dir = self._task_assets_dir(target_tid)
        ts_val = 0.0
        if pos == "first":
            ts_val = 0.0
            tag = "first"
        elif pos == "last":
            ts_val = max(0.0, (dur_sec - 0.06) if (dur_sec and dur_sec > 0.08) else 0.0)
            tag = "last"
        else:
            try:
                ts_val = max(0.0, float(data.get("timestamp_sec") or 0.0))
            except (TypeError, ValueError) as exc:
                raise StudioError("invalid_timestamp", "timestamp_sec must be a non-negative number", 422) from exc
            if dur_sec is not None and dur_sec > 0.05:
                ts_val = min(ts_val, max(0.0, dur_sec - 0.04))
            tag = f"t{int(round(ts_val * 1000))}ms"

        dest = self._unique_dest_path(assets_dir, f"{video_path.stem}_frame_{tag}.png")
        tmp_png = dest.parent / f".tmp_ff_{uuid.uuid4().hex[:8]}.png"
        try:
            if pos == "last" and dur_sec is None:
                cmd = [
                    ffmpeg_bin,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-sseof",
                    "-0.08",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    str(tmp_png),
                ]
            else:
                cmd = [
                    ffmpeg_bin,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{ts_val:.3f}",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    str(tmp_png),
                ]
            res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
            if (res.returncode != 0 or not tmp_png.is_file()) and pos == "last":
                # Fallback to 0s first frame for very short clips
                subprocess.run(
                    [
                        ffmpeg_bin,
                        "-y",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-ss",
                        "0",
                        "-i",
                        str(video_path),
                        "-frames:v",
                        "1",
                        str(tmp_png),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
            if not tmp_png.is_file() or tmp_png.stat().st_size <= 0:
                raise StudioError("extract_frame_failed", f"ffmpeg frame extraction did not produce a valid PNG: {res.stderr[:200]}", 500)
            os.replace(tmp_png, dest)
        finally:
            if tmp_png.exists():
                try:
                    tmp_png.unlink()
                except OSError:
                    pass

        alias_str = str(data.get("short_alias") or f"{video_path.stem[:16]}_{tag}")
        asset_pub = self._register_file_as_asset(
            file_path=dest,
            task_id=target_tid,
            category="portrait",
            asset_usage_role="first_frame",
            role_key=alias_str,
            short_alias=alias_str,
            parent_asset_ids=parent_aids,
            gen_meta={
                "tool": "extract_frame",
                "source_video": video_path.name,
                "shot_run_id": data.get("shot_run_id"),
                "position": pos,
                "timestamp_sec": round(ts_val, 3),
            },
        )
        self.db.add_event("studio_extract_frame", f"0-CCU lossless frame extract: {dest.name} ({pos} @ {ts_val:.2f}s)")
        self._notify_change()
        return {
            "ok": True,
            "asset": asset_pub,
            "frame_meta": {
                "position": pos,
                "timestamp_sec": round(ts_val, 3),
                "width": asset_pub.get("width"),
                "height": asset_pub.get("height"),
            },
        }

    # ==================================================================
    # 7. Pre-Save Shot @ Compilation (with 4:7 First-Frame Crop) & Newer-Ref Notifications
    # ==================================================================
    def _stage_asset_into_task_config(
        self,
        *,
        asset_row: dict[str, Any],
        task_id: str,
        task_assets_dir: Path,
        cfg: dict[str, Any],
        for_first_frame_4x7: bool = False,
        derived_crops_log: list[dict[str, Any]] | None = None,
        copied_files_log: list[str] | None = None,
    ) -> str:
        """Copy an external/workspace asset safely into target task assets/ and register in cfg['input_assets']."""
        aid = str(asset_row["asset_id"])
        src_path = Path(str(asset_row.get("local_path") or ""))
        if not src_path.is_file():
            raise StudioError("asset_file_missing", f"Referenced local asset file missing: {asset_row.get('filename')}", 404)

        cat = str(asset_row.get("category") or "portrait").lower()
        ext = src_path.suffix.lower()
        input_assets = cfg.setdefault("input_assets", {})
        images_map = input_assets.setdefault("images", {})
        voices_map = input_assets.setdefault("voice_seeds", {})

        if cat == "voice" or ext == ".wav":
            voice_sub = task_assets_dir / "voice"
            voice_sub.mkdir(parents=True, exist_ok=True)
            dest = voice_sub / src_path.name
            if not dest.is_file() or os.path.realpath(dest) != os.path.realpath(src_path):
                shutil.copy2(src_path, dest)
                if copied_files_log is not None:
                    copied_files_log.append(dest.name)
            _, sha_val, _ = compute_file_hashes(dest)
            role_k = str(asset_row.get("role_key") or Path(dest.name).stem).strip() or f"V_{aid[-4:]}"
            if role_k in voices_map and isinstance(voices_map[role_k], dict) and voices_map[role_k].get("filename") != dest.name:
                role_k = f"{role_k}_{aid[-4:]}"
            voices_map[role_k] = {
                "filename": dest.name,
                "role": str(asset_row.get("short_alias") or role_k),
                "sha256": sha_val,
                "drive_file_id": str(asset_row.get("drive_file_id") or "<DRIVE_FILE_ID_PLACEHOLDER>"),
            }
            return dest.name

        # Image asset: proportionally center-crop to 4:7 when bound as image-to-video first_frame
        use_path = src_path
        target_name = src_path.name
        if for_first_frame_4x7 and Image is not None:
            with Image.open(src_path) as im_chk:
                iw, ih = im_chk.size
            ratio_diff = abs((iw / float(max(1, ih))) - (4.0 / 7.0)) / (4.0 / 7.0)
            if ratio_diff > 0.005:
                crop_name = f"{src_path.stem}_4x7.png"
                crop_dest = task_assets_dir / crop_name
                crop_info = center_crop_to_4x7(src_path, crop_dest)
                self._register_file_as_asset(
                    file_path=crop_dest,
                    task_id=task_id,
                    category="portrait",
                    asset_usage_role="first_frame",
                    role_key=f"{src_path.stem}_4x7",
                    short_alias=f"{asset_row.get('short_alias') or src_path.stem}_4x7",
                    parent_asset_ids=[aid],
                    gen_meta={"tool": "auto_first_frame_4x7_crop", **crop_info},
                )
                use_path = crop_dest
                target_name = crop_name
                if derived_crops_log is not None:
                    derived_crops_log.append({"source_filename": src_path.name, "cropped_filename": crop_name, **crop_info})

        dest_img = task_assets_dir / target_name
        if os.path.realpath(use_path) != os.path.realpath(dest_img):
            dest_img.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(use_path, dest_img)
            if copied_files_log is not None and target_name not in copied_files_log:
                copied_files_log.append(target_name)

        _, img_sha, _ = compute_file_hashes(dest_img)
        # Ensure task media_assets also indexes this file for downstream version-update detection
        if str(asset_row.get("task_id") or "") != task_id and not for_first_frame_4x7:
            existing_local = self.db.find_media_asset(task_id, filename=target_name)
            if not existing_local:
                self._register_file_as_asset(
                    file_path=dest_img,
                    task_id=task_id,
                    category=cat if cat in ("portrait", "scene") else "portrait",
                    asset_usage_role=str(asset_row.get("asset_usage_role") or "character"),
                    role_key=str(asset_row.get("role_key") or ""),
                    short_alias=str(asset_row.get("short_alias") or ""),
                    version_group_id=str(asset_row.get("version_group_id") or ""),
                    version_num=int(asset_row.get("version_num") or 1),
                    parent_asset_ids=[aid],
                    gen_meta={"copied_from_asset_id": aid},
                )

        existing_rk = None
        for rk, inf in images_map.items():
            if isinstance(inf, dict) and str(inf.get("filename") or "") == target_name:
                existing_rk = rk
                break
        role_k = existing_rk or str(asset_row.get("role_key") or Path(target_name).stem).upper()
        role_k = re.sub(r"[^A-Z0-9_]", "_", role_k).strip("_") or f"IMG_{aid[-4:].upper()}"
        if role_k in images_map and existing_rk is None:
            role_k = f"{role_k}_{aid[-4:].upper()}"

        images_map[role_k] = {
            "filename": target_name,
            "preferred_package_relpaths": [target_name, f"images/{target_name}"],
            "expected_resolution": "4:7" if for_first_frame_4x7 else "9:16",
            "role": str(asset_row.get("short_alias") or target_name),
            "sha256": img_sha,
            "drive_file_id": str(asset_row.get("drive_file_id") or "<DRIVE_FILE_ID_PLACEHOLDER>"),
        }
        return target_name

    def compile_task_shots(self, task_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Compile @mentions in shots before saving: copy external assets, update input_assets, auto-crop non-4:7 first frames, and save atomically."""
        if not isinstance(payload, dict):
            raise StudioError("invalid_payload", "Request body must be a JSON object", 422)
        row = self.tasks._db_get_task_raw(task_id)
        if str(row.get("status") or "") == "running":
            raise StudioError("task_running", "Task is currently running; config modification is blocked", 409)

        cfg_path = self.tasks._task_config_path(row)
        cfg = load_json_utf8(cfg_path)
        task_assets_dir = self._task_assets_dir(task_id)
        is_flash_or_i2v = str(cfg.get("pipeline_mode") or "").strip().lower() in ("flash", "i2v", "image_to_video")

        incoming_shots = payload.get("shots")
        if not isinstance(incoming_shots, list) or not incoming_shots:
            raise StudioError("invalid_shots", "shots must be a non-empty list", 422)

        copied_assets: list[str] = []
        derived_crops: list[dict[str, Any]] = []
        compiled_shots_out: list[dict[str, Any]] = []

        existing_by_id = {
            str(s.get("shot_id")): s for s in (cfg.get("shots") or []) if isinstance(s, dict) and s.get("shot_id")
        }

        for idx, item in enumerate(incoming_shots):
            if not isinstance(item, dict):
                raise StudioError("invalid_shot", f"shots[{idx}] must be an object", 422)
            sid = str(item.get("shot_id") or f"S{idx + 1}").strip()
            prev_shot = copy.deepcopy(existing_by_id.get(sid) or {})

            ui_raw = str(item.get("ui_raw_prompt") if "ui_raw_prompt" in item else prev_shot.get("ui_raw_prompt") or "").strip()
            ui_at_refs = item.get("ui_at_refs") if isinstance(item.get("ui_at_refs"), list) else list(prev_shot.get("ui_at_refs") or [])
            dlg_text = str(
                item["dialogue_text"]
                if "dialogue_text" in item
                else extract_shot_dialogue(item if "prompt" in item else prev_shot)[0]
            ).strip()
            lang_tag = str(item.get("lang_tag") or "[English]")

            raw_frames = item.get("frames") if item.get("frames") is not None else prev_shot.get("frames")
            if raw_frames is None or not is_valid_frames(int(raw_frames)):
                from .tasks import count_spoken_chars

                frames_val = recommended_frames_for_chars(count_spoken_chars(dlg_text), min_frames=73)
            else:
                frames_val = int(raw_frames)

            # Detect whether @ compilation is requested (ui_raw_prompt or ui_at_refs present)
            needs_at_compile = bool(ui_raw or ui_at_refs)
            first_frame_val = item.get("first_frame") if "first_frame" in item else prev_shot.get("first_frame")
            use_i2v_first_frame = bool(
                is_flash_or_i2v
                or first_frame_val
                or item.get("use_first_frame_i2v")
                or any(isinstance(r, dict) and str(r.get("role") or "") == "first_frame" for r in ui_at_refs)
            )

            if needs_at_compile:
                comp = self.compile_prompt(
                    {
                        "target": "h3_video_ref2va",
                        "raw_prompt": ui_raw or str(item.get("description") or ""),
                        "at_refs": ui_at_refs,
                        "task_id": task_id,
                        "dialogue_text": dlg_text,
                        "lang_tag": lang_tag,
                        "frames": frames_val,
                        "shot_id": sid,
                    }
                )
                staged_imgs: list[str] = []
                for b_idx, b_img in enumerate(comp["resolved_refs"]):
                    arow = self.db.get_media_asset(b_img["asset_id"])
                    if not arow:
                        continue
                    crop_4x7 = bool(use_i2v_first_frame and (b_idx == 0 or b_img.get("role") == "first_frame"))
                    fn_in_task = self._stage_asset_into_task_config(
                        asset_row=arow,
                        task_id=task_id,
                        task_assets_dir=task_assets_dir,
                        cfg=cfg,
                        for_first_frame_4x7=crop_4x7,
                        derived_crops_log=derived_crops,
                        copied_files_log=copied_assets,
                    )
                    staged_imgs.append(fn_in_task)
                    if crop_4x7:
                        first_frame_val = fn_in_task

                staged_auds: list[str] = []
                for b_aud in comp.get("resolved_audio_refs") or []:
                    arow = self.db.get_media_asset(b_aud["asset_id"])
                    if not arow:
                        continue
                    fn_aud = self._stage_asset_into_task_config(
                        asset_row=arow,
                        task_id=task_id,
                        task_assets_dir=task_assets_dir,
                        cfg=cfg,
                        copied_files_log=copied_assets,
                    )
                    staged_auds.append(fn_aud)

                prompt_final = comp["compiled_prompt"]
                ref_images_final = staged_imgs
                ref_audios_final = staged_auds
                binding_notes_final = comp.get("binding_notes") or ""
            else:
                # Support direct ref_images (asset_id or filename) and first_frame bindings
                raw_refs = item.get("ref_images") if item.get("ref_images") is not None else list(prev_shot.get("ref_images") or [])
                if len(raw_refs) > MAX_REF_IMAGES_PER_SHOT:
                    raise StudioError(
                        "too_many_ref_images",
                        f"Shot {sid} has {len(raw_refs)} reference images, exceeding the maximum of {MAX_REF_IMAGES_PER_SHOT}",
                        422,
                        detail={"shot_id": sid, "count": len(raw_refs), "max": MAX_REF_IMAGES_PER_SHOT},
                    )
                staged_imgs = []
                for r_idx, ref_tok in enumerate(raw_refs):
                    tok_s = str(ref_tok or "").strip()
                    if not tok_s:
                        continue
                    arow = self.db.get_media_asset(tok_s) or self.db.find_media_asset(task_id, filename=tok_s) or self.db.find_media_asset(STUDIO_WORKSPACE_TASK_ID, filename=tok_s)
                    crop_4x7 = bool(use_i2v_first_frame and r_idx == 0 and (first_frame_val == tok_s or is_flash_or_i2v or item.get("use_first_frame_i2v")))
                    if arow and arow.get("local_path") and Path(str(arow["local_path"])).is_file():
                        fn_in_task = self._stage_asset_into_task_config(
                            asset_row=arow,
                            task_id=task_id,
                            task_assets_dir=task_assets_dir,
                            cfg=cfg,
                            for_first_frame_4x7=crop_4x7,
                            derived_crops_log=derived_crops,
                            copied_files_log=copied_assets,
                        )
                        staged_imgs.append(fn_in_task)
                        if crop_4x7:
                            first_frame_val = fn_in_task
                    else:
                        staged_imgs.append(tok_s)

                # Handle explicitly specified first_frame for image-to-video shots
                if first_frame_val:
                    ff_s = str(first_frame_val).strip()
                    ff_row = (
                        self.db.get_media_asset(ff_s)
                        or self.db.find_media_asset(task_id, filename=ff_s)
                        or self.db.find_media_asset(STUDIO_WORKSPACE_TASK_ID, filename=ff_s)
                    )
                    if ff_row and ff_row.get("local_path") and Path(str(ff_row["local_path"])).is_file():
                        first_frame_val = self._stage_asset_into_task_config(
                            asset_row=ff_row,
                            task_id=task_id,
                            task_assets_dir=task_assets_dir,
                            cfg=cfg,
                            for_first_frame_4x7=True,
                            derived_crops_log=derived_crops,
                            copied_files_log=copied_assets,
                        )

                ref_images_final = staged_imgs
                ref_audios_final = list(
                    item.get("ref_audios") if item.get("ref_audios") is not None else (prev_shot.get("ref_audios") or [])
                )
                base_p = str(item.get("prompt") if item.get("prompt") is not None else prev_shot.get("prompt") or "")
                prompt_final = write_dialogue_to_prompt(base_p, dlg_text, lang_tag) if "dialogue_text" in item else base_p
                binding_notes_final = str(item.get("binding_notes") or prev_shot.get("binding_notes") or "")

            shot_built = {
                **prev_shot,
                "shot_id": sid,
                "description": str(item.get("description") if "description" in item else prev_shot.get("description") or ui_raw[:60]),
                "speaker": str(item.get("speaker") if "speaker" in item else prev_shot.get("speaker") or "A"),
                "is_key_shot": bool(item["is_key_shot"]) if "is_key_shot" in item else bool(prev_shot.get("is_key_shot")),
                "frames": frames_val,
                "seeds": list(item.get("seeds") or prev_shot.get("seeds") or [2026111800 + idx + 1]),
                "ref_images": ref_images_final,
                "ref_audios": ref_audios_final,
                "binding_notes": binding_notes_final,
                "prompt": prompt_final,
                "dialogue_text": dlg_text,
                "lang_tag": lang_tag,
                "ui_at_refs": ui_at_refs,
                "ui_raw_prompt": ui_raw,
            }
            if first_frame_val:
                shot_built["first_frame"] = first_frame_val
            compiled_shots_out.append(shot_built)

        save_flag = _parse_bool(payload.get("save"), True)
        if not save_flag:
            return {
                "ok": True,
                "saved": False,
                "compiled_shots": compiled_shots_out,
                "copied_assets": copied_assets,
                "derived_crops": derived_crops,
            }

        # Persist updated input_assets first, then delegate validation/save/approval invalidation to update_task_config
        save_json_utf8_no_bom(cfg_path, cfg)
        update_body: dict[str, Any] = {"shots": compiled_shots_out}
        for opt_k in ("title", "profile", "shots_selection", "max_minutes"):
            if opt_k in payload and payload[opt_k] is not None:
                update_body[opt_k] = payload[opt_k]

        detail = self.tasks.update_task_config(task_id, update_body)
        return {
            "ok": True,
            "saved": True,
            "copied_assets": copied_assets,
            "derived_crops": derived_crops,
            "compiled_shots": compiled_shots_out,
            **detail,
        }

    def get_task_ref_updates(self, task_id: str, *, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        """Check whether task shot references have newer versions in the same version_group_id (notification only; never mutates config)."""
        if cfg is None:
            row = self.tasks._db_get_task_raw(task_id)
            cfg = load_json_utf8(self.tasks._task_config_path(row))

        all_rows = self.drive._dedupe_assets_by_key(self.db.list_media_assets())
        vgroups = self._build_version_index(all_rows)
        by_id = {str(r["asset_id"]): r for r in all_rows}
        by_task_fn: dict[str, dict[str, Any]] = {}
        for r in all_rows:
            fn = str(r.get("filename") or "")
            if fn and (str(r.get("task_id") or "") in (task_id, STUDIO_WORKSPACE_TASK_ID) or fn not in by_task_fn):
                by_task_fn[fn] = r

        updates: list[dict[str, Any]] = []
        for shot in cfg.get("shots") or []:
            if not isinstance(shot, dict):
                continue
            sid = str(shot.get("shot_id") or "")
            for ref_idx, fn in enumerate(shot.get("ref_images") or []):
                fn_s = str(fn or "").strip()
                cur_row = by_task_fn.get(fn_s)
                if not cur_row:
                    continue
                vg = str(cur_row.get("version_group_id") or "").strip()
                if not vg or vg not in vgroups:
                    continue
                latest = vgroups[vg][-1]
                cur_v = int(cur_row.get("version_num") or 1)
                lat_v = int(latest.get("version_num") or 1)
                if latest["asset_id"] != cur_row["asset_id"] and lat_v > cur_v:
                    updates.append(
                        {
                            "shot_id": sid,
                            "ref_index": ref_idx,
                            "version_group_id": vg,
                            "current_asset_id": str(cur_row["asset_id"]),
                            "current_filename": fn_s,
                            "current_version": cur_v,
                            "newer_asset_id": str(latest["asset_id"]),
                            "newer_filename": str(latest.get("filename") or ""),
                            "newer_version": lat_v,
                            "newer_thumb_url": f"/api/studio/assets/{latest['asset_id']}/file",
                        }
                    )

            for at_item in shot.get("ui_at_refs") or []:
                aid_cand = (
                    str(at_item.get("asset_id") or "")
                    if isinstance(at_item, dict)
                    else (str(at_item).strip().lstrip("@") if isinstance(at_item, str) else "")
                )
                cur_row = by_id.get(aid_cand)
                if not cur_row:
                    continue
                vg = str(cur_row.get("version_group_id") or "").strip()
                if not vg or vg not in vgroups:
                    continue
                latest = vgroups[vg][-1]
                cur_v = int(cur_row.get("version_num") or 1)
                lat_v = int(latest.get("version_num") or 1)
                if latest["asset_id"] != cur_row["asset_id"] and lat_v > cur_v:
                    already = any(
                        u["shot_id"] == sid and u["newer_asset_id"] == str(latest["asset_id"]) for u in updates
                    )
                    if not already:
                        updates.append(
                            {
                                "shot_id": sid,
                                "ref_index": -1,
                                "version_group_id": vg,
                                "current_asset_id": str(cur_row["asset_id"]),
                                "current_filename": str(cur_row.get("filename") or ""),
                                "current_version": cur_v,
                                "newer_asset_id": str(latest["asset_id"]),
                                "newer_filename": str(latest.get("filename") or ""),
                                "newer_version": lat_v,
                                "newer_thumb_url": f"/api/studio/assets/{latest['asset_id']}/file",
                            }
                        )

        return {"task_id": task_id, "has_updates": bool(updates), "updates": updates}

    def apply_task_ref_update(self, task_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Explicit user action to switch a shot reference to a newer asset version (copies file and invalidates prior approval)."""
        data = payload or {}
        shot_id = str(data.get("shot_id") or "").strip()
        new_aid = str(data.get("new_asset_id") or "").strip()
        old_fn = str(data.get("old_filename") or "").strip()
        old_aid = str(data.get("old_asset_id") or "").strip()
        if not shot_id or not new_aid:
            raise StudioError("missing_params", "Both shot_id and new_asset_id are required", 422)

        new_row = self.db.get_media_asset(new_aid)
        if not new_row:
            raise StudioError("asset_not_found", f"New asset version not found: {new_aid}", 404)
        if not old_fn and old_aid:
            orow = self.db.get_media_asset(old_aid)
            if orow:
                old_fn = str(orow.get("filename") or "")

        trow = self.tasks._db_get_task_raw(task_id)
        if str(trow.get("status") or "") == "running":
            raise StudioError("task_running", "Task is currently running; config modification is blocked", 409)

        cfg_path = self.tasks._task_config_path(trow)
        cfg = load_json_utf8(cfg_path)
        task_assets_dir = self._task_assets_dir(task_id)
        new_fn = self._stage_asset_into_task_config(
            asset_row=new_row,
            task_id=task_id,
            task_assets_dir=task_assets_dir,
            cfg=cfg,
        )

        shots = cfg.get("shots") or []
        hit_shot = False
        for s in shots:
            if not isinstance(s, dict) or str(s.get("shot_id") or "") != shot_id:
                continue
            hit_shot = True
            refs = list(s.get("ref_images") or [])
            replaced = False
            for i, rfn in enumerate(refs):
                if old_fn and rfn == old_fn:
                    refs[i] = new_fn
                    replaced = True
            if not replaced:
                if refs:
                    refs[0] = new_fn
                else:
                    refs.append(new_fn)
            s["ref_images"] = refs
            if old_fn and isinstance(s.get("binding_notes"), str):
                s["binding_notes"] = s["binding_notes"].replace(old_fn, new_fn)
            if isinstance(s.get("ui_at_refs"), list) and old_aid:
                new_ui_refs = []
                for ur in s["ui_at_refs"]:
                    if isinstance(ur, str) and ur.lstrip("@") == old_aid:
                        new_ui_refs.append(new_aid)
                    elif isinstance(ur, dict) and str(ur.get("asset_id") or "") == old_aid:
                        new_ui_refs.append({**ur, "asset_id": new_aid})
                    else:
                        new_ui_refs.append(ur)
                s["ui_at_refs"] = new_ui_refs

        if not hit_shot:
            raise StudioError("shot_not_found", f"Shot {shot_id} not found in task {task_id}", 404)

        save_json_utf8_no_bom(cfg_path, cfg)
        detail = self.tasks.update_task_config(task_id, {"shots": shots})
        return {
            "ok": True,
            "switched_to_filename": new_fn,
            "switched_to_asset_id": new_aid,
            **detail,
        }

    # ==================================================================
    # 8. 2D Infinite Node Canvas (CRUD / Bidirectional Task Sync / Grid Node Split)
    # ==================================================================
    def _enrich_canvas(self, row: dict[str, Any]) -> dict[str, Any]:
        viewport = _decode_json_field(row.get("viewport_json"), {"x": 80, "y": 80, "zoom": 1.0})
        raw_nodes = _decode_json_field(row.get("nodes_json"), [])
        raw_edges = _decode_json_field(row.get("edges_json"), [])
        tid = str(row.get("task_id") or "")

        all_rows = self.drive._dedupe_assets_by_key(self.db.list_media_assets())
        vgroups = self._build_version_index(all_rows)
        by_id = {str(r["asset_id"]): r for r in all_rows}
        subjects_by_id = {str(s["subject_id"]): s for s in self.db.list_subjects()}

        enriched_nodes: list[dict[str, Any]] = []
        ref_updates: list[dict[str, Any]] = []
        for idx, n in enumerate(raw_nodes if isinstance(raw_nodes, list) else []):
            if not isinstance(n, dict):
                continue
            node = dict(n)
            nid = str(node.get("id") or node.get("node_id") or f"node_{idx + 1}")
            node["id"] = nid
            node["type"] = str(node.get("type") or "asset")
            node["x"] = float(node.get("x") if node.get("x") is not None else 80 + idx * 280)
            node["y"] = float(node.get("y") if node.get("y") is not None else 120)

            stack_ids = [str(x) for x in (node.get("stack_asset_ids") or []) if x]
            primary_aid = str(node.get("active_asset_id") or node.get("asset_id") or (stack_ids[-1] if stack_ids else ""))
            if primary_aid and primary_aid not in stack_ids:
                stack_ids.append(primary_aid)
            node["stack_asset_ids"] = stack_ids
            node["active_asset_id"] = primary_aid or None
            node["asset_id"] = primary_aid or None

            stack_assets = [
                self._format_asset_with_versions(by_id[aid], vgroups)
                for aid in stack_ids
                if aid in by_id
            ]
            active_asset = next((a for a in stack_assets if a["asset_id"] == primary_aid), stack_assets[-1] if stack_assets else None)
            node["stack_assets"] = stack_assets
            node["active_asset"] = active_asset
            node["has_newer_version"] = bool(active_asset and active_asset.get("has_newer_version"))
            node["newer_asset_id"] = active_asset.get("newer_asset_id") if active_asset else None
            if node["has_newer_version"] and active_asset:
                ref_updates.append(
                    {
                        "node_id": nid,
                        "current_asset_id": active_asset["asset_id"],
                        "newer_asset_id": active_asset["newer_asset_id"],
                        "newer_version": active_asset.get("newer_version_num"),
                    }
                )

            sid = str(node.get("subject_id") or "")
            if sid and sid in subjects_by_id:
                node["subject"] = self._format_subject_public(subjects_by_id[sid], by_id)

            # Resolve latest local output clip preview URL for bound video shot nodes
            if node["type"] == "h3_video" and tid and node.get("shot_id"):
                shot_id_s = str(node["shot_id"])
                out_root = self.data_dir / "tasks" / tid / "outputs"
                preview_url = None
                if out_root.is_dir():
                    for mp4 in sorted(out_root.rglob("*9x16*.mp4"), reverse=True):
                        srid = mp4.parent.name
                        if srid == shot_id_s or srid.startswith(f"{shot_id_s}_"):
                            preview_url = f"/api/tasks/{tid}/media/{srid}/9x16"
                            break
                node["take_preview_url"] = preview_url

            enriched_nodes.append(node)

        enriched_edges: list[dict[str, Any]] = []
        for idx, e in enumerate(raw_edges if isinstance(raw_edges, list) else []):
            if not isinstance(e, dict):
                continue
            edge = dict(e)
            edge["id"] = str(edge.get("id") or edge.get("edge_id") or f"edge_{idx + 1}")
            edge["source"] = str(edge.get("source") or "")
            edge["target"] = str(edge.get("target") or "")
            edge["role"] = str(edge.get("role") or "subject")
            enriched_edges.append(edge)

        return {
            "canvas_id": str(row["canvas_id"]),
            "task_id": tid or None,
            "title": str(row.get("title") or "Untitled Studio Canvas"),
            "viewport": viewport if isinstance(viewport, dict) else {"x": 80, "y": 80, "zoom": 1.0},
            "nodes": enriched_nodes,
            "edges": enriched_edges,
            "ref_updates": ref_updates,
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }

    def list_canvases(self, task_id: str | None = None) -> dict[str, Any]:
        rows = self.db.list_canvases(task_id=task_id if task_id else None)
        out = []
        for r in rows:
            nodes = _decode_json_field(r.get("nodes_json"), [])
            edges = _decode_json_field(r.get("edges_json"), [])
            out.append(
                {
                    "canvas_id": str(r["canvas_id"]),
                    "task_id": str(r.get("task_id") or "") or None,
                    "title": str(r.get("title") or ""),
                    "node_count": len(nodes) if isinstance(nodes, list) else 0,
                    "edge_count": len(edges) if isinstance(edges, list) else 0,
                    "created_at": r.get("created_at"),
                    "updated_at": r.get("updated_at"),
                }
            )
        return {"canvases": out}

    def create_canvas(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = payload or {}
        tid = str(data.get("task_id") or "").strip()
        if tid and not self.db.get_task(tid):
            raise StudioError("task_not_found", f"Linked task not found: {tid}", 404)
        title = str(data.get("title") or "").strip()
        if not title and tid:
            trow = self.db.get_task(tid) or {}
            title = f"{trow.get('title') or tid} - Node Canvas"
        title = title or "FrameGrid Studio Canvas"

        row = self.db.create_canvas(
            {
                "task_id": tid,
                "title": title,
                "viewport_json": data.get("viewport") or {"x": 80, "y": 80, "zoom": 1.0},
                "nodes_json": data.get("nodes") if isinstance(data.get("nodes"), list) else [],
                "edges_json": data.get("edges") if isinstance(data.get("edges"), list) else [],
            }
        )
        if tid and _parse_bool(data.get("init_from_task"), True) and not data.get("nodes"):
            return self.sync_canvas_task(str(row["canvas_id"]), {"direction": "task_to_canvas", "task_id": tid})
        self._notify_change()
        return {"ok": True, "canvas": self._enrich_canvas(row)}

    def get_canvas(self, canvas_id: str) -> dict[str, Any]:
        row = self.db.get_canvas(canvas_id)
        if not row:
            raise StudioError("canvas_not_found", f"Canvas not found: {canvas_id}", 404)
        enriched = self._enrich_canvas(row)
        return {"canvas": enriched, "ref_updates": enriched["ref_updates"]}

    def update_canvas(self, canvas_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Persist canvas viewport, node positions, and edges without triggering reruns or mutating approved configs."""
        row = self.db.get_canvas(canvas_id)
        if not row:
            raise StudioError("canvas_not_found", f"Canvas not found: {canvas_id}", 404)
        data = payload or {}
        fields: dict[str, Any] = {}
        if "title" in data and data["title"] is not None:
            fields["title"] = str(data["title"]).strip() or "Untitled Studio Canvas"
        if "task_id" in data:
            tid = str(data.get("task_id") or "").strip()
            if tid and not self.db.get_task(tid):
                raise StudioError("task_not_found", f"Task not found: {tid}", 404)
            fields["task_id"] = tid
        if "viewport" in data and isinstance(data["viewport"], dict):
            fields["viewport_json"] = data["viewport"]
        if "nodes" in data:
            if not isinstance(data["nodes"], list):
                raise StudioError("invalid_nodes", "nodes must be a list", 422)
            # Strip read-only derived fields returned by frontend to keep storage compact
            clean_nodes = []
            for idx, n in enumerate(data["nodes"]):
                if not isinstance(n, dict):
                    continue
                cn = {
                    k: v
                    for k, v in n.items()
                    if k not in ("stack_assets", "active_asset", "subject", "has_newer_version", "newer_asset_id")
                }
                cn["id"] = str(cn.get("id") or cn.get("node_id") or f"node_{idx + 1}")
                clean_nodes.append(cn)
            fields["nodes_json"] = clean_nodes
        if "edges" in data:
            if not isinstance(data["edges"], list):
                raise StudioError("invalid_edges", "edges must be a list", 422)
            clean_edges = []
            for idx, e in enumerate(data["edges"]):
                if not isinstance(e, dict):
                    continue
                ce = dict(e)
                ce["id"] = str(ce.get("id") or ce.get("edge_id") or f"edge_{idx + 1}")
                clean_edges.append(ce)
            fields["edges_json"] = clean_edges

        updated = self.db.update_canvas(canvas_id, **fields)
        return {"ok": True, "canvas": self._enrich_canvas(updated or row)}

    def sync_canvas_task(self, canvas_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Bidirectional sync between 2D node canvas and video task shot list (task_to_canvas / canvas_to_task)."""
        crow = self.db.get_canvas(canvas_id)
        if not crow:
            raise StudioError("canvas_not_found", f"Canvas not found: {canvas_id}", 404)
        data = payload or {}
        direction = str(data.get("direction") or "task_to_canvas").strip().lower()
        if direction not in ("task_to_canvas", "canvas_to_task"):
            raise StudioError("invalid_direction", "direction must be task_to_canvas or canvas_to_task", 422)

        tid = str(data.get("task_id") or crow.get("task_id") or "").strip()

        if direction == "task_to_canvas":
            if not tid:
                raise StudioError("missing_task_id", "Canvas is not linked to a video task; specify task_id first", 422)
            trow = self.tasks._db_get_task_raw(tid)
            self.drive.sync_task_local_assets(tid)
            cfg = load_json_utf8(self.tasks._task_config_path(trow))

            old_nodes = _decode_json_field(crow.get("nodes_json"), [])
            pos_by_id = {
                str(n.get("id")): (float(n.get("x", 0)), float(n.get("y", 0)))
                for n in (old_nodes if isinstance(old_nodes, list) else [])
                if isinstance(n, dict) and n.get("id") and n.get("x") is not None and n.get("y") is not None
            }

            task_assets = self.drive._dedupe_assets_by_key(self.db.list_media_assets(task_id=tid))
            fn_to_asset = {str(a["filename"]): a for a in task_assets if a.get("filename")}
            nodes: list[dict[str, Any]] = []
            edges: list[dict[str, Any]] = []
            asset_node_by_fn: dict[str, str] = {}

            # 1) Upstream asset node column (x=80)
            img_entries = (cfg.get("input_assets") or {}).get("images") or {}
            a_idx = 0
            for rk, inf in img_entries.items():
                if not isinstance(inf, dict) or not inf.get("filename"):
                    continue
                fn = str(inf["filename"])
                nid = f"asset_{rk}"
                arow = fn_to_asset.get(fn)
                aid = str(arow["asset_id"]) if arow else ""
                x, y = pos_by_id.get(nid, (80.0, 90.0 + a_idx * 230.0))
                nodes.append(
                    {
                        "id": nid,
                        "type": "asset",
                        "title": f"{rk} · {fn}",
                        "x": x,
                        "y": y,
                        "asset_id": aid or None,
                        "stack_asset_ids": [aid] if aid else [],
                        "active_asset_id": aid or None,
                        "short_alias": str(rk),
                    }
                )
                asset_node_by_fn[fn] = nid
                a_idx += 1

            # 2) Video shot node column (x=540) and 3) Final delivery node (x=1020)
            deliv_nid = "delivery_main"
            shots = cfg.get("shots") or []
            for s_idx, shot in enumerate(shots):
                if not isinstance(shot, dict):
                    continue
                sid = str(shot.get("shot_id") or f"S{s_idx + 1}")
                snid = f"shot_{sid}"
                dlg, _ = extract_shot_dialogue(shot)
                sx, sy = pos_by_id.get(snid, (540.0, 90.0 + s_idx * 260.0))
                nodes.append(
                    {
                        "id": snid,
                        "type": "h3_video",
                        "title": f"Shot {sid}",
                        "x": sx,
                        "y": sy,
                        "shot_id": sid,
                        "speaker": str(shot.get("speaker") or ""),
                        "frames": int(shot.get("frames") or 124),
                        "dialogue_text": dlg,
                        "raw_prompt": str(shot.get("ui_raw_prompt") or shot.get("description") or ""),
                        "compiled_prompt": str(shot.get("prompt") or ""),
                        "at_refs": list(shot.get("ui_at_refs") or []),
                        "seeds": list(shot.get("seeds") or []),
                    }
                )
                for slot_i, rfn in enumerate(shot.get("ref_images") or [], start=1):
                    src_nid = asset_node_by_fn.get(str(rfn))
                    if src_nid:
                        edges.append(
                            {
                                "id": f"e_{src_nid}_{snid}_{slot_i}",
                                "source": src_nid,
                                "target": snid,
                                "role": "scene" if "scene" in src_nid.lower() else "subject",
                                "slot_index": slot_i,
                            }
                        )
                edges.append(
                    {
                        "id": f"e_{snid}_{deliv_nid}",
                        "source": snid,
                        "target": deliv_nid,
                        "role": "delivery",
                    }
                )

            dx, dy = pos_by_id.get(deliv_nid, (1020.0, max(120.0, 90.0 + (len(shots) - 1) * 130.0)))
            nodes.append(
                {
                    "id": deliv_nid,
                    "type": "delivery",
                    "title": f"{trow.get('title') or tid} - Final Delivery",
                    "x": dx,
                    "y": dy,
                }
            )

            updated = self.db.update_canvas(canvas_id, task_id=tid, nodes_json=nodes, edges_json=edges)
            self._notify_change()
            return {
                "ok": True,
                "direction": direction,
                "task_id": tid,
                "canvas": self._enrich_canvas(updated or crow),
            }

        # canvas_to_task: extract video nodes and upstream edges from canvas topology back to task config
        nodes = _decode_json_field(crow.get("nodes_json"), [])
        edges = _decode_json_field(crow.get("edges_json"), [])
        node_map = {str(n.get("id") or n.get("node_id")): n for n in nodes if isinstance(n, dict)}
        video_nodes = [n for n in nodes if isinstance(n, dict) and str(n.get("type") or "") == "h3_video"]
        if not video_nodes:
            raise StudioError("no_video_nodes", "Canvas has no Video Gen shot nodes to sync into a video task", 422)
        video_nodes.sort(key=lambda n: (float(n.get("y") or 0.0), str(n.get("shot_id") or n.get("id") or "")))

        if not tid:
            created_res = self.tasks.create_task(
                {
                    "title": str(crow.get("title") or "Canvas Derived Video Task"),
                    "source_type": "template",
                    "profile": "speed",
                }
            )
            tid = str(created_res["task"]["id"])
            self.db.update_canvas(canvas_id, task_id=tid)

        shots_payload: list[dict[str, Any]] = []
        for idx, vn in enumerate(video_nodes, start=1):
            vnid = str(vn.get("id") or vn.get("node_id"))
            sid = str(vn.get("shot_id") or f"S{idx}").strip()
            in_edges = [
                e
                for e in edges
                if isinstance(e, dict) and str(e.get("target") or "") == vnid and str(e.get("role") or "") != "delivery"
            ]
            in_edges.sort(key=lambda e: int(e.get("slot_index") or 99))

            at_refs: list[Any] = list(vn.get("at_refs") or [])
            for e in in_edges:
                up = node_map.get(str(e.get("source") or ""))
                if not up:
                    continue
                role_e = str(e.get("role") or "subject")
                if up.get("subject_id"):
                    at_refs.append({"subject_id": str(up["subject_id"]), "role": role_e})
                else:
                    aid_up = str(up.get("active_asset_id") or up.get("asset_id") or "")
                    if not aid_up and up.get("stack_asset_ids"):
                        aid_up = str(up["stack_asset_ids"][-1])
                    if aid_up:
                        at_refs.append({"asset_id": aid_up, "role": role_e})

            shots_payload.append(
                {
                    "shot_id": sid,
                    "description": str(vn.get("title") or sid),
                    "speaker": str(vn.get("speaker") or "A"),
                    "frames": vn.get("frames"),
                    "dialogue_text": str(vn.get("dialogue_text") or ""),
                    "ui_raw_prompt": str(vn.get("raw_prompt") or vn.get("title") or sid),
                    "ui_at_refs": at_refs,
                    "seeds": list(vn.get("seeds") or [2026111800 + idx]),
                }
            )

        sync_detail = self.compile_task_shots(tid, {"shots": shots_payload, "save": True})
        latest_crow = self.db.get_canvas(canvas_id) or crow
        self._notify_change()
        return {
            "ok": True,
            "direction": direction,
            "task_id": tid,
            "canvas": self._enrich_canvas(latest_crow),
            "task": sync_detail.get("task"),
            "shots": sync_detail.get("shots"),
        }

    def split_canvas_node(self, canvas_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Split a grid image node on canvas into 4/9 child asset nodes and connect edges automatically."""
        crow = self.db.get_canvas(canvas_id)
        if not crow:
            raise StudioError("canvas_not_found", f"Canvas not found: {canvas_id}", 404)
        data = payload or {}
        node_id = str(data.get("node_id") or "").strip()
        grid = str(data.get("grid") or "2x2").strip().lower()
        if not node_id:
            raise StudioError("missing_node_id", "Missing node_id", 422)

        nodes = _decode_json_field(crow.get("nodes_json"), [])
        edges = _decode_json_field(crow.get("edges_json"), [])
        target_node = next(
            (n for n in nodes if isinstance(n, dict) and str(n.get("id") or n.get("node_id")) == node_id),
            None,
        )
        if not target_node:
            raise StudioError("node_not_found", f"Node not found in canvas: {node_id}", 404)

        aid = str(
            data.get("asset_id")
            or target_node.get("active_asset_id")
            or target_node.get("asset_id")
            or ((target_node.get("stack_asset_ids") or [None])[-1] or "")
        ).strip()
        if not aid:
            raise StudioError("node_missing_asset", "Target node does not reference a splittable image asset", 422)

        tid = str(crow.get("task_id") or STUDIO_WORKSPACE_TASK_ID).strip() or STUDIO_WORKSPACE_TASK_ID
        split_res = self.split_grid({"asset_id": aid, "grid": grid, "task_id": tid})
        children = split_res["children"]

        base_x = float(target_node.get("x") or 100.0) + 360.0
        base_y = float(target_node.get("y") or 100.0)
        cols = 2 if grid == "2x2" else 3
        created_nodes: list[dict[str, Any]] = []
        created_edges: list[dict[str, Any]] = []

        for i, ch in enumerate(children):
            r = i // cols
            c = i % cols
            cnid = f"{node_id}_cell_{i + 1}_{uuid.uuid4().hex[:4]}"
            cnode = {
                "id": cnid,
                "type": "asset",
                "title": f"{target_node.get('title') or 'Grid'} #{i + 1}",
                "x": base_x + c * 270.0,
                "y": base_y + (r - (cols - 1) / 2.0) * 230.0,
                "asset_id": ch["asset_id"],
                "active_asset_id": ch["asset_id"],
                "stack_asset_ids": [ch["asset_id"]],
                "short_alias": ch.get("short_alias") or "",
            }
            cedge = {
                "id": f"e_{node_id}_{cnid}",
                "source": node_id,
                "target": cnid,
                "role": "first_frame",
                "slot_index": 1,
            }
            nodes.append(cnode)
            edges.append(cedge)
            created_nodes.append(cnode)
            created_edges.append(cedge)

        updated = self.db.update_canvas(canvas_id, nodes_json=nodes, edges_json=edges)
        self._notify_change()
        return {
            "ok": True,
            "canvas": self._enrich_canvas(updated or crow),
            "created_nodes": created_nodes,
            "created_edges": created_edges,
            "children_assets": children,
        }

    # ==================================================================
    # 9. Sample Asset Import & Interactive Mock Showcase Seeding
    # ==================================================================
    def seed_demo_showcase_if_empty(self) -> dict[str, Any]:
        """Populate a rich, idempotent English demo workspace on first mock launch
        when the runtime database is empty (subjects @Nova and @Atlas, versioned
        keyframes + 2x2 storyboard grid, 2 tasks for approval & QC review, and an
        8-node 2D production canvas). Never overwrites existing user data.
        """
        with self._lock:
            if self.db.get_meta("demo_showcase_seeded") == "1":
                return {"ok": True, "seeded": False, "reason": "already_seeded"}
            existing_canvases = self.db.list_canvases()
            existing_subjects = self.db.list_subjects()
            existing_tasks = [
                t for t in self.db.list_tasks() if str(t.get("id") or "") != STUDIO_WORKSPACE_TASK_ID
            ]
            if existing_canvases or existing_subjects or existing_tasks:
                self.db.set_meta("demo_showcase_seeded", "1")
                return {"ok": True, "seeded": False, "reason": "existing_data"}

            # 1) Seed @Nova primary subject
            nova_res = self.seed_demo_subject()
            nova_subj = nova_res["subject"]
            ws_assets_dir = self._task_assets_dir(STUDIO_WORKSPACE_TASK_ID)
            voice_dir = ws_assets_dir / "voice"
            voice_dir.mkdir(parents=True, exist_ok=True)

            # 2) Seed @Atlas co-lead subject
            atlas_face_p = ws_assets_dir / "02-atlas-lead-face.png"
            atlas_full_p = ws_assets_dir / "02-atlas-lead-full.png"
            atlas_voice_p = voice_dir / "atlas_voice_seed.wav"
            _render_pop_placeholder_png(
                atlas_face_p,
                width=1440,
                height=2560,
                title="ATLAS FACE ANCHOR",
                subtitle="02-atlas-lead-face.png (9:16 portrait)",
                seed=2026120201,
                version_num=1,
                accent_rgb=(79, 172, 254),
            )
            _render_pop_placeholder_png(
                atlas_full_p,
                width=1440,
                height=2560,
                title="ATLAS FULL BODY ANCHOR",
                subtitle="02-atlas-lead-full.png (9:16 full body)",
                seed=2026120202,
                version_num=1,
                accent_rgb=(56, 211, 159),
            )
            _create_silent_or_tone_wav(atlas_voice_p, duration_sec=3.0, sample_rate=32000)

            atlas_face_asset = self._register_file_as_asset(
                asset_id="ast_atlas_face_v1",
                file_path=atlas_face_p,
                task_id=STUDIO_WORKSPACE_TASK_ID,
                category="portrait",
                asset_usage_role="character",
                role_key="B_FACE",
                short_alias="AtlasFace",
                version_group_id="vg_atlas_face",
                version_num=1,
                is_starred=True,
                gen_meta={"seeded": "demo_showcase"},
            )
            atlas_full_asset = self._register_file_as_asset(
                asset_id="ast_atlas_full_v1",
                file_path=atlas_full_p,
                task_id=STUDIO_WORKSPACE_TASK_ID,
                category="portrait",
                asset_usage_role="character",
                role_key="B_FULL",
                short_alias="AtlasFull",
                version_group_id="vg_atlas_full",
                version_num=1,
                is_starred=True,
                gen_meta={"seeded": "demo_showcase"},
            )
            atlas_voice_asset = self._register_file_as_asset(
                asset_id="ast_atlas_voice_seed",
                file_path=atlas_voice_p,
                task_id=STUDIO_WORKSPACE_TASK_ID,
                category="voice",
                asset_usage_role="voice",
                role_key="B_2",
                short_alias="AtlasVoice",
                version_group_id="vg_atlas_voice",
                version_num=1,
                is_starred=True,
                gen_meta={"seeded": "demo_showcase"},
            )
            atlas_row = self.db.upsert_subject(
                {
                    "subject_id": "subj_atlas",
                    "short_name": "Atlas",
                    "subject_type": "person",
                    "anchor_asset_ids": [atlas_face_asset["asset_id"], atlas_full_asset["asset_id"]],
                    "default_voice_asset_id": atlas_voice_asset["asset_id"],
                    "identity_desc_en": (
                        "a sharp-featured male cinematographer in his late twenties wearing a matte charcoal utility jacket "
                        "with short cropped hair and focused studio gaze"
                    ),
                    "retention_rule_en": DEMO_RETENTION_EN,
                }
            )
            atlas_subj = self._format_subject_public(atlas_row)

            # 3) Render versioned keyframe & storyboard grid showcase assets
            rooftop_v1_p = ws_assets_dir / "neon_rooftop_keyframe_v1.png"
            rooftop_v2_p = ws_assets_dir / "neon_rooftop_keyframe_v2.png"
            wardrobe_p = ws_assets_dir / "nova_cyber_jacket_4mp_v1.png"
            grid2x2_p = ws_assets_dir / "neon_storyboard_grid_2x2.png"
            _render_pop_placeholder_png(
                rooftop_v1_p,
                width=1440,
                height=2560,
                title="NEON ROOFTOP KEYFRAME",
                subtitle="Rain-soaked skyline wide plate (v1 concept)",
                seed=2026120301,
                version_num=1,
                accent_rgb=(162, 132, 255),
            )
            _render_pop_placeholder_png(
                rooftop_v2_p,
                width=1440,
                height=2560,
                title="NEON ROOFTOP KEYFRAME",
                subtitle="High-contrast cyan rim light (v2 starred)",
                seed=2026120302,
                version_num=2,
                accent_rgb=(0, 212, 170),
            )
            _render_pop_placeholder_png(
                wardrobe_p,
                width=1440,
                height=2560,
                title="NOVA CYBER JACKET 4MP",
                subtitle="@Nova identity-locked studio wardrobe look",
                seed=2026120401,
                version_num=1,
                accent_rgb=(255, 138, 76),
            )
            _render_pop_placeholder_png(
                grid2x2_p,
                width=1536,
                height=1536,
                title="ACTION STORYBOARD 2X2",
                subtitle="4 sequential beats (ready for 0-CCU grid split)",
                seed=2026120409,
                version_num=1,
                accent_rgb=(255, 210, 63),
                grid_cells=4,
            )

            rooftop_v1 = self._register_file_as_asset(
                asset_id="ast_demo_rooftop_v1",
                file_path=rooftop_v1_p,
                task_id=STUDIO_WORKSPACE_TASK_ID,
                category="scene",
                asset_usage_role="scene",
                role_key="SCENE_ROOFTOP",
                short_alias="NeonRooftop",
                version_group_id="vg_demo_rooftop",
                version_num=1,
                is_starred=False,
                gen_meta={"seeded": "demo_showcase", "seed": 2026120301},
            )
            rooftop_v2 = self._register_file_as_asset(
                asset_id="ast_demo_rooftop_v2",
                file_path=rooftop_v2_p,
                task_id=STUDIO_WORKSPACE_TASK_ID,
                category="scene",
                asset_usage_role="scene",
                role_key="SCENE_ROOFTOP",
                short_alias="NeonRooftop",
                version_group_id="vg_demo_rooftop",
                version_num=2,
                is_starred=True,
                gen_meta={"seeded": "demo_showcase", "seed": 2026120302},
            )
            wardrobe_v1 = self._register_file_as_asset(
                asset_id="ast_demo_nova_wardrobe_v1",
                file_path=wardrobe_p,
                task_id=STUDIO_WORKSPACE_TASK_ID,
                category="portrait",
                asset_usage_role="character",
                role_key="NOVA_LOOK",
                short_alias="NovaLook4MP",
                version_group_id="vg_demo_nova_wardrobe",
                version_num=1,
                is_starred=True,
                parent_asset_ids=list(nova_subj.get("anchor_asset_ids") or []),
                gen_meta={"seeded": "demo_showcase", "seed": 2026120401},
            )
            grid_asset = self._register_file_as_asset(
                asset_id="ast_demo_grid_2x2",
                file_path=grid2x2_p,
                task_id=STUDIO_WORKSPACE_TASK_ID,
                category="scene",
                asset_usage_role="storyboard",
                role_key="GRID_2X2",
                short_alias="ActionGrid2x2",
                version_group_id="vg_demo_grid_2x2",
                version_num=1,
                is_starred=True,
                parent_asset_ids=[wardrobe_v1["asset_id"], rooftop_v2["asset_id"]],
                gen_meta={"seeded": "demo_showcase", "grid": "2x2", "seed": 2026120409},
            )

            # 4) Seed Task 1: Pending Approval (ready for desktop & mobile CCU-cap approval)
            ts = now_iso()
            t1_id = "task_demo_neon_skyline"
            t1_dir = self.data_dir / "tasks" / t1_id
            t1_assets_dir = t1_dir / "assets"
            t1_assets_dir.mkdir(parents=True, exist_ok=True)
            nova_face_row = self.db.get_media_asset(nova_res["seeded_assets"][0]["asset_id"]) or {}
            nova_voice_row = self.db.get_media_asset(nova_res["seeded_assets"][2]["asset_id"]) or {}
            nova_face_src = Path(str(nova_face_row.get("local_path") or (ws_assets_dir / "01-nova-host-face.png")))
            nova_voice_src = Path(str(nova_voice_row.get("local_path") or (ws_assets_dir / "voice" / "nova_voice_seed.wav")))
            shutil.copy2(nova_face_src, t1_assets_dir / "01-nova-host-face.png")
            shutil.copy2(atlas_face_p, t1_assets_dir / "02-atlas-lead-face.png")
            shutil.copy2(rooftop_v2_p, t1_assets_dir / "neon_rooftop_keyframe_v2.png")
            shutil.copy2(nova_voice_src, t1_assets_dir / "nova_voice_seed.wav")

            t1_cfg = {
                "project_id": "sample-01-neon-skyline",
                "title": "Neon Skyline Trailer (Ep.01)",
                "pipeline_mode": "ref2va",
                "width": 768,
                "height": 1344,
                "fps": 24,
                "quality_profiles": {
                    "speed": {"width": 768, "height": 1344, "steps": 4},
                    "standard": {"width": 768, "height": 1344, "steps": 8},
                },
                "input_assets": {
                    "images": {
                        "nova_face": {
                            "filename": "01-nova-host-face.png",
                            "drive_file_id": "demo_drive_nova_face",
                            "sha256": str(nova_face_row.get("local_sha256") or "demo_sha_nova_face"),
                        },
                        "atlas_face": {
                            "filename": "02-atlas-lead-face.png",
                            "drive_file_id": "demo_drive_atlas_face",
                            "sha256": str(atlas_face_asset.get("local_sha256") or atlas_face_asset.get("sha256") or "demo_sha_atlas_face"),
                        },
                        "neon_rooftop": {
                            "filename": "neon_rooftop_keyframe_v2.png",
                            "drive_file_id": "demo_drive_rooftop_v2",
                            "sha256": str(rooftop_v2.get("local_sha256") or rooftop_v2.get("sha256") or "demo_sha_rooftop_v2"),
                        },
                    },
                    "voice_seeds": {
                        "Nova": {
                            "filename": "nova_voice_seed.wav",
                            "speaker": "Nova",
                            "drive_file_id": "demo_drive_nova_voice",
                            "sha256": str(nova_voice_row.get("local_sha256") or "demo_sha_nova_voice"),
                        },
                    },
                },
                "shots": [
                    {
                        "shot_id": "S1",
                        "title": "Rooftop Arrival Establishing",
                        "frames": 124,
                        "speaker": "Nova",
                        "seeds": [2026120501],
                        "ref_images": ["01-nova-host-face.png", "neon_rooftop_keyframe_v2.png"],
                        "ref_audios": ["nova_voice_seed.wav"],
                        "ui_raw_prompt": "@Nova @NeonRooftop walks toward the wet rooftop edge as dusk city lights flicker",
                        "prompt": (
                            "<Subject 1> from <Picture 1> enters the rain-slick rooftop terrace from <Picture 2>. "
                            "Slow tracking medium-wide shot with crisp practical neon reflections. "
                            "<d>[English]Grid online.</d>"
                        ),
                    },
                    {
                        "shot_id": "S2",
                        "title": "Counter-Shot Comms Check",
                        "frames": 124,
                        "seeds": [2026120502],
                        "ref_images": ["02-atlas-lead-face.png", "neon_rooftop_keyframe_v2.png"],
                        "ref_audios": [],
                        "ui_raw_prompt": "@Atlas @NeonRooftop checks handheld telemetry slate under sodium streetlights",
                        "prompt": (
                            "<Subject 1> from <Picture 1> studies a compact telemetry display on the rooftop from <Picture 2>, "
                            "subtle push-in close-up with natural filmic depth of field."
                        ),
                    },
                    {
                        "shot_id": "S3",
                        "title": "Two-Shot Horizon Lock",
                        "frames": 124,
                        "speaker": "Nova",
                        "seeds": [2026120503],
                        "ref_images": ["01-nova-host-face.png", "02-atlas-lead-face.png", "neon_rooftop_keyframe_v2.png"],
                        "ref_audios": ["nova_voice_seed.wav"],
                        "ui_raw_prompt": "@Nova @Atlas @NeonRooftop exchange a determined glance before launching the render cluster",
                        "prompt": (
                            "<Subject 1> from <Picture 1> and <Subject 2> from <Picture 2> stand side by side on <Picture 3>. "
                            "<d>[English]Launch nodes.</d>"
                        ),
                    },
                    {
                        "shot_id": "S4",
                        "title": "Final Skyline Pull-Back",
                        "frames": 90,
                        "seeds": [2026120504],
                        "ref_images": ["neon_rooftop_keyframe_v2.png"],
                        "ref_audios": [],
                        "ui_raw_prompt": "@NeonRooftop smooth aerial crane pull-back revealing full neon skyline",
                        "prompt": (
                            "Smooth crane pull-back from <Picture 1>, revealing the illuminated metropolitan skyline at blue hour."
                        ),
                    },
                ],
            }
            t1_cfg_path = t1_dir / "project_config.json"
            _, t1_sha = save_json_utf8_no_bom(t1_cfg_path, t1_cfg)
            t1_self_check = {
                "passed": True,
                "checked_at": ts,
                "config_sha256": t1_sha,
                "items": {
                    "json_schema": {"ok": True, "level": "ok", "detail": "4 shots validated (768x1344 @ 24fps)"},
                    "assets": {"ok": True, "level": "ok", "detail": "All 4 referenced assets present in local assets/"},
                    "audio_spec": {"ok": True, "level": "ok", "detail": "Reference voice WAV verified (32kHz stereo)"},
                },
            }
            self.db.create_task(
                {
                    "id": t1_id,
                    "title": "Neon Skyline Trailer (Ep.01)",
                    "source_type": "template",
                    "source_template_name": "sample-01-neon-skyline",
                    "status": "pending_approval",
                    "profile": "standard",
                    "shots_selection": "ALL",
                    "max_minutes": 45.0,
                    "config_path": str(t1_cfg_path),
                    "config_sha256": t1_sha,
                    "shot_count": 4,
                    "est_minutes": 28.8,
                    "est_ccu": 4.82,
                    "self_check_json": t1_self_check,
                    "self_check_at": ts,
                    "sort_order": 1,
                }
            )

            # 5) Seed Task 2: Completed task with multi-take QC previews for /review and /m/review
            t2_id = "task_demo_nova_lookbook"
            t2_dir = self.data_dir / "tasks" / t2_id
            t2_assets_dir = t2_dir / "assets"
            t2_assets_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(wardrobe_p, t2_assets_dir / "nova_cyber_jacket_4mp_v1.png")
            shutil.copy2(nova_voice_src, t2_assets_dir / "nova_voice_seed.wav")

            t2_cfg = {
                "project_id": "studio-lookbook-nova",
                "title": "Studio Lookbook - @Nova Campaign",
                "pipeline_mode": "ref2va",
                "width": 768,
                "height": 1344,
                "fps": 24,
                "quality_profiles": {
                    "speed": {"width": 768, "height": 1344, "steps": 4},
                    "standard": {"width": 768, "height": 1344, "steps": 8},
                },
                "input_assets": {
                    "images": {
                        "nova_wardrobe": {
                            "filename": "nova_cyber_jacket_4mp_v1.png",
                            "drive_file_id": "demo_drive_nova_wardrobe",
                            "sha256": str(wardrobe_v1.get("local_sha256") or wardrobe_v1.get("sha256") or "demo_sha_nova_wardrobe"),
                        },
                    },
                    "voice_seeds": {
                        "Nova": {
                            "filename": "nova_voice_seed.wav",
                            "speaker": "Nova",
                            "drive_file_id": "demo_drive_nova_voice",
                            "sha256": str(nova_voice_row.get("local_sha256") or "demo_sha_nova_voice"),
                        },
                    },
                },
                "shots": [
                    {
                        "shot_id": "S1",
                        "title": "Hero Walk-In Medium",
                        "frames": 124,
                        "speaker": "Nova",
                        "seeds": [2026120311, 2026120399],
                        "ref_images": ["nova_cyber_jacket_4mp_v1.png"],
                        "ref_audios": ["nova_voice_seed.wav"],
                        "prompt": (
                            "<Subject 1> from <Picture 1> steps into soft architectural studio light with confident posture. "
                            "<d>[English]Lookbook live.</d>"
                        ),
                    },
                    {
                        "shot_id": "S2",
                        "title": "Fabric Detail Turnaround",
                        "frames": 90,
                        "seeds": [2026120312],
                        "ref_images": ["nova_cyber_jacket_4mp_v1.png"],
                        "ref_audios": [],
                        "prompt": "Smooth three-quarter orbit highlighting jacket weave and natural lighting falloff.",
                    },
                    {
                        "shot_id": "S3",
                        "title": "Closing Portrait Smile",
                        "frames": 124,
                        "speaker": "Nova",
                        "seeds": [2026120313],
                        "ref_images": ["nova_cyber_jacket_4mp_v1.png"],
                        "ref_audios": ["nova_voice_seed.wav"],
                        "prompt": (
                            "<Subject 1> holds steady eye contact with a warm studio smile. "
                            "<d>[English]Frame ready.</d>"
                        ),
                    },
                ],
            }
            t2_cfg_path = t2_dir / "project_config.json"
            _, t2_sha = save_json_utf8_no_bom(t2_cfg_path, t2_cfg)
            self.db.create_task(
                {
                    "id": t2_id,
                    "title": "Studio Lookbook - @Nova Campaign",
                    "source_type": "template",
                    "source_template_name": "studio-lookbook-nova",
                    "status": "completed",
                    "profile": "standard",
                    "shots_selection": "ALL",
                    "max_minutes": 40.0,
                    "config_path": str(t2_cfg_path),
                    "config_sha256": t2_sha,
                    "shot_count": 3,
                    "est_minutes": 21.5,
                    "est_ccu": 3.60,
                    "actual_ccu": 3.42,
                    "self_check_json": {"passed": True, "checked_at": ts, "config_sha256": t2_sha, "items": {}},
                    "self_check_at": ts,
                    "sort_order": 2,
                }
            )

            # Generate lightweight preview frames (and small mp4 clips if local ffmpeg exists) for Task 2 takes
            batch_dir = t2_dir / "outputs" / "standard_20261205-093000"
            batch_dir.mkdir(parents=True, exist_ok=True)
            ffmpeg_bin = resolve_media_bin("ffmpeg", self._get_cfg())
            qc_reports: list[dict[str, Any]] = []
            take_specs = [
                ("S1", "S1_2026120501", 2026120311, 1, (255, 210, 63)),
                ("S1", "S1_2026120502", 2026120399, 2, (0, 212, 170)),
                ("S2", "S2_2026120501", 2026120312, 1, (255, 107, 157)),
                ("S3", "S3_2026120501", 2026120313, 1, (79, 172, 254)),
            ]
            for sid, srid, seed_v, vnum, rgb in take_specs:
                sub = batch_dir / srid
                qcf = sub / "qc_frames"
                qcf.mkdir(parents=True, exist_ok=True)
                start_jpg = qcf / f"{srid}_start.jpg"
                mid_jpg = qcf / f"{srid}_mid.jpg"
                end_jpg = qcf / f"{srid}_end.jpg"
                tmp_png = qcf / f".tmp_{srid}.png"
                _render_pop_placeholder_png(
                    tmp_png,
                    width=540,
                    height=960,
                    title=f"LOOKBOOK {sid} TAKE v{vnum}",
                    subtitle=f"{srid} | QC PASSED | 1080x1920 24fps",
                    seed=seed_v,
                    version_num=vnum,
                    accent_rgb=rgb,
                )
                if Image is not None and tmp_png.is_file():
                    with Image.open(tmp_png) as im_src:
                        im_rgb = im_src.convert("RGB")
                        im_rgb.save(start_jpg, format="JPEG", quality=88)
                        im_rgb.save(mid_jpg, format="JPEG", quality=88)
                        im_rgb.save(end_jpg, format="JPEG", quality=88)
                    try:
                        tmp_png.unlink()
                    except OSError:
                        pass

                mp4_9x16 = sub / f"{srid}_9x16_1080x1920.mp4"
                if ffmpeg_bin and start_jpg.is_file():
                    try:
                        subprocess.run(
                            [
                                ffmpeg_bin,
                                "-y",
                                "-loop",
                                "1",
                                "-t",
                                "1.5",
                                "-i",
                                str(start_jpg),
                                "-f",
                                "lavfi",
                                "-t",
                                "1.5",
                                "-i",
                                "anullsrc=r=48000:cl=stereo",
                                "-c:v",
                                "libx264",
                                "-preset",
                                "veryfast",
                                "-pix_fmt",
                                "yuv420p",
                                "-r",
                                "24",
                                "-c:a",
                                "aac",
                                "-ar",
                                "48000",
                                "-ac",
                                "2",
                                "-shortest",
                                str(mp4_9x16),
                            ],
                            capture_output=True,
                            timeout=12,
                            check=False,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    except Exception:
                        pass

                meta_obj = {
                    "shot_id": sid,
                    "shot_run_id": srid,
                    "seed": seed_v,
                    "profile": "standard",
                    "frames": 124 if sid == "S1" else 90,
                    "fps": 24,
                    "width": 1080,
                    "height": 1920,
                    "duration_sec": 5.17 if sid == "S1" else 3.75,
                    "color_primaries": "bt709",
                }
                save_json_utf8_no_bom(sub / f"{srid}_meta.json", meta_obj)
                qc_reports.append(
                    {
                        "shot_id": sid,
                        "shot_run_id": srid,
                        "passed": True,
                        "frames": meta_obj["frames"],
                        "expected_frames": meta_obj["frames"],
                        "width": 1080,
                        "height": 1920,
                        "duration_sec": meta_obj["duration_sec"],
                        "audio_sample_rate": 48000,
                        "audio_channels": 2,
                        "audio_truncated": False,
                        "color_drift_delta": 1.4,
                    }
                )

            save_json_utf8_no_bom(
                batch_dir / "qc_and_preview_summary.json",
                {
                    "task_id": t2_id,
                    "batch_name": batch_dir.name,
                    "estimated_used_ccu": 3.42,
                    "phase_timings_sec": {"bootstrap_wall_sec": 48.0},
                    "qc_reports": qc_reports,
                },
            )
            self.db.upsert_shot_review(
                t2_id,
                "S1",
                selected_shot_run_id="S1_2026120502",
                lip_sync=True,
                tone_emotion=True,
                motion_feel=True,
                finalized=True,
                finalized_at=ts,
            )
            self.db.upsert_shot_review(
                t2_id,
                "S2",
                selected_shot_run_id="S2_2026120501",
                lip_sync=True,
                tone_emotion=True,
                motion_feel=True,
                finalized=True,
                finalized_at=ts,
            )
            self.db.upsert_shot_review(
                t2_id,
                "S3",
                selected_shot_run_id="S3_2026120501",
                lip_sync=True,
                tone_emotion=False,
                motion_feel=True,
                finalized=False,
            )

            # 6) Create flagship 8-node 2D Production Canvas linked to Task 1
            demo_nodes = [
                {
                    "id": "node_nova_subj",
                    "type": "subject",
                    "title": "@Nova - Lead Subject",
                    "x": 60.0,
                    "y": 60.0,
                    "subject_id": nova_subj["subject_id"],
                    "asset_id": nova_res["seeded_assets"][0]["asset_id"],
                    "active_asset_id": nova_res["seeded_assets"][0]["asset_id"],
                    "stack_asset_ids": list(nova_subj.get("anchor_asset_ids") or []),
                    "short_alias": "Nova",
                },
                {
                    "id": "node_atlas_subj",
                    "type": "subject",
                    "title": "@Atlas - Co-Lead Subject",
                    "x": 60.0,
                    "y": 380.0,
                    "subject_id": atlas_subj["subject_id"],
                    "asset_id": atlas_face_asset["asset_id"],
                    "active_asset_id": atlas_face_asset["asset_id"],
                    "stack_asset_ids": list(atlas_subj.get("anchor_asset_ids") or []),
                    "short_alias": "Atlas",
                },
                {
                    "id": "node_city_ref",
                    "type": "asset",
                    "title": "Neon Rooftop Plate (v2)",
                    "x": 60.0,
                    "y": 700.0,
                    "asset_id": rooftop_v2["asset_id"],
                    "active_asset_id": rooftop_v2["asset_id"],
                    "stack_asset_ids": [rooftop_v1["asset_id"], rooftop_v2["asset_id"]],
                    "version_group_id": "vg_demo_rooftop",
                    "short_alias": "NeonRooftop",
                },
                {
                    "id": "node_img_wardrobe",
                    "type": "h3_image",
                    "title": "Image Gen - @Nova 4MP Look",
                    "x": 430.0,
                    "y": 80.0,
                    "asset_id": wardrobe_v1["asset_id"],
                    "active_asset_id": wardrobe_v1["asset_id"],
                    "stack_asset_ids": [wardrobe_v1["asset_id"]],
                    "version_group_id": "vg_demo_nova_wardrobe",
                    "raw_prompt": "@Nova standing on @NeonRooftop wearing matte charcoal cyber jacket /real_skin",
                },
                {
                    "id": "node_img_grid",
                    "type": "h3_image",
                    "title": "Image Gen - 2x2 Storyboard",
                    "x": 430.0,
                    "y": 460.0,
                    "asset_id": grid_asset["asset_id"],
                    "active_asset_id": grid_asset["asset_id"],
                    "stack_asset_ids": [grid_asset["asset_id"]],
                    "version_group_id": "vg_demo_grid_2x2",
                    "raw_prompt": "@Nova @Atlas action beats on @NeonRooftop /grid2x2",
                },
                {
                    "id": "node_vid_s1",
                    "type": "h3_video",
                    "title": "Shot S1 - Rooftop Arrival",
                    "shot_id": "S1",
                    "x": 840.0,
                    "y": 80.0,
                    "asset_id": wardrobe_v1["asset_id"],
                    "active_asset_id": wardrobe_v1["asset_id"],
                    "dialogue_text": "Grid online.",
                    "raw_prompt": "@Nova @NeonRooftop walks toward rooftop edge under dusk neon skyline",
                },
                {
                    "id": "node_vid_s2",
                    "type": "h3_video",
                    "title": "Shot S2 - Comms Counter-Shot",
                    "shot_id": "S2",
                    "x": 840.0,
                    "y": 440.0,
                    "asset_id": atlas_face_asset["asset_id"],
                    "active_asset_id": atlas_face_asset["asset_id"],
                    "dialogue_text": "Launch nodes.",
                    "raw_prompt": "@Atlas checks handheld telemetry slate under warm streetlights",
                },
                {
                    "id": "node_delivery",
                    "type": "delivery",
                    "title": "Final Delivery - 9:16 BT.709",
                    "x": 1240.0,
                    "y": 250.0,
                    "task_id": t1_id,
                },
            ]
            demo_edges = [
                {"id": "e_nova_wardrobe", "source": "node_nova_subj", "target": "node_img_wardrobe", "role": "subject", "slot_index": 1},
                {"id": "e_city_wardrobe", "source": "node_city_ref", "target": "node_img_wardrobe", "role": "scene", "slot_index": 2},
                {"id": "e_nova_grid", "source": "node_nova_subj", "target": "node_img_grid", "role": "subject", "slot_index": 1},
                {"id": "e_atlas_grid", "source": "node_atlas_subj", "target": "node_img_grid", "role": "subject", "slot_index": 2},
                {"id": "e_city_grid", "source": "node_city_ref", "target": "node_img_grid", "role": "scene", "slot_index": 3},
                {"id": "e_wardrobe_s1", "source": "node_img_wardrobe", "target": "node_vid_s1", "role": "first_frame", "slot_index": 1},
                {"id": "e_city_s1", "source": "node_city_ref", "target": "node_vid_s1", "role": "scene", "slot_index": 2},
                {"id": "e_atlas_s2", "source": "node_atlas_subj", "target": "node_vid_s2", "role": "subject", "slot_index": 1},
                {"id": "e_grid_s2", "source": "node_img_grid", "target": "node_vid_s2", "role": "scene", "slot_index": 2},
                {"id": "e_s1_deliv", "source": "node_vid_s1", "target": "node_delivery", "role": "clip", "slot_index": 1},
                {"id": "e_s2_deliv", "source": "node_vid_s2", "target": "node_delivery", "role": "clip", "slot_index": 2},
            ]
            self.db.create_canvas(
                {
                    "canvas_id": "canvas_demo_neon_skyline",
                    "task_id": t1_id,
                    "title": "Neon Skyline Trailer - 2D Production Graph",
                    "viewport_json": {"x": 40, "y": 30, "zoom": 0.85},
                    "nodes_json": demo_nodes,
                    "edges_json": demo_edges,
                }
            )
            self.db.set_meta("demo_showcase_seeded", "1")
            self.db.add_event(
                "demo_seeded",
                "Initialized interactive mock demo workspace (@Nova, @Atlas, 2 production tasks, 8-node 2D canvas)",
            )
            self._notify_change()
            return {"ok": True, "seeded": True, "canvas_id": "canvas_demo_neon_skyline"}

    def sync_g4_samples_and_ledger(
        self,
        *,
        samples_dir: str | Path | None = None,
        ledger_entry: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Idempotently scan studio_samples (including images/ and videos/) into studio_workspace and optionally record a ledger entry."""
        cfg = self._get_cfg()
        sdir = Path(samples_dir) if samples_dir else Path(resolve_studio_samples_dir(self.data_dir, cfg))
        seeded = self.seed_demo_subject(samples_dir_override=sdir)
        ws_assets_dir = self._task_assets_dir(STUDIO_WORKSPACE_TASK_ID)
        ws_outputs_dir = self.data_dir / "tasks" / STUDIO_WORKSPACE_TASK_ID / "outputs" / "g4_samples"

        sample_label_rules: tuple[tuple[str, str, str, int, bool], ...] = (
            ("exp1_sign_official", "EncoderCompare_OfficialNVFP4", "vg_g4_exp1_encoder", 1, False),
            ("exp1_sign_shared", "EncoderCompare_SharedHeretic", "vg_g4_exp1_encoder", 2, True),
            ("exp2_nova_wardrobe", "NovaStudioWardrobe", "vg_g4_exp2_wardrobe", 1, True),
            ("exp3b_prompt_legacy", "PortraitLegacy_GrainControl", "vg_g4_exp3_skin", 1, False),
            ("exp3a_prompt_smooth", "PortraitCompiler_NaturalSkin", "vg_g4_exp3_skin", 2, True),
            ("exp4a_nova_outfit_4mp", "NovaOutfitAnchor_4MP", "vg_g4_exp4_outfit", 1, True),
            ("exp4b_nova_outfit_16mp", "NovaOutfitMaster_16MP", "vg_g4_exp4_outfit", 2, False),
            ("S1_4mp_", "NovaVideoClip_4MPSource", "vg_g4_exp4_video", 1, True),
            ("S2_16mp_", "NovaVideoClip_16MPSource", "vg_g4_exp4_video", 2, False),
        )

        imported_assets: list[dict[str, Any]] = []
        if sdir.is_dir():
            # Collect media files from top-level, images/, and videos/ (skipping inputs/ duplicates)
            cand_files: list[Path] = []
            for fp in sorted(sdir.rglob("*")):
                if not fp.is_file() or fp.name.startswith("."):
                    continue
                rel_parts = [p.lower() for p in fp.relative_to(sdir).parts]
                if "inputs" in rel_parts or "logs_and_seeds" in rel_parts:
                    continue
                ext = fp.suffix.lower()
                if ext in (".png", ".jpg", ".jpeg", ".webp"):
                    cand_files.append(fp)
                elif ext == ".mp4" and "_raw_" not in fp.name:
                    cand_files.append(fp)
                elif ext == ".wav" and len(rel_parts) == 1:
                    cand_files.append(fp)

            def _sort_sample_key(p: Path) -> tuple[int, str]:
                for idx_r, (prefix, _, _, v_ord, _) in enumerate(sample_label_rules):
                    if prefix.lower() in p.name.lower():
                        return (idx_r * 10 + v_ord, p.name)
                return (900, p.name)

            cand_files.sort(key=_sort_sample_key)

            for fp in cand_files:
                ext = fp.suffix.lower()
                _, f_sha, _ = compute_file_hashes(fp)
                existing_ws = [
                    a
                    for a in self.db.list_media_assets(task_id=STUDIO_WORKSPACE_TASK_ID)
                    if str(a.get("local_sha256") or "") == f_sha
                ]
                if existing_ws:
                    imported_assets.append(self._format_asset_with_versions(existing_ws[0]))
                    continue

                meta_json_path = fp.with_name(f"{fp.stem}_meta.json")
                if not meta_json_path.is_file() and "_9x16_" in fp.stem:
                    base_stem = fp.stem.split("_9x16_")[0]
                    alt_meta = fp.with_name(f"{base_stem}_meta.json")
                    if alt_meta.is_file():
                        meta_json_path = alt_meta
                sidecar_meta: dict[str, Any] = {}
                if meta_json_path.is_file():
                    try:
                        sidecar_meta = load_json_utf8(meta_json_path)
                    except Exception:
                        sidecar_meta = {}

                alias = fp.stem[:28]
                vgroup = f"vg_sample_{re.sub(r'_v[0-9]+$', '', fp.stem)[:28]}"
                vnum_override: int | None = None
                star_flag = True
                for prefix, lbl, vg_rule, v_ord, is_star in sample_label_rules:
                    if prefix.lower() in fp.name.lower():
                        alias = lbl
                        vgroup = vg_rule
                        vnum_override = v_ord
                        star_flag = is_star
                        break

                target_dir = ws_outputs_dir if ext == ".mp4" else ws_assets_dir
                target_dir.mkdir(parents=True, exist_ok=True)
                dest = self._unique_dest_path(target_dir, fp.name, content_sha256=f_sha)
                if os.path.realpath(fp) != os.path.realpath(dest):
                    shutil.copy2(fp, dest)

                cat = "voice" if ext == ".wav" else ("delivery_9x16" if ext == ".mp4" else "portrait")
                usage_role = "voice" if cat == "voice" else ("video" if ext == ".mp4" else "character")
                parent_ids: list[str] = []
                if "nova" in fp.name.lower() or "S1_4mp" in fp.name or "S2_16mp" in fp.name:
                    parent_ids = list(seeded["subject"].get("anchor_asset_ids") or [])

                pub = self._register_file_as_asset(
                    file_path=dest,
                    task_id=STUDIO_WORKSPACE_TASK_ID,
                    category=cat,
                    asset_usage_role=usage_role,
                    role_key=fp.stem[:32],
                    short_alias=alias,
                    version_group_id=vgroup,
                    version_num=vnum_override,
                    is_starred=star_flag,
                    parent_asset_ids=parent_ids,
                    gen_meta={
                        "source": "g4_live_sample",
                        "original_relpath": str(fp.relative_to(sdir)).replace("\\", "/"),
                        **{
                            k: sidecar_meta[k]
                            for k in ("prompt", "seed", "width", "height", "elapsed_sec", "encoder_profile", "vram_peak_mib")
                            if k in sidecar_meta
                        },
                    },
                )
                imported_assets.append(pub)

            # Build or update a visual comparison canvas whenever sample files are imported
            if imported_assets:
                showcase_cid = "cvs_g4_live_showcase"
                by_vg: dict[str, list[dict[str, Any]]] = {}
                for ia in imported_assets:
                    by_vg.setdefault(str(ia.get("version_group_id") or ""), []).append(ia)

                sc_nodes: list[dict[str, Any]] = [
                    {
                        "id": "node_nova_subj",
                        "type": "asset",
                        "title": "@Nova - Global Subject Anchor",
                        "x": 80.0,
                        "y": 200.0,
                        "subject_id": DEMO_SUBJECT_ID,
                        "asset_id": (seeded["subject"].get("anchor_asset_ids") or [None])[0],
                        "active_asset_id": (seeded["subject"].get("anchor_asset_ids") or [None])[0],
                        "stack_asset_ids": list(seeded["subject"].get("anchor_asset_ids") or []),
                        "short_alias": DEMO_SHORT_NAME,
                    }
                ]
                sc_edges: list[dict[str, Any]] = []
                col_idx = 0
                for vg_key, n_title in (
                    ("vg_g4_exp1_encoder", "Exp1 - Dual Encoder Comparison"),
                    ("vg_g4_exp2_wardrobe", "Exp2 - @Nova Wardrobe Lock"),
                    ("vg_g4_exp3_skin", "Exp3 - 16MP Natural Skin Pass"),
                    ("vg_g4_exp4_outfit", "Exp4 - Wardrobe Master (4MP/16MP)"),
                ):
                    grp = by_vg.get(vg_key) or []
                    if not grp:
                        continue
                    grp.sort(key=lambda x: int(x.get("version_num") or 1))
                    sids = [x["asset_id"] for x in grp]
                    starred = [x["asset_id"] for x in grp if x.get("is_starred")]
                    act_id = starred[-1] if starred else sids[-1]
                    nid = f"node_{vg_key}"
                    sc_nodes.append(
                        {
                            "id": nid,
                            "type": "h3_image",
                            "title": n_title,
                            "x": 460.0,
                            "y": 70.0 + col_idx * 220.0,
                            "asset_id": act_id,
                            "active_asset_id": act_id,
                            "stack_asset_ids": sids,
                            "version_group_id": vg_key,
                        }
                    )
                    if vg_key in ("vg_g4_exp2_wardrobe", "vg_g4_exp4_outfit"):
                        sc_edges.append(
                            {"id": f"e_nova_{nid}", "source": "node_nova_subj", "target": nid, "role": "subject", "slot_index": 1}
                        )
                    col_idx += 1

                vid_grp = by_vg.get("vg_g4_exp4_video") or []
                if vid_grp:
                    vid_grp.sort(key=lambda x: int(x.get("version_num") or 1))
                    vsids = [x["asset_id"] for x in vid_grp]
                    sc_nodes.append(
                        {
                            "id": "node_exp4_video",
                            "type": "h3_video",
                            "title": "Exp4 - Ref2VA Render (4MP vs 16MP)",
                            "x": 880.0,
                            "y": 420.0,
                            "asset_id": vsids[0],
                            "active_asset_id": vsids[0],
                            "stack_asset_ids": vsids,
                            "dialogue_text": "Hello everyone, I am Nova, ready for direct video handoff!",
                        }
                    )
                    if any(n["id"] == "node_vg_g4_exp4_outfit" for n in sc_nodes):
                        sc_edges.append(
                            {
                                "id": "e_exp4_img_vid",
                                "source": "node_vg_g4_exp4_outfit",
                                "target": "node_exp4_video",
                                "role": "subject",
                                "slot_index": 1,
                            }
                        )

                if self.db.get_canvas(showcase_cid):
                    self.db.update_canvas(showcase_cid, title="GPU Calibration Samples & Comparison Canvas", nodes_json=sc_nodes, edges_json=sc_edges)
                else:
                    self.db.create_canvas(
                        {
                            "canvas_id": showcase_cid,
                            "task_id": "",
                            "title": "GPU Calibration Samples & Comparison Canvas",
                            "viewport_json": {"x": 60, "y": 40, "zoom": 0.9},
                            "nodes_json": sc_nodes,
                            "edges_json": sc_edges,
                        }
                    )

        ledger_saved = None
        if isinstance(ledger_entry, dict) and ledger_entry.get("entry_id"):
            target_eid = str(ledger_entry["entry_id"]).strip()
            target_sess = str(ledger_entry.get("session") or "").strip()
            existing_entries = self.db.ledger_entries()
            dup_hit = next(
                (
                    e
                    for e in existing_entries
                    if str(e.get("id") or "") == target_eid
                    or (target_sess and str(e.get("session") or "").strip() == target_sess)
                ),
                None,
            )
            if dup_hit is not None and str(dup_hit.get("id") or "") != target_eid:
                # Prevent duplicate ledger row for the same session
                ledger_saved = dup_hit
            else:
                ledger_saved = self.db.insert_ledger_entry(
                    entry_id=target_eid,
                    date=str(ledger_entry.get("date") or datetime.now(TZ).strftime("%Y-%m-%d")),
                    project=str(ledger_entry.get("project") or "FrameGrid Studio GPU Calibration Run"),
                    machine=str(ledger_entry.get("machine") or "G4"),
                    session=target_sess,
                    ccu=float(ledger_entry["ccu"]) if ledger_entry.get("ccu") is not None else None,
                    ccu_is_estimate=bool(ledger_entry.get("ccu_is_estimate", False)),
                    usable_clips=ledger_entry.get("usable_clips"),
                    reruns=ledger_entry.get("reruns", 0),
                    unit_ccu_per_clip=ledger_entry.get("unit_ccu_per_clip"),
                    note=str(ledger_entry.get("note") or ""),
                    source=str(ledger_entry.get("source") or "colab usage measured balance delta"),
                    count_in_total=bool(ledger_entry.get("count_in_total", True)),
                    executor=str(ledger_entry.get("executor") or ""),
                    raw=ledger_entry.get("raw"),
                )

        self._notify_change()
        return {
            "ok": True,
            "demo_subject": seeded["subject"],
            "imported_count": len(imported_assets),
            "imported_assets": imported_assets,
            "ledger_entry": ledger_saved,
        }


def _studio_err_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, TaskError):
        return JSONResponse(
            {"error": exc.message, "reason": exc.code, "detail": exc.detail},
            status_code=exc.status_code,
        )
    log.exception("Unexpected Studio route error: %s", exc)
    return JSONResponse(
        {"error": f"Studio internal error: {exc}", "reason": "internal_studio_error", "detail": {}},
        status_code=500,
    )


async def _read_json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        obj = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise StudioError("invalid_json", f"Invalid JSON request body: {exc}", 422) from exc
    if not isinstance(obj, dict):
        raise StudioError("invalid_json", "Request body must be a JSON object", 422)
    return obj


def create_studio_router(studio: StudioManager) -> APIRouter:
    """Build Studio FastAPI router: subjects, @ prompt compiler, image batches, 0-CCU tools, shot sync, and 2D node canvas."""
    router = APIRouter()

    # -------------------- Subjects & Assets --------------------
    @router.get("/api/studio/subjects")
    async def api_studio_subjects_list():
        try:
            return await asyncio.to_thread(studio.list_subjects)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/studio/subjects")
    async def api_studio_subjects_upsert(request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.upsert_subject, body)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/studio/subjects/seed-demo")
    async def api_studio_subjects_seed_demo():
        try:
            return await asyncio.to_thread(studio.seed_demo_subject)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.get("/api/studio/assets")
    async def api_studio_assets_list(
        task_id: str | None = None,
        usage_role: str | None = None,
        starred_only: bool = Query(False),
        collapse_versions: bool = Query(False),
    ):
        try:
            return await asyncio.to_thread(
                studio.list_studio_assets,
                task_id=task_id,
                usage_role=usage_role,
                starred_only=starred_only,
                collapse_versions=collapse_versions,
            )
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/studio/assets/upload")
    async def api_studio_assets_upload(request: Request):
        try:
            ctype = (request.headers.get("content-type") or "").lower()
            if "multipart/form-data" in ctype:
                fields, uploaded = await _parse_multipart_upload(request)
                if uploaded is None:
                    raise StudioError("missing_file", "Attach a file in the 'file' form field", 422)
                fname, content = uploaded
                return await asyncio.to_thread(
                    studio.upload_studio_asset,
                    filename=fname,
                    content=content,
                    task_id=fields.get("task_id"),
                    category=str(fields.get("category") or "portrait"),
                    asset_usage_role=str(fields.get("asset_usage_role") or ""),
                    short_alias=str(fields.get("short_alias") or ""),
                    version_group_id=str(fields.get("version_group_id") or ""),
                )
            body = await _read_json_body(request)
            import base64

            b64 = str(body.get("content_base64") or "").strip()
            if not b64:
                raise StudioError("invalid_upload", "Use multipart/form-data to upload files", 400)
            return await asyncio.to_thread(
                studio.upload_studio_asset,
                filename=str(body.get("filename") or "upload.png"),
                content=base64.b64decode(b64),
                task_id=body.get("task_id"),
                category=str(body.get("category") or "portrait"),
                asset_usage_role=str(body.get("asset_usage_role") or ""),
                short_alias=str(body.get("short_alias") or ""),
                version_group_id=str(body.get("version_group_id") or ""),
            )
        except Exception as exc:
            return _studio_err_response(exc)

    @router.get("/api/studio/assets/{asset_id}/file")
    async def api_studio_asset_file(asset_id: str):
        try:
            fpath, mtype = await asyncio.to_thread(studio.resolve_asset_file_path, asset_id)
            return FileResponse(fpath, media_type=mtype, headers={"Cache-Control": "no-store"})
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/studio/assets/{asset_id}/star")
    async def api_studio_asset_star(asset_id: str, request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.star_asset, asset_id, body)
        except Exception as exc:
            return _studio_err_response(exc)

    # -------------------- Dual-Track Compiler & Image Batches --------------------
    @router.post("/api/studio/compile-prompt")
    async def api_studio_compile_prompt(request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.compile_prompt, body)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.get("/api/studio/batches")
    async def api_studio_batches_list(
        task_id: str | None = None,
        canvas_id: str | None = None,
        status: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ):
        try:
            return await asyncio.to_thread(
                studio.list_batches,
                task_id=task_id,
                canvas_id=canvas_id,
                status=status,
                limit=limit,
            )
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/studio/batches")
    async def api_studio_batches_create(request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.create_batch, body)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/studio/batches/{batch_id}/approve")
    async def api_studio_batches_approve(batch_id: str, request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.approve_batch, batch_id, body)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/studio/batches/{batch_id}/run")
    async def api_studio_batches_run(batch_id: str, request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.run_batch, batch_id, body)
        except Exception as exc:
            return _studio_err_response(exc)

    # -------------------- Zero-CCU Media Utilities --------------------
    @router.post("/api/studio/split-grid")
    async def api_studio_split_grid(request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.split_grid, body)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/studio/paste-back")
    async def api_studio_paste_back(request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.paste_back, body)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/studio/extract-frame")
    async def api_studio_extract_frame(request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.extract_frame, body)
        except Exception as exc:
            return _studio_err_response(exc)

    # -------------------- Shot Compilation & Ref Updates --------------------
    @router.post("/api/tasks/{task_id}/compile-shots")
    async def api_task_compile_shots(task_id: str, request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.compile_task_shots, task_id, body)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.get("/api/tasks/{task_id}/ref-updates")
    async def api_task_ref_updates(task_id: str):
        try:
            return await asyncio.to_thread(studio.get_task_ref_updates, task_id)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/tasks/{task_id}/apply-ref-update")
    async def api_task_apply_ref_update(task_id: str, request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.apply_task_ref_update, task_id, body)
        except Exception as exc:
            return _studio_err_response(exc)

    # -------------------- 2D Node Canvas --------------------
    @router.get("/api/canvases")
    async def api_canvases_list(task_id: str | None = None):
        try:
            return await asyncio.to_thread(studio.list_canvases, task_id)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/canvases")
    async def api_canvases_create(request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.create_canvas, body)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.get("/api/canvases/{canvas_id}")
    async def api_canvases_detail(canvas_id: str):
        try:
            return await asyncio.to_thread(studio.get_canvas, canvas_id)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.put("/api/canvases/{canvas_id}")
    async def api_canvases_update(canvas_id: str, request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.update_canvas, canvas_id, body)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/canvases/{canvas_id}/sync-task")
    async def api_canvases_sync_task(canvas_id: str, request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.sync_canvas_task, canvas_id, body)
        except Exception as exc:
            return _studio_err_response(exc)

    @router.post("/api/canvases/{canvas_id}/split-node")
    async def api_canvases_split_node(canvas_id: str, request: Request):
        try:
            body = await _read_json_body(request)
            return await asyncio.to_thread(studio.split_canvas_node, canvas_id, body)
        except Exception as exc:
            return _studio_err_response(exc)

    return router
