"""Local asset validation, 0-CCU first-frame precheck, and Google Drive sandbox sync engine.

Core design boundaries & safety invariants:
1. Credential isolation: reads only local <data_dir>/drive_client_secret.json and <data_dir>/drive_token.json.
   Authorization runs via google_auth_oauthlib.flow.InstalledAppFlow on a background thread; token refresh uses
   google-auth (120s early margin); REST calls go directly over httpx to Drive v3. Secrets, tokens, and
   resumable_session_uri never enter logs, SSE streams, or API responses.
2. Tiered read/write sandbox: browsing and imports are restricted to the workspace root ("FrameGrid-Studio");
   folder creation, uploads, and in-place manifest updates are restricted to the projects root ("Video-Projects").
   Every access walks the live parent chain via files.get (max_depth=16, uncached), blocking trashed items,
   shared drives, shortcuts (403), and non-downloadable Google Docs MIME types (422).
3. Zero delete, zero move, zero Colab leakage: no cloud deletion or parent reparenting operations exist in this
   module, and Drive credentials are never sent to or stored on Colab VMs.
4. Six-folder layout & strict verification: folders (00/01/02/03/04/90) are created lazily after lookup to avoid
   duplicates; name collisions with differing hashes return 409; completed uploads verify sha256/md5 via files.get,
   update 00-README-Index/panel_file_manifest.json (and .md), and backfill via TaskManager.backfill_drive_to_config.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default as email_default
import hashlib
import importlib.util
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import urljoin
import uuid
import wave
import subprocess

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
import httpx

from .config import (
    detect_cloud_sync_dir,
    resolve_drive_secret_path,
    resolve_drive_token_path,
    resolve_h3_dir,
    resolve_media_bin,
)
from .db import TZ, now_iso
from .tasks import (
    TaskError,
    is_placeholder_value,
    is_valid_asset_filename,
    load_json_utf8,
    save_json_utf8_no_bom,
)

try:
    from PIL import Image
except ImportError:  # pragma: no cover - Pillow is normally installed at runtime
    Image = None


log = logging.getLogger("panel.drive")

DRIVE_SANDBOX_ROOT_WORKSPACE = "fg_drive_root_workspace"
DRIVE_SANDBOX_ROOT_READ = DRIVE_SANDBOX_ROOT_WORKSPACE
DRIVE_SANDBOX_ROOT_PROJECTS = "fg_drive_root_projects"

DRIVE_SCOPES = ("https://www.googleapis.com/auth/drive",)
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
OAUTH_REVOKE_URL = "https://oauth2.googleapis.com/revoke"

DRIVE_FOLDER_MIME = "application/vnd.google-apps.folder"
DRIVE_SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
DRIVE_GOOGLE_APP_PREFIX = "application/vnd.google-apps."

MAX_SANDBOX_DEPTH = 16
DRIVE_CHUNK_MULTIPLE = 256 * 1024  # 256 KiB = 262144 bytes (Google Drive Resumable chunk requirement)
DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MiB = 8388608 bytes
TOKEN_REFRESH_MARGIN_SEC = 120
PRODUCTION_GROUP_BY_USAGE_THRESHOLD = 12
MAX_LOCAL_UPLOAD_BYTES = 500 * 1024 * 1024

ALLOWED_UPLOAD_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".wav", ".mp4", ".json", ".zip", ".md", ".txt"}
)
FORBIDDEN_UPLOAD_EXTENSIONS = frozenset(
    {".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".onnx", ".gguf", ".tmp"}
)
IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
AUDIO_EXTENSIONS = frozenset({".wav"})
VIDEO_EXTENSIONS = frozenset({".mp4"})

ASSET_CATEGORIES = frozenset(
    {
        "raw_original",
        "portrait",
        "scene",
        "voice",
        "precheck",
        "shot_raw",
        "preview",
        "delivery_9x16",
        "contact_sheet",
        "package_zip",
    }
)
PRODUCTION_CATEGORIES = frozenset({"portrait", "scene", "voice"})
LOCAL_UPLOAD_CATEGORIES = frozenset({"raw_original", "portrait", "scene", "voice"})
OUTPUT_CATEGORIES = frozenset({"delivery_9x16", "preview", "contact_sheet", "shot_raw"})
PRODUCTION_USAGE_SUBDIRS = {
    "portrait": "characters",
    "scene": "scenes",
    "voice": "audio",
}

RATE_LIMIT_REASONS = frozenset({"userRateLimitExceeded", "rateLimitExceeded"})

_ASSET_SYNC_RANK: dict[str, int] = {
    "synced": 6,
    "verified": 6,
    "verifying": 5,
    "uploading": 4,
    "queued": 3,
    "pending": 3,
    "paused": 2,
    "unverified": 1,
    "mismatch": 1,
    "failed": 0,
    "local_only": 0,
}

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")
_VERSION_TOKEN_RE = re.compile(r"^v\d{3,4}$", re.IGNORECASE)
_RANGE_LAST_RE = re.compile(r"bytes\s*=\s*0\s*-\s*(\d+)", re.IGNORECASE)
_DATE_YYYYMMDD_RE = re.compile(r"(20\d{2})(\d{2})(\d{2})")
_INVALID_PATH_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


class DriveError(TaskError):
    """Google Drive and asset processing domain error with explicit HTTP status code and reason token."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status_code=status_code, detail=detail)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write bytes atomically via same-directory temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".tmp_{path.name}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json_no_bom(path: Path, data: dict[str, Any]) -> None:
    """Atomically write formatted JSON strictly without UTF-8 BOM."""
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_bytes(path, text.encode("utf-8"))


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


def _validate_safe_token(value: Any, label: str = "parameter") -> str:
    s = str(value or "").strip()
    if not s or not _SAFE_TOKEN_RE.match(s) or ".." in s or "/" in s or "\\" in s:
        raise DriveError("invalid_identifier", f"Invalid {label}: {value}", 400)
    return s


def _validate_version_token(version: str | None) -> str:
    ver = str(version or "v001").strip()
    if not ver:
        ver = "v001"
    if not _VERSION_TOKEN_RE.match(ver):
        raise DriveError("invalid_version", f"Invalid version folder name (expected e.g. v001, v002): {ver}", 422)
    return ver.lower()


def normalize_drive_chunk_size(chunk_size: Any) -> int:
    """Normalize chunk size to >= 256 KiB and an exact multiple of 256 KiB as required by Drive resumable uploads."""
    try:
        raw = int(chunk_size)
    except (TypeError, ValueError):
        raw = DEFAULT_CHUNK_SIZE
    clamped = max(DRIVE_CHUNK_MULTIPLE, raw)
    return (clamped // DRIVE_CHUNK_MULTIPLE) * DRIVE_CHUNK_MULTIPLE


def _sanitize_folder_component(name: str | None, fallback: str = "project") -> str:
    cleaned = _INVALID_PATH_CHARS_RE.sub("_", str(name or "").strip()).strip(" .")
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned[:96] if cleaned else fallback


def _assert_safe_subpath(root: Path, candidate: Path) -> Path:
    root_real = os.path.realpath(root)
    cand_real = os.path.realpath(candidate)
    try:
        common = os.path.commonpath([root_real, cand_real])
    except ValueError as exc:
        raise DriveError("path_traversal_denied", "File path escapes allowed root", 403) from exc
    if common != root_real or cand_real == root_real:
        raise DriveError("path_traversal_denied", "File path escapes allowed root", 403)
    return Path(cand_real)


def _guess_mime_type(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    mapping = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".wav": "audio/wav",
        ".mp4": "video/mp4",
        ".json": "application/json",
        ".zip": "application/zip",
        ".md": "text/markdown",
        ".txt": "text/plain",
    }
    if ext in mapping:
        return mapping[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def validate_upload_extension(filename: str) -> str:
    """Validate filename safety and extension allowlist, blocking model weights and .tmp cache files."""
    if not is_valid_asset_filename(filename):
        raise DriveError("invalid_asset_filename", f"Invalid filename: {filename!r}", 422)
    fn_clean = str(filename).strip()
    low = fn_clean.lower()
    if low.startswith(".tmp"):
        raise DriveError("forbidden_file_extension", f"Uploading temporary cache files is forbidden: {fn_clean}", 422)
    ext = Path(fn_clean).suffix.lower()
    if ext in FORBIDDEN_UPLOAD_EXTENSIONS:
        raise DriveError(
            "forbidden_file_extension",
            f"Uploading model weights or cache files ({ext}) is forbidden: {fn_clean}",
            422,
            detail={"filename": fn_clean, "extension": ext},
        )
    if ext not in ALLOWED_UPLOAD_EXTENSIONS:
        raise DriveError(
            "unsupported_file_extension",
            f"Unsupported file extension ({ext or 'none'}); allowed: {', '.join(sorted(ALLOWED_UPLOAD_EXTENSIONS))}",
            422,
            detail={"filename": fn_clean, "extension": ext},
        )
    return ext


def compute_file_hashes(path: Path) -> tuple[int, str, str]:
    """Stream-hash a file and return (byte_count, lowercase_sha256_hex, lowercase_md5_hex)."""
    h_sha256 = hashlib.sha256()
    h_md5 = hashlib.md5()
    total = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            h_sha256.update(chunk)
            h_md5.update(chunk)
    return total, h_sha256.hexdigest().lower(), h_md5.hexdigest().lower()


def resolve_drive_subfolder_segments(
    category: str,
    *,
    version: str = "v001",
    date_str: str | None = None,
    batch: str | None = None,
    group_by_usage: bool = False,
    production_asset_count: int = 0,
) -> list[str]:
    """Map an asset category to its Drive project subfolder segments using the six-folder layout."""
    cat = str(category or "").strip().lower()
    if cat not in ASSET_CATEGORIES:
        raise DriveError("invalid_asset_category", f"Unsupported asset category: {category}", 422)

    if cat == "raw_original":
        return ["01-Raw-Assets"]

    if cat in PRODUCTION_CATEGORIES:
        ver = _validate_version_token(version)
        segments = ["02-Production-Assets", ver]
        if group_by_usage or int(production_asset_count or 0) > PRODUCTION_GROUP_BY_USAGE_THRESHOLD:
            segments.append(PRODUCTION_USAGE_SUBDIRS[cat])
        return segments

    if cat == "precheck":
        return ["00-README-Index"]

    if cat == "shot_raw":
        d_clean = str(date_str or "").strip() or datetime.now(TZ).strftime("%Y-%m-%d")
        d_clean = _sanitize_folder_component(d_clean, datetime.now(TZ).strftime("%Y-%m-%d"))
        b_clean = _sanitize_folder_component(batch or "batch1", "batch1")
        return ["03-Generated-Clips", f"{d_clean}_FG_{b_clean}"]

    if cat in ("preview", "delivery_9x16", "contact_sheet"):
        ver = _validate_version_token(version)
        return ["04-Final-Delivery", ver]

    return ["90-Transfer-Bundles"]


def inspect_local_image(path: Path) -> dict[str, Any]:
    """Read-only inspection of image dimensions and 9:16 portrait aspect ratio without modifying the file."""
    manual_hint = "Manual review: confirm no collage grids and no text/watermarks"
    if Image is None:  # pragma: no cover
        return {
            "spec_ok": True,
            "spec_level": "warn",
            "spec_issues": ["Pillow is not installed; cannot auto-inspect image resolution. " + manual_hint],
            "media_meta": {"manual_check_hint": manual_hint},
        }

    try:
        with Image.open(path) as im:
            width, height = im.size
            fmt = str(im.format or path.suffix.lstrip(".")).upper()
            mode = str(im.mode or "")
    except Exception as exc:
        return {
            "spec_ok": False,
            "spec_level": "fail",
            "spec_issues": [f"Unable to read image ({exc}). {manual_hint}"],
            "media_meta": {"width": 0, "height": 0, "manual_check_hint": manual_hint},
        }

    if width <= 0 or height <= 0:
        return {
            "spec_ok": False,
            "spec_level": "fail",
            "spec_issues": [f"Invalid image dimensions ({width}x{height}). {manual_hint}"],
            "media_meta": {"width": width, "height": height, "format": fmt, "mode": mode, "manual_check_hint": manual_hint},
        }

    aspect = width / float(height)
    target_aspect = 9.0 / 16.0
    diff_pct = abs(aspect - target_aspect) / target_aspect * 100.0
    is_portrait = height > width

    issues: list[str] = []
    if not is_portrait:
        spec_ok = False
        spec_level = "fail"
        issues.append(f"Image is not vertical 9:16 (measured {width}x{height}). {manual_hint}")
    elif diff_pct > 3.0:
        spec_ok = False
        spec_level = "fail"
        issues.append(f"Image aspect ratio {width}x{height} deviates from 9:16 by {diff_pct:.2f}% (>3%). {manual_hint}")
    elif diff_pct > 0.5:
        spec_ok = True
        spec_level = "warn"
        issues.append(f"Image aspect ratio {width}x{height} differs from exact 9:16 by {diff_pct:.2f}% (compatible with 768x1344 canvas). {manual_hint}")
    else:
        spec_ok = True
        spec_level = "ok"

    return {
        "spec_ok": spec_ok,
        "spec_level": spec_level,
        "spec_issues": issues,
        "media_meta": {
            "width": int(width),
            "height": int(height),
            "format": fmt,
            "mode": mode,
            "aspect_ratio": round(aspect, 6),
            "aspect_diff_9x16_pct": round(diff_pct, 2),
            "is_9x16": bool(is_portrait and diff_pct <= 0.5),
            "manual_check_hint": manual_hint,
        },
    }


def _probe_audio_via_ffprobe(ffprobe_bin: str | None, path: Path) -> dict[str, Any] | None:
    if not ffprobe_bin or not path.is_file():
        return None
    cmd = [
        ffprobe_bin,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        raw = json.loads(res.stdout)
    except Exception:
        return None

    streams = raw.get("streams") or []
    fmt = raw.get("format") or {}
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not a_stream:
        return None

    try:
        sr = int(a_stream.get("sample_rate") or 0)
    except (TypeError, ValueError):
        sr = 0
    try:
        ch = int(a_stream.get("channels") or 0)
    except (TypeError, ValueError):
        ch = 0
    dur_raw = a_stream.get("duration") or fmt.get("duration")
    try:
        dur = round(float(dur_raw), 3) if dur_raw is not None else 0.0
    except (TypeError, ValueError):
        dur = 0.0
    codec = str(a_stream.get("codec_name") or "").strip().lower()
    return {
        "duration_sec": dur,
        "sample_rate": sr,
        "channels": ch,
        "codec": codec,
        "probe_backend": "ffprobe",
    }


def inspect_local_voice_wav(path: Path, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read-only strict voice-seed WAV check: 2.5-4.0s, 32000Hz, 2 channels, pcm_s16le (distinct from 48000Hz AAC delivery)."""
    probe_data: dict[str, Any] | None = None
    wave_err: str | None = None

    try:
        with wave.open(str(path), "rb") as wf:
            ch = int(wf.getnchannels())
            sampwidth = int(wf.getsampwidth())
            sr = int(wf.getframerate())
            nframes = int(wf.getnframes())
            comptype = str(wf.getcomptype() or "").upper()
            dur = round(nframes / float(sr), 3) if sr > 0 else 0.0
            codec = "pcm_s16le" if (comptype == "NONE" and sampwidth == 2) else f"{comptype.lower()}_{sampwidth * 8}bit"
            probe_data = {
                "duration_sec": dur,
                "sample_rate": sr,
                "channels": ch,
                "sample_width": sampwidth,
                "codec": codec,
                "probe_backend": "wave",
            }
    except Exception as exc:
        wave_err = str(exc)

    if probe_data is None:
        ffprobe_bin = resolve_media_bin("ffprobe", cfg)
        probe_data = _probe_audio_via_ffprobe(ffprobe_bin, path)

    if probe_data is None:
        msg = f"Unable to inspect voice WAV file (wave error: {wave_err or 'unknown'}, no ffprobe data); source file left untouched"
        return {
            "spec_ok": False,
            "spec_level": "fail",
            "spec_issues": [msg],
            "media_meta": {},
        }

    dur = float(probe_data.get("duration_sec") or 0.0)
    sr = int(probe_data.get("sample_rate") or 0)
    ch = int(probe_data.get("channels") or 0)
    codec = str(probe_data.get("codec") or "")

    dur_ok = 2.5 <= dur <= 4.0
    sr_ok = sr == 32000
    ch_ok = ch == 2
    codec_ok = codec == "pcm_s16le"

    issues: list[str] = []
    if not dur_ok:
        issues.append(f"Measured duration {dur:.3f}s (voice seed requires 2.500-4.000s)")
    if not sr_ok:
        hint = " (do not confuse with 48000Hz AAC delivery audio)" if sr == 48000 else ""
        issues.append(f"Measured sample rate {sr}Hz (voice seed requires 32000Hz{hint})")
    if not ch_ok:
        issues.append(f"Measured {ch} audio channel(s) (requires 2-channel stereo)")
    if not codec_ok:
        issues.append(f"Measured codec {codec or 'unknown'} (requires pcm_s16le)")

    spec_ok = bool(dur_ok and sr_ok and ch_ok and codec_ok)
    return {
        "spec_ok": spec_ok,
        "spec_level": "ok" if spec_ok else "fail",
        "spec_issues": issues,
        "media_meta": {
            **probe_data,
            "checks": {
                "duration_ok": dur_ok,
                "sample_rate_ok": sr_ok,
                "channels_ok": ch_ok,
                "codec_ok": codec_ok,
            },
        },
    }


def inspect_local_media_spec(path: Path, category: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run read-only local media specification check based on asset category."""
    cat = str(category or "").strip().lower()
    ext = path.suffix.lower()
    if cat == "voice" or (cat == "raw_original" and ext in AUDIO_EXTENSIONS):
        if ext != ".wav":
            return {
                "spec_ok": False,
                "spec_level": "fail",
                "spec_issues": [f"Voice seed extension is {ext or 'none'}; must be 32000Hz stereo pcm_s16le WAV"],
                "media_meta": {"extension": ext},
            }
        return inspect_local_voice_wav(path, cfg=cfg)
    if cat in ("portrait", "scene") or ext in IMAGE_EXTENSIONS:
        return inspect_local_image(path)
    return {
        "spec_ok": True,
        "spec_level": "ok",
        "spec_issues": [],
        "media_meta": {"extension": ext},
    }


def _infer_image_category(role_key: str, filename: str, role_desc: str = "") -> str:
    combined = f"{role_key} {filename} {role_desc}".lower()
    for kw in ("scene", "env", "background", "bg", "counter", "trail", "landscape", "interior", "exterior", "street", "skyline"):
        if kw in combined:
            return "scene"
    return "portrait"


async def _parse_multipart_upload(request: Request) -> tuple[dict[str, str], tuple[str, bytes] | None]:
    """Parse multipart/form-data via stdlib email.parser without requiring python-multipart."""
    ctype = (request.headers.get("content-type") or "").strip()
    if "multipart/form-data" not in ctype.lower():
        raise DriveError("invalid_content_type", "Upload requests must use multipart/form-data", 400)
    raw_body = await request.body()
    header_bytes = f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", errors="replace")
    msg = BytesParser(policy=email_default).parsebytes(header_bytes + raw_body)
    if not msg.is_multipart():
        raise DriveError("invalid_multipart", "Failed to parse multipart upload request body", 400)

    fields: dict[str, str] = {}
    uploaded: tuple[str, bytes] | None = None
    for part in msg.iter_parts():
        disp = part.get("Content-Disposition") or ""
        if "form-data" not in disp:
            continue
        name = part.get_param("name", header="Content-Disposition")
        if not name:
            continue
        fname = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if fname is not None:
            if name == "file" and uploaded is None:
                uploaded = (fname, payload)
        else:
            fields[name] = payload.decode("utf-8", errors="replace")
    return fields, uploaded


def _sanitize_job_public(row: dict[str, Any]) -> dict[str, Any]:
    """Strip resumable_session_uri and expose only boolean has_resumable_session externally."""
    out = dict(row)
    raw_uri = out.pop("resumable_session_uri", None)
    if "has_resumable_session" not in out:
        out["has_resumable_session"] = bool(raw_uri)
    else:
        out["has_resumable_session"] = bool(out["has_resumable_session"])
    return out


class DriveManager:
    """Core manager for sandboxed Google Drive browsing, imports, resumable chunked uploads, verification, and local asset library."""

    def __init__(
        self,
        *,
        db: Any,
        tasks: Any = None,
        data_dir: str | Path,
        project_dir: str | Path | None = None,
        panel_config: dict[str, Any] | None = None,
        cfg_getter: Callable[[], dict[str, Any]] | None = None,
        on_change: Callable[[], None] | None = None,
        http_transport: httpx.BaseTransport | None = None,
        http_client_factory: Callable[[], httpx.Client] | None = None,
        flow_factory: Callable[[str, list[str]], Any] | None = None,
        credentials_factory: Callable[[dict[str, Any], list[str]], Any] | None = None,
        auth_request_factory: Callable[[], Any] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        chunk_size: int | None = None,
        page_size: int = 100,
        max_rate_limit_retries: int = 4,
        max_server_error_retries: int = 3,
        rate_limit_base_delay_sec: float = 1.0,
        checksum_retry_delays: tuple[float, ...] = (1.0, 2.0, 4.0),
        auth_timeout_seconds: int = 300,
    ) -> None:
        self.db = db
        self.tasks = tasks
        self.data_dir = Path(os.path.abspath(os.fspath(data_dir)))
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.project_dir = (
            Path(os.path.abspath(os.fspath(project_dir)))
            if project_dir is not None
            else Path(__file__).resolve().parent.parent.parent
        )
        self.panel_config = dict(panel_config or {})
        self._cfg_getter = cfg_getter
        self._on_change = on_change

        self.secret_path = Path(resolve_drive_secret_path(self.data_dir))
        self.token_path = Path(resolve_drive_token_path(self.data_dir))
        self.precheck_root = self.data_dir / "precheck"
        self.manifests_root = self.data_dir / "manifests"

        self._http_transport = http_transport
        self._http_client_factory = http_client_factory
        self._flow_factory = flow_factory or (lambda sp, sc: InstalledAppFlow.from_client_secrets_file(sp, scopes=sc))
        self._credentials_factory = credentials_factory or (
            lambda info, sc: Credentials.from_authorized_user_info(info, scopes=sc)
        )
        self._auth_request_factory = auth_request_factory or (lambda: GoogleAuthRequest())
        self._sleep_fn = sleep_fn or time.sleep

        cfg_chunk = self.panel_config.get("drive_chunk_size") if chunk_size is None else chunk_size
        self.chunk_size = normalize_drive_chunk_size(DEFAULT_CHUNK_SIZE if cfg_chunk is None else cfg_chunk)
        self.page_size = max(1, min(1000, int(page_size)))
        self.max_rate_limit_retries = max(0, int(max_rate_limit_retries))
        self.max_server_error_retries = max(0, int(max_server_error_retries))
        self.rate_limit_base_delay_sec = max(0.0, float(rate_limit_base_delay_sec))
        self.checksum_retry_delays = tuple(max(0.0, float(x)) for x in checksum_retry_delays)
        self.auth_timeout_seconds = max(1, int(auth_timeout_seconds))

        self._auth_lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._io_lock = threading.RLock()
        self._authorizing = False
        self._reauth_required = False
        self._last_auth_error: str | None = None
        self._auth_thread: threading.Thread | None = None

    def _get_cfg(self) -> dict[str, Any]:
        if callable(self._cfg_getter):
            try:
                val = self._cfg_getter()
                if isinstance(val, dict):
                    return val
            except Exception:
                pass
        return self.panel_config

    def _readable_root_id(self) -> str:
        cfg = self._get_cfg()
        val = str(cfg.get("drive_root_workspace_id") or "").strip()
        return val or DRIVE_SANDBOX_ROOT_WORKSPACE

    def _writable_root_id(self) -> str:
        cfg = self._get_cfg()
        val = str(cfg.get("drive_root_projects_id") or "").strip()
        return val or DRIVE_SANDBOX_ROOT_PROJECTS

    def _notify_change(self) -> None:
        if callable(self._on_change):
            try:
                self._on_change()
            except Exception:
                pass

    def _log_event(self, kind: str, text: str, data: dict[str, Any] | None = None) -> None:
        add_ev = getattr(self.db, "add_event", None)
        if callable(add_ev):
            try:
                add_ev(kind, text, data=data)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # DB access adapters (compatible with DB CRUD helpers and direct SQLite schema fallback)
    # ------------------------------------------------------------------
    def _ensure_drive_tables_fallback(self) -> None:
        conn = getattr(self.db, "conn", None)
        if conn is None:
            return
        lock = getattr(self.db, "_lock", None)
        with lock if lock is not None else self._io_lock:
            tcols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            if "drive_folder_id" not in tcols:
                conn.execute("ALTER TABLE tasks ADD COLUMN drive_folder_id TEXT DEFAULT ''")
            if "drive_folder_name" not in tcols:
                conn.execute("ALTER TABLE tasks ADD COLUMN drive_folder_name TEXT DEFAULT ''")
            if "drive_folder_year" not in tcols:
                conn.execute("ALTER TABLE tasks ADD COLUMN drive_folder_year TEXT DEFAULT ''")
            if "drive_folder_confirmed" not in tcols:
                conn.execute("ALTER TABLE tasks ADD COLUMN drive_folder_confirmed INTEGER NOT NULL DEFAULT 0")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS media_assets (
                    asset_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL,
                    role_key TEXT NOT NULL DEFAULT '',
                    filename TEXT NOT NULL,
                    local_path TEXT NOT NULL,
                    file_bytes INTEGER NOT NULL DEFAULT 0,
                    local_sha256 TEXT NOT NULL DEFAULT '',
                    local_md5 TEXT NOT NULL DEFAULT '',
                    mime_type TEXT NOT NULL DEFAULT '',
                    media_meta_json TEXT NOT NULL DEFAULT '{}',
                    spec_ok INTEGER NOT NULL DEFAULT 0,
                    spec_level TEXT NOT NULL DEFAULT 'ok',
                    spec_issues_json TEXT NOT NULL DEFAULT '[]',
                    drive_folder_id TEXT NOT NULL DEFAULT '',
                    drive_subfolder_path TEXT NOT NULL DEFAULT '',
                    drive_file_id TEXT NOT NULL DEFAULT '',
                    drive_web_url TEXT NOT NULL DEFAULT '',
                    remote_sha256 TEXT NOT NULL DEFAULT '',
                    remote_md5 TEXT NOT NULL DEFAULT '',
                    remote_size INTEGER,
                    checksum_algo TEXT NOT NULL DEFAULT '',
                    sync_status TEXT NOT NULL DEFAULT 'local_only',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    verified_at TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_media_assets_task ON media_assets(task_id, category);

                CREATE TABLE IF NOT EXISTS drive_sync_jobs (
                    job_id TEXT PRIMARY KEY,
                    batch_group_id TEXT NOT NULL DEFAULT '',
                    asset_id TEXT NOT NULL DEFAULT '',
                    task_id TEXT NOT NULL DEFAULT '',
                    direction TEXT NOT NULL,
                    status TEXT NOT NULL,
                    local_path TEXT NOT NULL,
                    target_folder_id TEXT NOT NULL DEFAULT '',
                    target_subfolder_path TEXT NOT NULL DEFAULT '',
                    target_filename TEXT NOT NULL DEFAULT '',
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    uploaded_bytes INTEGER NOT NULL DEFAULT 0,
                    chunk_size INTEGER NOT NULL DEFAULT 8388608,
                    resumable_session_uri TEXT NOT NULL DEFAULT '',
                    local_sha256 TEXT NOT NULL DEFAULT '',
                    local_md5 TEXT NOT NULL DEFAULT '',
                    drive_file_id TEXT NOT NULL DEFAULT '',
                    remote_sha256 TEXT NOT NULL DEFAULT '',
                    remote_md5 TEXT NOT NULL DEFAULT '',
                    remote_size INTEGER,
                    checksum_algo TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_drive_sync_jobs_task ON drive_sync_jobs(task_id, status);
                """
            )
            conn.commit()

    def recover_on_startup(self) -> dict[str, Any]:
        """Startup recovery: check cloud-sync folder warnings and safely pause unfinished Drive sync jobs."""
        sync_warn = detect_cloud_sync_dir(self.data_dir)
        if sync_warn["warn"]:
            self._log_event("drive_sync_dir_warning", sync_warn["message"] or "data directory is inside a cloud sync folder", {"provider": sync_warn["provider"]})

        rec_fn = getattr(self.db, "recover_drive_jobs_on_startup", None)
        recovered = 0
        if callable(rec_fn):
            recovered = int(rec_fn() or 0)
        else:
            self._ensure_drive_tables_fallback()
            conn = getattr(self.db, "conn", None)
            if conn is not None:
                ts = now_iso()
                with getattr(self.db, "_lock", self._io_lock):
                    cur = conn.execute(
                        "UPDATE drive_sync_jobs SET status='paused', updated_at=? WHERE status IN ('running', 'verifying')",
                        (ts,),
                    )
                    recovered = int(cur.rowcount or 0)
                    conn.execute(
                        "UPDATE media_assets SET sync_status='paused', updated_at=? WHERE sync_status IN ('uploading', 'verifying')",
                        (ts,),
                    )
                    conn.commit()
        return {"recovered_jobs": recovered, "data_dir_sync_warning": sync_warn}

    def _db_list_media_assets(self, task_id: str | None = None, category: str | None = None) -> list[dict[str, Any]]:
        fn = getattr(self.db, "list_media_assets", None)
        if callable(fn):
            try:
                return list(fn(task_id=task_id, category=category) or [])
            except TypeError:
                rows = list(fn(task_id) or []) if task_id else list(fn() or [])
                if category:
                    rows = [r for r in rows if r.get("category") == category]
                return rows

        self._ensure_drive_tables_fallback()
        clauses: list[str] = []
        args: list[Any] = []
        if task_id:
            clauses.append("task_id=?")
            args.append(task_id)
        if category:
            clauses.append("category=?")
            args.append(category)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.db._all(
            f"SELECT * FROM media_assets {where} ORDER BY created_at ASC, rowid ASC",
            tuple(args),
        )

    def _db_get_media_asset(self, asset_id: str) -> dict[str, Any] | None:
        fn = getattr(self.db, "get_media_asset", None)
        if callable(fn):
            return fn(asset_id)
        self._ensure_drive_tables_fallback()
        return self.db._one("SELECT * FROM media_assets WHERE asset_id=?", (asset_id,))

    def _db_upsert_media_asset(self, asset: dict[str, Any]) -> dict[str, Any]:
        fn = getattr(self.db, "upsert_media_asset", None)
        if callable(fn):
            return fn(asset)

        existing = self._db_get_media_asset(str(asset.get("asset_id") or "")) if asset.get("asset_id") else None
        if existing and callable(getattr(self.db, "update_media_asset", None)):
            return self.db.update_media_asset(existing["asset_id"], **asset) or existing
        if not existing and callable(getattr(self.db, "create_media_asset", None)):
            return self.db.create_media_asset(asset)

        self._ensure_drive_tables_fallback()
        ts = now_iso()
        aid = str(asset.get("asset_id") or f"ast_{uuid.uuid4().hex[:12]}")
        merged = {
            "asset_id": aid,
            "task_id": str(asset.get("task_id") or ""),
            "category": str(asset.get("category") or "portrait"),
            "role_key": str(asset.get("role_key") or ""),
            "filename": str(asset.get("filename") or ""),
            "local_path": str(asset.get("local_path") or ""),
            "file_bytes": int(asset.get("file_bytes") or 0),
            "local_sha256": str(asset.get("local_sha256") or ""),
            "local_md5": str(asset.get("local_md5") or ""),
            "mime_type": str(asset.get("mime_type") or ""),
            "media_meta_json": asset.get("media_meta_json")
            if isinstance(asset.get("media_meta_json"), str)
            else json.dumps(asset.get("media_meta_json") or {}, ensure_ascii=False),
            "spec_ok": 1 if asset.get("spec_ok", True) else 0,
            "spec_level": str(asset.get("spec_level") or "ok"),
            "spec_issues_json": asset.get("spec_issues_json")
            if isinstance(asset.get("spec_issues_json"), str)
            else json.dumps(asset.get("spec_issues_json") or [], ensure_ascii=False),
            "drive_folder_id": str(asset.get("drive_folder_id") or ""),
            "drive_subfolder_path": str(asset.get("drive_subfolder_path") or ""),
            "drive_file_id": str(asset.get("drive_file_id") or ""),
            "drive_web_url": str(asset.get("drive_web_url") or ""),
            "remote_sha256": str(asset.get("remote_sha256") or ""),
            "remote_md5": str(asset.get("remote_md5") or ""),
            "remote_size": asset.get("remote_size"),
            "checksum_algo": str(asset.get("checksum_algo") or ""),
            "sync_status": str(asset.get("sync_status") or "local_only"),
            "created_at": str(asset.get("created_at") or (existing or {}).get("created_at") or ts),
            "updated_at": str(asset.get("updated_at") or ts),
            "verified_at": str(asset.get("verified_at") or ""),
        }
        self.db._exec(
            """INSERT INTO media_assets(
                   asset_id, task_id, category, role_key, filename, local_path, file_bytes,
                   local_sha256, local_md5, mime_type, media_meta_json, spec_ok, spec_level,
                   spec_issues_json, drive_folder_id, drive_subfolder_path, drive_file_id,
                   drive_web_url, remote_sha256, remote_md5, remote_size, checksum_algo,
                   sync_status, created_at, updated_at, verified_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(asset_id) DO UPDATE SET
                   task_id=excluded.task_id,
                   category=excluded.category,
                   role_key=excluded.role_key,
                   filename=excluded.filename,
                   local_path=excluded.local_path,
                   file_bytes=excluded.file_bytes,
                   local_sha256=excluded.local_sha256,
                   local_md5=excluded.local_md5,
                   mime_type=excluded.mime_type,
                   media_meta_json=excluded.media_meta_json,
                   spec_ok=excluded.spec_ok,
                   spec_level=excluded.spec_level,
                   spec_issues_json=excluded.spec_issues_json,
                   drive_folder_id=excluded.drive_folder_id,
                   drive_subfolder_path=excluded.drive_subfolder_path,
                   drive_file_id=excluded.drive_file_id,
                   drive_web_url=excluded.drive_web_url,
                   remote_sha256=excluded.remote_sha256,
                   remote_md5=excluded.remote_md5,
                   remote_size=excluded.remote_size,
                   checksum_algo=excluded.checksum_algo,
                   sync_status=excluded.sync_status,
                   updated_at=excluded.updated_at,
                   verified_at=excluded.verified_at""",
            tuple(merged.values()),
        )
        return self._db_get_media_asset(aid) or merged

    def _db_update_media_asset(self, asset_id: str, **fields: Any) -> dict[str, Any] | None:
        fn = getattr(self.db, "update_media_asset", None)
        if callable(fn):
            return fn(asset_id, **fields)
        self._ensure_drive_tables_fallback()
        if not fields:
            return self._db_get_media_asset(asset_id)
        if "updated_at" not in fields:
            fields["updated_at"] = now_iso()
        cols = []
        vals = []
        for k, v in fields.items():
            cols.append(f"{k}=?")
            if k in ("media_meta_json", "spec_issues_json") and not isinstance(v, str):
                vals.append(json.dumps(v, ensure_ascii=False))
            elif isinstance(v, bool):
                vals.append(1 if v else 0)
            else:
                vals.append(v)
        vals.append(asset_id)
        self.db._exec(f"UPDATE media_assets SET {', '.join(cols)} WHERE asset_id=?", tuple(vals))
        return self._db_get_media_asset(asset_id)

    def _db_create_job(self, job: dict[str, Any]) -> dict[str, Any]:
        fn = getattr(self.db, "create_drive_sync_job", None)
        if callable(fn):
            return _sanitize_job_public(fn(job))

        self._ensure_drive_tables_fallback()
        ts = now_iso()
        jid = str(job.get("job_id") or f"dsj_{uuid.uuid4().hex[:12]}")
        vals = (
            jid,
            str(job.get("batch_group_id") or ""),
            str(job.get("asset_id") or ""),
            str(job.get("task_id") or ""),
            str(job.get("direction") or "upload"),
            str(job.get("status") or "pending"),
            str(job.get("local_path") or ""),
            str(job.get("target_folder_id") or ""),
            str(job.get("target_subfolder_path") or ""),
            str(job.get("target_filename") or ""),
            int(job.get("total_bytes") or 0),
            int(job.get("uploaded_bytes") or 0),
            int(job.get("chunk_size") or self.chunk_size),
            str(job.get("resumable_session_uri") or ""),
            str(job.get("local_sha256") or ""),
            str(job.get("local_md5") or ""),
            str(job.get("drive_file_id") or ""),
            str(job.get("remote_sha256") or ""),
            str(job.get("remote_md5") or ""),
            job.get("remote_size"),
            str(job.get("checksum_algo") or ""),
            str(job.get("error_message") or ""),
            int(job.get("attempt_count") or 0),
            str(job.get("created_at") or ts),
            str(job.get("updated_at") or ts),
            str(job.get("finished_at") or ""),
        )
        self.db._exec(
            """INSERT INTO drive_sync_jobs(
                   job_id, batch_group_id, asset_id, task_id, direction, status, local_path,
                   target_folder_id, target_subfolder_path, target_filename, total_bytes,
                   uploaded_bytes, chunk_size, resumable_session_uri, local_sha256, local_md5,
                   drive_file_id, remote_sha256, remote_md5, remote_size, checksum_algo,
                   error_message, attempt_count, created_at, updated_at, finished_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            vals,
        )
        return self._db_get_job_public(jid) or {"job_id": jid, "has_resumable_session": bool(job.get("resumable_session_uri"))}

    def _db_update_job(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        fn = getattr(self.db, "update_drive_sync_job", None)
        if callable(fn):
            res = fn(job_id, **fields)
            return _sanitize_job_public(res) if res else None

        self._ensure_drive_tables_fallback()
        if not fields:
            return self._db_get_job_public(job_id)
        if "updated_at" not in fields:
            fields["updated_at"] = now_iso()
        cols = [f"{k}=?" for k in fields]
        vals = list(fields.values()) + [job_id]
        self.db._exec(f"UPDATE drive_sync_jobs SET {', '.join(cols)} WHERE job_id=?", tuple(vals))
        return self._db_get_job_public(job_id)

    def _db_get_job_public(self, job_id: str) -> dict[str, Any] | None:
        fn = getattr(self.db, "get_drive_sync_job_public", None)
        if callable(fn):
            res = fn(job_id)
            return _sanitize_job_public(res) if res else None
        self._ensure_drive_tables_fallback()
        row = self.db._one("SELECT * FROM drive_sync_jobs WHERE job_id=?", (job_id,))
        return _sanitize_job_public(row) if row else None

    def _db_get_job_secret_uri(self, job_id: str) -> str:
        fn = getattr(self.db, "get_drive_sync_job_secret_uri", None)
        if callable(fn):
            return str(fn(job_id) or "")
        self._ensure_drive_tables_fallback()
        row = self.db._one("SELECT resumable_session_uri FROM drive_sync_jobs WHERE job_id=?", (job_id,))
        return str((row or {}).get("resumable_session_uri") or "")

    def _db_list_jobs_public(self, task_id: str | None = None, status: str | list[str] | tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        fn = getattr(self.db, "list_drive_sync_jobs", None)
        if callable(fn):
            try:
                rows = list(fn(task_id=task_id, status=status) or [])
            except TypeError:
                rows = list(fn(task_id) or []) if task_id else list(fn() or [])
                if status is not None:
                    allowed = {status} if isinstance(status, str) else set(status)
                    rows = [r for r in rows if r.get("status") in allowed]
            return [_sanitize_job_public(r) for r in rows]

        self._ensure_drive_tables_fallback()
        clauses: list[str] = []
        args: list[Any] = []
        if task_id:
            clauses.append("task_id=?")
            args.append(task_id)
        if status is not None:
            st_list = [status] if isinstance(status, str) else list(status)
            if not st_list:
                return []
            placeholders = ",".join("?" for _ in st_list)
            clauses.append(f"status IN ({placeholders})")
            args.extend(st_list)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db._all(f"SELECT * FROM drive_sync_jobs {where} ORDER BY created_at DESC, rowid DESC", tuple(args))
        return [_sanitize_job_public(r) for r in rows]

    def _db_update_task_drive_folder(
        self,
        task_id: str,
        *,
        drive_folder_id: str,
        drive_folder_name: str,
        drive_folder_year: str,
        drive_folder_confirmed: bool,
    ) -> dict[str, Any] | None:
        self._ensure_drive_tables_fallback()
        ts = now_iso()
        conn = getattr(self.db, "conn", None)
        if conn is not None:
            with getattr(self.db, "_lock", self._io_lock):
                conn.execute(
                    """UPDATE tasks
                       SET drive_folder_id=?, drive_folder_name=?, drive_folder_year=?,
                           drive_folder_confirmed=?, updated_at=?
                       WHERE id=?""",
                    (
                        drive_folder_id,
                        drive_folder_name,
                        drive_folder_year,
                        1 if drive_folder_confirmed else 0,
                        ts,
                        task_id,
                    ),
                )
                conn.commit()
            return self.db.get_task(task_id)
        return self.db.update_task(
            task_id,
            drive_folder_id=drive_folder_id,
            drive_folder_name=drive_folder_name,
            drive_folder_year=drive_folder_year,
            drive_folder_confirmed=1 if drive_folder_confirmed else 0,
        )

    # ------------------------------------------------------------------
    # OAuth Authorization, Refresh & Credential Isolation
    # ------------------------------------------------------------------
    def _has_valid_client_secret_file(self) -> bool:
        return self.secret_path.is_file() and self.secret_path.stat().st_size > 0

    def _read_token_info(self) -> dict[str, Any] | None:
        if not self.token_path.is_file():
            return None
        try:
            raw = self.token_path.read_text(encoding="utf-8-sig")
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _save_credentials_atomic(self, creds: Any) -> None:
        """Atomically write drive_token.json (UTF-8 without BOM), supporting standard Credentials and test stubs."""
        if hasattr(creds, "to_json") and callable(creds.to_json):
            raw_json = creds.to_json()
            data = json.loads(raw_json) if isinstance(raw_json, str) else dict(raw_json)
        else:
            expiry = getattr(creds, "expiry", None)
            expiry_str = None
            if isinstance(expiry, datetime):
                dt_utc = expiry.astimezone(timezone.utc) if expiry.tzinfo else expiry.replace(tzinfo=timezone.utc)
                expiry_str = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            elif isinstance(expiry, str) and expiry:
                expiry_str = expiry
            data = {
                "token": getattr(creds, "token", None),
                "refresh_token": getattr(creds, "refresh_token", None),
                "token_uri": getattr(creds, "token_uri", "https://oauth2.googleapis.com/token"),
                "client_id": getattr(creds, "client_id", None),
                "client_secret": getattr(creds, "client_secret", None),
                "scopes": list(getattr(creds, "scopes", None) or DRIVE_SCOPES),
            }
            if expiry_str:
                data["expiry"] = expiry_str
        _atomic_write_json_no_bom(self.token_path, data)

    def _compute_auth_status(self) -> str:
        """Lock-free fast auth status check (inspects in-memory flags and atomic token file without waiting on network refresh)."""
        if not self._has_valid_client_secret_file():
            return "missing_client_secret"
        if self._authorizing:
            return "authorizing"
        if self._reauth_required:
            return "reauth_required"
        info = self._read_token_info()
        if info and (info.get("token") or info.get("refresh_token") or info.get("access_token")):
            return "connected"
        return "unauthorized"

    def get_status(self) -> dict[str, Any]:
        """Return sanitized Drive connection status, cloud-sync warning, and sandbox scope without secrets or tokens."""
        st = self._compute_auth_status()
        jobs = self._db_list_jobs_public()
        active_cnt = sum(1 for j in jobs if j.get("status") in ("pending", "queued", "running", "verifying"))
        paused_cnt = sum(1 for j in jobs if j.get("status") == "paused")
        return {
            "status": st,
            "connected": st == "connected",
            "has_client_secret": self._has_valid_client_secret_file(),
            "has_token": self.token_path.is_file(),
            "authorizing": st == "authorizing",
            "reauth_required": st == "reauth_required",
            "last_auth_error": self._last_auth_error,
            "data_dir_sync_warning": detect_cloud_sync_dir(self.data_dir),
            "sandbox": {
                "readable_root_id": self._readable_root_id(),
                "readable_root_name": "FrameGrid-Studio",
                "writable_root_id": self._writable_root_id(),
                "writable_root_name": "Video-Projects",
                "read_scope_note": "Browse and import restricted to the FrameGrid-Studio subtree",
                "write_scope_note": "Writes restricted to the Video-Projects subtree; all other folders are read-only",
            },
            "active_jobs_count": active_cnt,
            "paused_jobs_count": paused_cnt,
            "updated_at": now_iso(),
        }

    def sse_summary_payload(self) -> dict[str, Any]:
        """Return sanitized Drive status and active sync job summary for SSE /api/stream broadcasts."""
        st = self.get_status()
        jobs = self._db_list_jobs_public(status=("pending", "queued", "running", "verifying", "paused"))
        return {
            "status": st["status"],
            "connected": st["connected"],
            "authorizing": st["authorizing"],
            "reauth_required": st["reauth_required"],
            "data_dir_sync_warning": st["data_dir_sync_warning"],
            "active_jobs_count": st["active_jobs_count"],
            "paused_jobs_count": st["paused_jobs_count"],
            "jobs": jobs[:20],
        }

    def start_auth(self, *, wait_for_thread: bool = False) -> dict[str, Any]:
        """Launch Desktop OAuth loopback flow on a dedicated background thread without blocking the FastAPI event loop."""
        if not self._has_valid_client_secret_file():
            raise DriveError(
                "missing_client_secret",
                "Missing <data_dir>/drive_client_secret.json; place your Google OAuth desktop client credentials file there first",
                422,
            )
        try:
            secret_obj = json.loads(self.secret_path.read_text(encoding="utf-8-sig"))
            if not isinstance(secret_obj, dict) or not (secret_obj.get("installed") or secret_obj.get("web")):
                raise ValueError("Client secret JSON missing installed/web section")
        except Exception as exc:
            raise DriveError(
                "invalid_client_secret",
                f"Invalid drive_client_secret.json format ({type(exc).__name__})",
                422,
            ) from exc

        with self._auth_lock:
            if self._authorizing:
                return {
                    "ok": True,
                    "status": "authorizing",
                    "started": False,
                    "message": "OAuth window is already awaiting confirmation in your browser",
                }
            self._authorizing = True
            self._last_auth_error = None
            self._reauth_required = False

        def _worker() -> None:
            try:
                flow = self._flow_factory(str(self.secret_path), list(DRIVE_SCOPES))
                creds = flow.run_local_server(
                    host="127.0.0.1",
                    port=0,
                    timeout_seconds=self.auth_timeout_seconds,
                )
                if creds is None or not (getattr(creds, "token", None) or getattr(creds, "refresh_token", None)):
                    raise RuntimeError("Failed to obtain valid OAuth credentials")
                with self._auth_lock:
                    self._save_credentials_atomic(creds)
                    self._reauth_required = False
                    self._last_auth_error = None
                self._log_event("drive_auth_connected", "Google Drive authorized and connected")
            except Exception as exc:
                err_name = type(exc).__name__
                err_txt = str(exc)
                is_invalid_grant = "invalid_grant" in err_txt.lower()
                safe_msg = (
                    "Google Drive authorization expired (invalid_grant); please re-authorize"
                    if is_invalid_grant
                    else f"Google Drive authorization did not complete ({err_name})"
                )
                with self._auth_lock:
                    self._reauth_required = is_invalid_grant
                    self._last_auth_error = safe_msg
                self._log_event("drive_auth_failed", safe_msg)
            finally:
                with self._auth_lock:
                    self._authorizing = False
                self._notify_change()

        th = threading.Thread(target=_worker, name="framegrid-drive-oauth", daemon=True)
        self._auth_thread = th
        th.start()
        self._notify_change()
        if wait_for_thread:
            th.join(timeout=max(5.0, float(self.auth_timeout_seconds) + 2.0))

        return {
            "ok": True,
            "status": self._compute_auth_status(),
            "started": True,
            "message": "Started Google Drive OAuth flow in background; complete confirmation in your browser",
        }

    def disconnect(self) -> dict[str, Any]:
        """Revoke remote Google OAuth token and delete local drive_token.json."""
        info = self._read_token_info() or {}
        tok = str(info.get("refresh_token") or info.get("token") or info.get("access_token") or "").strip()

        revoked = False
        revoke_note = "No local token file found; local disconnect complete"
        if tok:
            try:
                with self._open_http_client(timeout=15.0) as client:
                    resp = client.post(
                        OAUTH_REVOKE_URL,
                        data={"token": tok},
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                if resp.status_code == 200:
                    revoked = True
                    revoke_note = "Revoked token with Google and deleted local token file"
                else:
                    revoke_note = (
                        f"Google revoke endpoint returned HTTP {resp.status_code} (token may already be inactive); "
                        "completed local cleanup and deleted local token"
                    )
            except Exception as exc:
                revoke_note = (
                    f"Offline or revoke request error ({type(exc).__name__}); "
                    "completed local cleanup and deleted local token. Revoke access in Google Account security settings if needed"
                )

        deleted = False
        if self.token_path.exists():
            self.token_path.unlink(missing_ok=True)
            deleted = True

        with self._auth_lock:
            self._reauth_required = False
            self._last_auth_error = None
            self._authorizing = False

        self._log_event("drive_disconnected", revoke_note, {"revoked": revoked, "local_token_deleted": deleted})
        self._notify_change()
        return {
            "ok": True,
            "status": self._compute_auth_status(),
            "revoked": revoked,
            "local_token_deleted": deleted,
            "message": revoke_note,
        }

    def _build_credentials_from_token_info(self, info: dict[str, Any]) -> Any:
        normalized = dict(info)
        if "token" not in normalized and "access_token" in normalized:
            normalized["token"] = normalized["access_token"]
        if "scopes" not in normalized:
            normalized["scopes"] = list(DRIVE_SCOPES)
        if not normalized.get("client_id") or not normalized.get("client_secret"):
            if self._has_valid_client_secret_file():
                try:
                    sec = json.loads(self.secret_path.read_text(encoding="utf-8-sig"))
                    blk = sec.get("installed") or sec.get("web") or {}
                    if isinstance(blk, dict):
                        normalized.setdefault("client_id", blk.get("client_id"))
                        normalized.setdefault("client_secret", blk.get("client_secret"))
                        normalized.setdefault("token_uri", blk.get("token_uri") or "https://oauth2.googleapis.com/token")
                except Exception:
                    pass
        return self._credentials_factory(normalized, list(DRIVE_SCOPES))

    def _needs_token_refresh(self, creds: Any) -> bool:
        if not getattr(creds, "token", None):
            return True
        if getattr(creds, "expired", False):
            return True
        if not getattr(creds, "valid", True):
            return True
        expiry = getattr(creds, "expiry", None)
        if expiry is not None:
            if isinstance(expiry, str):
                try:
                    expiry = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
                except ValueError:
                    expiry = None
            if isinstance(expiry, datetime):
                exp_utc = expiry.astimezone(timezone.utc) if expiry.tzinfo else expiry.replace(tzinfo=timezone.utc)
                now_utc = datetime.now(timezone.utc)
                if now_utc + timedelta(seconds=TOKEN_REFRESH_MARGIN_SEC) >= exp_utc:
                    return True
        return False

    def _ensure_access_token(self, *, force_refresh: bool = False) -> str:
        """Return a valid access_token; network refresh runs outside _auth_lock so status queries and SSE are never blocked."""
        with self._auth_lock:
            if not self._has_valid_client_secret_file():
                raise DriveError("missing_client_secret", "Missing drive_client_secret.json; configure OAuth client credentials first", 422)
            if self._reauth_required:
                raise DriveError("reauth_required", "Google Drive authorization expired; please re-connect Drive", 401)
            info = self._read_token_info()
            if not info:
                raise DriveError("drive_unauthorized", "Google Drive is not authorized yet", 401)
            creds = self._build_credentials_from_token_info(info)
            need_refresh = bool(force_refresh or self._needs_token_refresh(creds))
            if not need_refresh:
                tok = getattr(creds, "token", None)
                if not tok:
                    raise DriveError("drive_unauthorized", "Failed to obtain valid access token; please re-authorize", 401)
                return str(tok)

        with self._refresh_lock:
            with self._auth_lock:
                if not self._has_valid_client_secret_file():
                    raise DriveError("missing_client_secret", "Missing drive_client_secret.json; configure OAuth client credentials first", 422)
                if self._reauth_required:
                    raise DriveError("reauth_required", "Google Drive authorization expired; please re-connect Drive", 401)
                latest_info = self._read_token_info()
                if not latest_info:
                    raise DriveError("drive_unauthorized", "Google Drive is not authorized yet", 401)
                creds = self._build_credentials_from_token_info(latest_info)
                if not force_refresh and not self._needs_token_refresh(creds):
                    tok_ready = getattr(creds, "token", None)
                    if tok_ready:
                        return str(tok_ready)
                if not getattr(creds, "refresh_token", None):
                    self._reauth_required = True
                    self._last_auth_error = "Missing refresh_token; please re-authorize"
                    raise DriveError("reauth_required", "Token missing refresh_token; please re-authorize Google Drive", 401)

            # Key invariant: perform network token refresh outside _auth_lock; lock only atomic token file I/O
            try:
                creds.refresh(self._auth_request_factory())
            except RefreshError as exc:
                err_low = str(exc).lower()
                err_msg = (
                    "Authorization expired or revoked (invalid_grant); please re-authorize"
                    if "invalid_grant" in err_low
                    else "Token refresh failed; please re-authorize"
                )
                with self._auth_lock:
                    self._reauth_required = True
                    self._last_auth_error = err_msg
                self._log_event("drive_reauth_required", err_msg)
                self._notify_change()
                raise DriveError("reauth_required", err_msg, 401) from exc
            except Exception as exc:
                if "invalid_grant" in str(exc).lower():
                    err_msg = "Authorization expired or revoked (invalid_grant); please re-authorize"
                    with self._auth_lock:
                        self._reauth_required = True
                        self._last_auth_error = err_msg
                    self._log_event("drive_reauth_required", err_msg)
                    self._notify_change()
                    raise DriveError("reauth_required", err_msg, 401) from exc
                if isinstance(exc, (httpx.TransportError, TimeoutError, ConnectionError, OSError)):
                    raise DriveError(
                        "network_error",
                        f"Network interrupted during Google Drive token refresh ({type(exc).__name__}): {exc}",
                        503,
                    ) from exc
                raise DriveError("token_refresh_failed", f"Google Drive token refresh failed ({type(exc).__name__})", 502) from exc

            with self._auth_lock:
                if not self.token_path.is_file():
                    raise DriveError("drive_unauthorized", "Google Drive was disconnected during token refresh", 401)
                self._save_credentials_atomic(creds)
                self._reauth_required = False
                self._last_auth_error = None

            tok = getattr(creds, "token", None)
            if not tok:
                raise DriveError("drive_unauthorized", "Failed to obtain valid access token; please re-authorize", 401)
            return str(tok)

    # ------------------------------------------------------------------
    # httpx Client & Rate-Limit Backoff
    # ------------------------------------------------------------------
    def _open_http_client(self, *, timeout: float = 60.0) -> httpx.Client:
        if callable(self._http_client_factory):
            return self._http_client_factory()
        if self._http_transport is not None:
            return httpx.Client(transport=self._http_transport, timeout=timeout)
        return httpx.Client(timeout=timeout)

    @staticmethod
    def _extract_drive_error_info(resp: httpx.Response) -> tuple[str, str]:
        reason = ""
        message = ""
        try:
            body = resp.json()
        except Exception:
            body = None
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or "")
                errors = err.get("errors") or []
                if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                    reason = str(errors[0].get("reason") or "")
                if not reason:
                    reason = str(err.get("reason") or err.get("status") or "")
            elif isinstance(err, str):
                message = err
        if not message:
            message = f"Google Drive API HTTP {resp.status_code}"
        return reason, message

    @classmethod
    def _is_rate_limit_response(cls, resp: httpx.Response) -> bool:
        if resp.status_code == 429:
            return True
        if resp.status_code == 403:
            reason, _ = cls._extract_drive_error_info(resp)
            return reason in RATE_LIMIT_REASONS
        return False

    def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        with_auth: bool = True,
        timeout: float = 60.0,
    ) -> httpx.Response:
        """Execute a Drive REST request; retry with backoff only on 429 and 403 rate limits, failing immediately on other 403s."""
        refreshed_after_401 = False
        attempt = 0
        while True:
            req_headers = dict(headers or {})
            if with_auth:
                token = self._ensure_access_token(force_refresh=refreshed_after_401)
                req_headers["Authorization"] = f"Bearer {token}"

            try:
                with self._open_http_client(timeout=timeout) as client:
                    resp = client.request(
                        method,
                        url,
                        params=params,
                        headers=req_headers,
                        json=json_body,
                        content=content,
                    )
            except httpx.TransportError as exc:
                raise DriveError(
                    "network_error",
                    f"Google Drive network connection or transfer interrupted ({type(exc).__name__}): {exc}",
                    503,
                ) from exc

            if resp.status_code == 401 and with_auth and not refreshed_after_401:
                refreshed_after_401 = True
                continue

            if self._is_rate_limit_response(resp) and attempt < self.max_rate_limit_retries:
                delay = self.rate_limit_base_delay_sec * (2 ** attempt)
                retry_after = resp.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    delay = max(delay, min(float(retry_after), 30.0))
                attempt += 1
                self._sleep_fn(delay)
                continue

            return resp

    def _raise_for_drive_http_error(self, resp: httpx.Response, context: str = "Drive API call") -> None:
        reason, msg = self._extract_drive_error_info(resp)
        if resp.status_code == 401:
            raise DriveError("drive_unauthorized", f"{context} unauthorized: {msg}", 401)
        if resp.status_code == 403:
            raise DriveError(reason or "drive_forbidden", f"{context} forbidden (403): {msg}", 403)
        if resp.status_code == 404:
            raise DriveError("drive_not_found", f"{context} target not found: {msg}", 404)
        if resp.status_code >= 500:
            raise DriveError(
                reason or "drive_server_error",
                f"{context} temporary server error (HTTP {resp.status_code}): {msg}",
                503,
            )
        raise DriveError(
            reason or "drive_api_error",
            f"{context} failed (HTTP {resp.status_code}): {msg}",
            resp.status_code,
        )

    # ------------------------------------------------------------------
    # Uncached Live Sandbox Verification & Paginated Listing
    # ------------------------------------------------------------------
    def _get_file_metadata_realtime(self, file_id: str) -> dict[str, Any]:
        """Fetch live node metadata via files.get without caching."""
        fid = _validate_safe_token(file_id, "file_id")
        fields = "id,name,mimeType,parents,trashed,driveId,size,sha256Checksum,md5Checksum,webViewLink,modifiedTime"
        resp = self._request_with_retry(
            "GET",
            f"{DRIVE_API_BASE}/files/{fid}",
            params={"fields": fields},
        )
        if resp.status_code != 200:
            self._raise_for_drive_http_error(resp, f"Query Drive node {fid}")
        data = resp.json()
        if not isinstance(data, dict) or not data.get("id"):
            raise DriveError("drive_invalid_response", f"Invalid Drive node payload for {fid}", 502)
        return data

    @staticmethod
    def _assert_node_clean(meta: dict[str, Any]) -> None:
        """Block trashed items, shared drives, and Drive shortcuts."""
        if bool(meta.get("trashed")):
            raise DriveError("trashed_item_denied", "Sandbox denied: cannot access or write trashed Drive items", 403)
        if meta.get("driveId"):
            raise DriveError("shared_drive_denied", "Sandbox denied: shared drives are not permitted", 403)
        if str(meta.get("mimeType") or "") == DRIVE_SHORTCUT_MIME:
            raise DriveError("shortcut_denied", "Sandbox denied: following or importing Google Drive shortcuts is forbidden", 403)

    def _verify_sandbox_realtime(self, target_id: str, *, allow_workspace_root: bool) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Walk the live parent chain upward via uncached files.get calls (max_depth=16)."""
        fid = _validate_safe_token(target_id, "file_id")
        visited: set[str] = set()
        chain: list[dict[str, Any]] = []
        cur_id = fid

        for depth in range(MAX_SANDBOX_DEPTH):
            if cur_id in visited:
                raise DriveError("sandbox_cycle_detected", "Sandbox denied: cycle detected in Drive parent chain", 403)
            visited.add(cur_id)

            try:
                meta = self._get_file_metadata_realtime(cur_id)
            except DriveError as exc:
                if depth > 0 and exc.status_code == 404:
                    raise DriveError("sandbox_violation", "Sandbox denied: parent folder is inaccessible or outside allowed scope", 403) from exc
                raise

            self._assert_node_clean(meta)
            chain.append(meta)

            if cur_id == self._writable_root_id():
                return chain[0], chain

            if cur_id == self._readable_root_id():
                if allow_workspace_root:
                    return chain[0], chain
                raise DriveError(
                    "write_sandbox_violation",
                    "Write sandbox violation (403): writes are only allowed under Video-Projects; FrameGrid-Studio and other folders are read-only",
                    403,
                )

            parents = meta.get("parents") or []
            if not parents:
                raise DriveError(
                    "sandbox_violation",
                    "Sandbox denied (403): target is outside the FrameGrid-Studio / Video-Projects allowlist subtree",
                    403,
                )
            next_id = str(parents[0] or "").strip()
            if not next_id or next_id.lower() == "root":
                raise DriveError(
                    "sandbox_violation",
                    "Sandbox denied (403): parent chain reached Drive root outside the sandbox allowlist",
                    403,
                )
            cur_id = next_id

        raise DriveError("sandbox_depth_exceeded", f"Sandbox denied (403): parent depth exceeded limit {MAX_SANDBOX_DEPTH}", 403)

    def assert_read_sandbox(self, target_id: str) -> dict[str, Any]:
        """Read/browse/import sandbox check: allows the entire FrameGrid-Studio subtree."""
        meta, _ = self._verify_sandbox_realtime(target_id, allow_workspace_root=True)
        return meta

    def assert_write_sandbox(self, target_id: str) -> dict[str, Any]:
        """Write sandbox check: allows only the Video-Projects subtree; all else returns 403."""
        meta, _ = self._verify_sandbox_realtime(target_id, allow_workspace_root=False)
        return meta

    def _list_children_all_pages(self, folder_id: str, *, extra_q: str | None = None) -> list[dict[str, Any]]:
        """Exhaust nextPageToken across all pages so folders with >100 items are never truncated."""
        fid = _validate_safe_token(folder_id, "folder_id")
        base_q = f"'{fid}' in parents and trashed = false"
        if extra_q:
            base_q = f"{base_q} and ({extra_q})"

        fields = "nextPageToken,files(id,name,mimeType,size,sha256Checksum,md5Checksum,parents,trashed,driveId,webViewLink,modifiedTime)"
        items: list[dict[str, Any]] = []
        seen_tokens: set[str] = set()
        page_token: str | None = None

        while True:
            params: dict[str, Any] = {
                "q": base_q,
                "fields": fields,
                "pageSize": self.page_size,
            }
            if page_token:
                params["pageToken"] = page_token
            resp = self._request_with_retry("GET", f"{DRIVE_API_BASE}/files", params=params)
            if resp.status_code != 200:
                self._raise_for_drive_http_error(resp, f"List folder {fid}")
            payload = resp.json()
            if not isinstance(payload, dict):
                raise DriveError("drive_invalid_response", "Invalid files.list response payload", 502)
            for row in payload.get("files") or []:
                if isinstance(row, dict) and row.get("id"):
                    items.append(row)

            next_tok = payload.get("nextPageToken")
            if not next_tok:
                break
            next_tok_str = str(next_tok)
            if next_tok_str in seen_tokens:
                break
            seen_tokens.add(next_tok_str)
            page_token = next_tok_str

        return items

    # ------------------------------------------------------------------
    # Browsing & Verified Download Imports
    # ------------------------------------------------------------------
    @staticmethod
    def _format_browse_item(raw: dict[str, Any]) -> dict[str, Any]:
        mime = str(raw.get("mimeType") or "")
        is_folder = mime == DRIVE_FOLDER_MIME
        is_shortcut = mime == DRIVE_SHORTCUT_MIME
        is_google_doc = mime.startswith(DRIVE_GOOGLE_APP_PREFIX) and not is_folder and not is_shortcut
        is_trashed = bool(raw.get("trashed"))
        has_drive_id = bool(raw.get("driveId"))

        blocked_reason: str | None = None
        if is_trashed:
            blocked_reason = "trashed_item"
        elif has_drive_id:
            blocked_reason = "shared_drive_item"
        elif is_shortcut:
            blocked_reason = "shortcut_not_allowed"
        elif is_google_doc:
            blocked_reason = "google_doc_not_downloadable"

        downloadable = not (is_folder or is_shortcut or is_google_doc or is_trashed or has_drive_id)
        selectable = is_folder and not (is_shortcut or is_trashed or has_drive_id) or downloadable

        size_val = raw.get("size")
        try:
            size_int = int(size_val) if size_val is not None and str(size_val).isdigit() else None
        except (TypeError, ValueError):
            size_int = None

        return {
            "id": str(raw.get("id") or ""),
            "name": str(raw.get("name") or ""),
            "mime_type": mime,
            "size": size_int,
            "sha256": str(raw.get("sha256Checksum") or "") or None,
            "md5": str(raw.get("md5Checksum") or "") or None,
            "web_view_link": raw.get("webViewLink"),
            "modified_time": raw.get("modifiedTime"),
            "is_folder": is_folder,
            "is_shortcut": is_shortcut,
            "is_google_doc": is_google_doc,
            "downloadable": downloadable,
            "selectable": selectable,
            "blocked_reason": blocked_reason,
        }

    def browse_folder(self, folder_id: str | None = None) -> dict[str, Any]:
        """Browse a folder with full pagination inside the FrameGrid-Studio read sandbox."""
        default_root = self._readable_root_id()
        fid = str(folder_id or default_root).strip() or default_root
        cur_meta, chain = self._verify_sandbox_realtime(fid, allow_workspace_root=True)
        if str(cur_meta.get("mimeType") or "") != DRIVE_FOLDER_MIME:
            raise DriveError("not_a_folder", f"Target node is not a folder: {cur_meta.get('name') or fid}", 422)

        raw_items = self._list_children_all_pages(fid)
        formatted: list[dict[str, Any]] = []
        for raw in raw_items:
            if bool(raw.get("trashed")) or raw.get("driveId"):
                continue
            formatted.append(self._format_browse_item(raw))

        formatted.sort(key=lambda x: (0 if x["is_folder"] else 1, x["name"].lower()))
        breadcrumbs = [{"id": str(node["id"]), "name": str(node.get("name") or node["id"])} for node in reversed(chain)]
        parent_id = breadcrumbs[-2]["id"] if len(breadcrumbs) >= 2 else None
        is_writable = any(str(node.get("id")) == self._writable_root_id() for node in chain)

        return {
            "current_folder": {
                "id": str(cur_meta["id"]),
                "name": str(cur_meta.get("name") or fid),
                "is_readable": True,
                "is_writable": is_writable,
                "parents": list(cur_meta.get("parents") or []),
            },
            "parent_id": parent_id,
            "breadcrumbs": breadcrumbs,
            "items": formatted,
            "total": len(formatted),
            "all_pages_fetched": True,
        }

    def _require_task(self, task_id: str) -> dict[str, Any]:
        tid = _validate_safe_token(task_id, "task_id")
        task = self.db.get_task(tid)
        if not task:
            raise DriveError("task_not_found", f"Task not found: {tid}", 404)
        return task

    def _task_assets_dir(self, task: dict[str, Any]) -> Path:
        raw = task.get("assets_dir")
        if raw:
            p = Path(str(raw))
        else:
            p = self.data_dir / "tasks" / str(task["id"]) / "assets"
        p.mkdir(parents=True, exist_ok=True)
        return Path(os.path.realpath(p))

    def _download_drive_file_verified(self, file_id: str, meta: dict[str, Any], dest_path: Path) -> tuple[int, str, str, str]:
        """Stream download to a temp file, verify size and sha256/md5, then atomically os.replace into place."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.parent / f".tmp_dl_{uuid.uuid4().hex[:8]}_{dest_path.name}"

        expected_size_raw = meta.get("size")
        expected_size = int(expected_size_raw) if expected_size_raw is not None and str(expected_size_raw).isdigit() else None
        remote_sha256 = str(meta.get("sha256Checksum") or "").strip().lower()
        remote_md5 = str(meta.get("md5Checksum") or "").strip().lower()

        dl_bytes = 0
        h_sha256 = hashlib.sha256()
        h_md5 = hashlib.md5()

        try:
            refreshed = False
            attempt = 0
            while True:
                token = self._ensure_access_token(force_refresh=refreshed)
                headers = {"Authorization": f"Bearer {token}"}
                try:
                    with self._open_http_client(timeout=120.0) as client:
                        with client.stream(
                            "GET",
                            f"{DRIVE_API_BASE}/files/{file_id}",
                            params={"alt": "media"},
                            headers=headers,
                        ) as resp:
                            if resp.status_code == 401 and not refreshed:
                                refreshed = True
                                continue
                            if self._is_rate_limit_response(resp) and attempt < self.max_rate_limit_retries:
                                delay = self.rate_limit_base_delay_sec * (2 ** attempt)
                                attempt += 1
                                self._sleep_fn(delay)
                                continue
                            if resp.status_code != 200:
                                body_bytes = resp.read()
                                err_msg = body_bytes.decode("utf-8", errors="replace")[:200]
                                if resp.status_code == 403:
                                    raise DriveError("drive_forbidden", f"Drive download forbidden (403): {err_msg}", 403)
                                raise DriveError(
                                    "drive_download_failed",
                                    f"Drive download failed (HTTP {resp.status_code}): {err_msg}",
                                    503 if resp.status_code >= 500 else 502,
                                )

                            dl_bytes = 0
                            h_sha256 = hashlib.sha256()
                            h_md5 = hashlib.md5()
                            with open(tmp_path, "wb") as out_fh:
                                for chunk in resp.iter_bytes(chunk_size=65536):
                                    if not chunk:
                                        continue
                                    out_fh.write(chunk)
                                    dl_bytes += len(chunk)
                                    h_sha256.update(chunk)
                                    h_md5.update(chunk)
                                out_fh.flush()
                                os.fsync(out_fh.fileno())
                except httpx.TransportError as exc:
                    raise DriveError(
                        "network_error",
                        f"Network interrupted during Drive download ({type(exc).__name__}): {exc}",
                        503,
                    ) from exc
                break

            local_sha256 = h_sha256.hexdigest().lower()
            local_md5 = h_md5.hexdigest().lower()

            if expected_size is not None and dl_bytes != expected_size:
                raise DriveError(
                    "download_checksum_mismatch",
                    f"Downloaded byte size mismatch: local {dl_bytes} vs remote {expected_size}",
                    422,
                    detail={"local_size": dl_bytes, "remote_size": expected_size},
                )

            if remote_sha256:
                if local_sha256 != remote_sha256:
                    raise DriveError(
                        "download_checksum_mismatch",
                        "Downloaded file SHA-256 mismatch; temporary file cleaned up",
                        422,
                        detail={"local_sha256": local_sha256, "remote_sha256": remote_sha256},
                    )
                algo = "sha256"
            elif remote_md5:
                if local_md5 != remote_md5:
                    raise DriveError(
                        "download_checksum_mismatch",
                        "Downloaded file MD5 mismatch; temporary file cleaned up",
                        422,
                        detail={"local_md5": local_md5, "remote_md5": remote_md5},
                    )
                algo = "md5"
            else:
                algo = "unverified"

            os.replace(tmp_path, dest_path)
            return dl_bytes, local_sha256, local_md5, algo
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def import_from_drive(
        self,
        task_id: str,
        *,
        items: list[dict[str, Any]] | None = None,
        file_ids: list[str] | None = None,
        target_category: str = "portrait",
        role_key: str = "",
        target_filename: str | None = None,
    ) -> dict[str, Any]:
        """Download and import files from the FrameGrid-Studio read sandbox into a task assets directory with collision protection, hash check, and spec inspection."""
        task = self._require_task(task_id)
        tid = str(task["id"])
        assets_dir = self._task_assets_dir(task)
        cfg = self._get_cfg()

        req_entries: list[dict[str, str]] = []
        for it in items or []:
            if isinstance(it, dict) and it.get("file_id"):
                req_entries.append(
                    {
                        "file_id": str(it["file_id"]).strip(),
                        "category": str(it.get("category") or target_category or "portrait").strip().lower(),
                        "role_key": str(it.get("role_key") or role_key or "").strip(),
                        "target_filename": str(it.get("target_filename") or "").strip(),
                    }
                )
        single_override = str(target_filename or "").strip() if file_ids and len(file_ids) == 1 else ""
        for fid in file_ids or []:
            if fid:
                req_entries.append(
                    {
                        "file_id": str(fid).strip(),
                        "category": str(target_category or "portrait").strip().lower(),
                        "role_key": str(role_key or "").strip(),
                        "target_filename": single_override,
                    }
                )
        if not req_entries:
            raise DriveError("missing_file_ids", "Select at least one Drive file to import", 422)

        imported: list[dict[str, Any]] = []
        reused: list[dict[str, Any]] = []

        for entry in req_entries:
            fid = entry["file_id"]
            cat = entry["category"]
            if cat not in ASSET_CATEGORIES:
                raise DriveError("invalid_asset_category", f"Unsupported import category: {cat}", 422)

            meta = self.assert_read_sandbox(fid)
            mime = str(meta.get("mimeType") or "")
            if mime == DRIVE_FOLDER_MIME:
                raise DriveError("folder_import_not_supported", f"'{meta.get('name')}' is a folder; open it and select individual files to import", 422)
            if mime.startswith(DRIVE_GOOGLE_APP_PREFIX):
                raise DriveError(
                    "google_doc_not_downloadable",
                    f"Google Docs file type ({mime}) cannot be downloaded directly",
                    422,
                    detail={"file_id": fid, "mime_type": mime},
                )

            raw_remote_name = str(meta.get("name") or "")
            filename = entry["target_filename"] if entry.get("target_filename") else raw_remote_name
            if not is_valid_asset_filename(filename):
                ext_part = Path(raw_remote_name).suffix
                stem_part = _sanitize_folder_component(Path(raw_remote_name).stem, "imported_asset")
                suggested_safe = f"{stem_part}{ext_part}" if ext_part else stem_part
                raise DriveError(
                    "invalid_asset_filename",
                    f"Drive filename '{filename}' contains invalid local path characters (e.g. : * ? \" < > | or reserved names); rename before importing",
                    422,
                    detail={
                        "file_id": fid,
                        "remote_filename": raw_remote_name,
                        "suggested_filename": suggested_safe,
                    },
                )
            validate_upload_extension(filename)

            if cat == "voice":
                target_dir = assets_dir / "voice"
            elif cat == "raw_original":
                target_dir = assets_dir / "raw_original"
            else:
                target_dir = assets_dir
            target_dir.mkdir(parents=True, exist_ok=True)
            dest_path = _assert_safe_subpath(assets_dir, target_dir / filename)

            remote_size_raw = meta.get("size")
            remote_size = int(remote_size_raw) if remote_size_raw is not None and str(remote_size_raw).isdigit() else None
            remote_sha256 = str(meta.get("sha256Checksum") or "").strip().lower()
            remote_md5 = str(meta.get("md5Checksum") or "").strip().lower()

            was_reused = False
            if dest_path.is_file():
                ex_bytes, ex_sha256, ex_md5 = compute_file_hashes(dest_path)
                size_ok = (remote_size is None) or (ex_bytes == remote_size)
                hash_ok = bool(
                    (remote_sha256 and ex_sha256 == remote_sha256)
                    or (not remote_sha256 and remote_md5 and ex_md5 == remote_md5)
                )
                if size_ok and hash_ok:
                    dl_bytes, local_sha256, local_md5 = ex_bytes, ex_sha256, ex_md5
                    algo = "sha256" if remote_sha256 else "md5"
                    was_reused = True
                else:
                    raise DriveError(
                        "local_name_conflict",
                        f"A local file named '{filename}' already exists with different content; overwrite blocked",
                        409,
                        detail={
                            "reason": "local_name_conflict",
                            "target_filename": filename,
                            "local_size": ex_bytes,
                            "local_sha256": ex_sha256,
                            "local_md5": ex_md5,
                            "remote_file_id": fid,
                            "remote_size": remote_size,
                            "remote_sha256": remote_sha256,
                            "remote_md5": remote_md5,
                        },
                    )
            else:
                dl_bytes, local_sha256, local_md5, algo = self._download_drive_file_verified(fid, meta, dest_path)

            spec = inspect_local_media_spec(dest_path, cat, cfg=cfg)
            parent_ids = meta.get("parents") or []
            drive_folder_id = str(parent_ids[0]) if parent_ids else ""
            sync_status = "synced" if algo in ("sha256", "md5") else "unverified"

            dest_real_norm = os.path.normcase(os.path.realpath(dest_path))
            existing_assets = [
                a for a in self._db_list_media_assets(task_id=tid)
                if a.get("local_path") and os.path.normcase(os.path.realpath(str(a["local_path"]))) == dest_real_norm
            ]
            aid = existing_assets[0]["asset_id"] if existing_assets else f"ast_{uuid.uuid4().hex[:12]}"
            saved = self._db_upsert_media_asset(
                {
                    "asset_id": aid,
                    "task_id": tid,
                    "category": cat,
                    "role_key": entry["role_key"],
                    "filename": filename,
                    "local_path": str(dest_path),
                    "file_bytes": dl_bytes,
                    "local_sha256": local_sha256,
                    "local_md5": local_md5,
                    "mime_type": _guess_mime_type(filename),
                    "media_meta_json": spec["media_meta"],
                    "spec_ok": spec["spec_ok"],
                    "spec_level": spec["spec_level"],
                    "spec_issues_json": spec["spec_issues"],
                    "drive_folder_id": drive_folder_id,
                    "drive_file_id": fid,
                    "drive_web_url": str(meta.get("webViewLink") or f"https://drive.google.com/file/d/{fid}/view"),
                    "remote_sha256": remote_sha256,
                    "remote_md5": remote_md5,
                    "remote_size": remote_size,
                    "checksum_algo": algo,
                    "sync_status": sync_status,
                    "verified_at": now_iso() if algo in ("sha256", "md5") else "",
                }
            )
            self._db_create_job(
                {
                    "asset_id": aid,
                    "task_id": tid,
                    "direction": "download",
                    "status": "completed",
                    "local_path": str(dest_path),
                    "target_folder_id": drive_folder_id,
                    "target_filename": filename,
                    "total_bytes": dl_bytes,
                    "uploaded_bytes": dl_bytes,
                    "local_sha256": local_sha256,
                    "local_md5": local_md5,
                    "drive_file_id": fid,
                    "remote_sha256": remote_sha256,
                    "remote_md5": remote_md5,
                    "remote_size": remote_size,
                    "checksum_algo": algo,
                    "attempt_count": 1,
                    "finished_at": now_iso(),
                }
            )
            fmt_asset = self._format_asset_public(saved)
            if was_reused:
                reused.append(fmt_asset)
            else:
                imported.append(fmt_asset)

        self._notify_change()
        return {
            "ok": True,
            "task_id": tid,
            "imported": imported,
            "reused": reused,
            "count": len(imported) + len(reused),
        }

    # ------------------------------------------------------------------
    # Local Asset Upload, Spec Inspection, Index Sync & 0-CCU First-Frame Precheck
    # ------------------------------------------------------------------
    def _format_asset_public(self, row: dict[str, Any]) -> dict[str, Any]:
        aid = str(row.get("asset_id") or "")
        cat = str(row.get("category") or "")
        ext = Path(str(row.get("filename") or "")).suffix.lower()
        meta = _decode_json_field(row.get("media_meta_json"), {})
        issues = _decode_json_field(row.get("spec_issues_json"), [])
        parents = _decode_json_field(row.get("parent_asset_ids_json"), [])
        gen_meta = _decode_json_field(row.get("gen_meta_json"), {})
        short_alias = str(row.get("short_alias") or "").strip()
        is_image = cat in ("portrait", "scene", "precheck", "contact_sheet") and ext in IMAGE_EXTENSIONS
        return {
            "asset_id": aid,
            "task_id": str(row.get("task_id") or ""),
            "category": cat,
            "role_key": str(row.get("role_key") or ""),
            "short_alias": short_alias,
            "at_tag": f"@{short_alias}" if short_alias else "",
            "asset_usage_role": str(row.get("asset_usage_role") or ""),
            "version_group_id": str(row.get("version_group_id") or ""),
            "version_num": int(row.get("version_num") or 1),
            "is_starred": bool(row.get("is_starred")),
            "parent_asset_ids": parents if isinstance(parents, list) else [],
            "gen_meta": gen_meta if isinstance(gen_meta, dict) else {},
            "filename": str(row.get("filename") or ""),
            "file_bytes": int(row.get("file_bytes") or 0),
            "local_sha256": str(row.get("local_sha256") or ""),
            "local_md5": str(row.get("local_md5") or ""),
            "mime_type": str(row.get("mime_type") or ""),
            "media_meta": meta if isinstance(meta, dict) else {},
            "spec_ok": bool(row.get("spec_ok")),
            "spec_level": str(row.get("spec_level") or "ok"),
            "spec_issues": issues if isinstance(issues, list) else [],
            "manual_check_hint": (meta.get("manual_check_hint") if isinstance(meta, dict) else None),
            "thumb_url": f"/api/assets/{aid}/preview" if is_image else None,
            "file_url": f"/api/studio/assets/{aid}/file" if aid else None,
            "drive_folder_id": str(row.get("drive_folder_id") or ""),
            "drive_subfolder_path": str(row.get("drive_subfolder_path") or ""),
            "drive_file_id": str(row.get("drive_file_id") or ""),
            "drive_web_url": str(row.get("drive_web_url") or ""),
            "remote_sha256": str(row.get("remote_sha256") or ""),
            "remote_md5": str(row.get("remote_md5") or ""),
            "remote_size": row.get("remote_size"),
            "checksum_algo": str(row.get("checksum_algo") or ""),
            "sync_status": str(row.get("sync_status") or "local_only"),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "verified_at": row.get("verified_at"),
        }

    def upload_local_asset(
        self,
        task_id: str,
        *,
        category: str,
        filename: str,
        content: bytes,
        role_key: str = "",
        keep_raw_copy: bool = False,
    ) -> dict[str, Any]:
        """Save an uploaded local asset into the managed task assets directory, inspect media specs, and index in DB."""
        task = self._require_task(task_id)
        tid = str(task["id"])
        cat = str(category or "").strip().lower()
        if cat not in LOCAL_UPLOAD_CATEGORIES:
            raise DriveError(
                "invalid_asset_category",
                f"Local upload category must be one of: {', '.join(sorted(LOCAL_UPLOAD_CATEGORIES))}",
                422,
            )

        raw_fn = Path(str(filename or "")).name.strip()
        ext = validate_upload_extension(raw_fn)
        if cat in ("portrait", "scene") and ext not in IMAGE_EXTENSIONS:
            raise DriveError("invalid_asset_extension", f"Portrait and scene assets only support {', '.join(sorted(IMAGE_EXTENSIONS))}", 422)
        if cat == "voice" and ext not in AUDIO_EXTENSIONS:
            raise DriveError("invalid_asset_extension", "Voice seeds only support .wav format", 422)
        if not content or len(content) > MAX_LOCAL_UPLOAD_BYTES:
            raise DriveError("invalid_asset_size", "Uploaded file is empty or exceeds the size limit", 422)

        assets_dir = self._task_assets_dir(task)
        cfg = self._get_cfg()

        def _store_one(target_cat: str, sub_dir: Path) -> dict[str, Any]:
            sub_dir.mkdir(parents=True, exist_ok=True)
            dest = _assert_safe_subpath(assets_dir, sub_dir / raw_fn)
            _atomic_write_bytes(dest, content)
            fbytes, sha256_val, md5_val = compute_file_hashes(dest)
            spec = inspect_local_media_spec(dest, target_cat, cfg=cfg)
            dest_real_norm = os.path.normcase(os.path.realpath(dest))
            existing = [
                a for a in self._db_list_media_assets(task_id=tid, category=target_cat)
                if a.get("local_path") and os.path.normcase(os.path.realpath(str(a["local_path"]))) == dest_real_norm
            ]
            aid = existing[0]["asset_id"] if existing else f"ast_{uuid.uuid4().hex[:12]}"
            saved = self._db_upsert_media_asset(
                {
                    "asset_id": aid,
                    "task_id": tid,
                    "category": target_cat,
                    "role_key": role_key.strip(),
                    "filename": raw_fn,
                    "local_path": str(dest),
                    "file_bytes": fbytes,
                    "local_sha256": sha256_val,
                    "local_md5": md5_val,
                    "mime_type": _guess_mime_type(raw_fn),
                    "media_meta_json": spec["media_meta"],
                    "spec_ok": spec["spec_ok"],
                    "spec_level": spec["spec_level"],
                    "spec_issues_json": spec["spec_issues"],
                    "sync_status": "local_only",
                    "drive_file_id": "",
                    "drive_web_url": "",
                    "remote_sha256": "",
                    "remote_md5": "",
                    "remote_size": None,
                    "checksum_algo": "",
                    "verified_at": "",
                }
            )
            return self._format_asset_public(saved)

        if cat == "voice":
            main_dir = assets_dir / "voice"
        elif cat == "raw_original":
            main_dir = assets_dir / "raw_original"
        else:
            main_dir = assets_dir

        main_asset = _store_one(cat, main_dir)
        raw_copy_asset: dict[str, Any] | None = None
        if keep_raw_copy and cat != "raw_original":
            raw_copy_asset = _store_one("raw_original", assets_dir / "raw_original")

        self._notify_change()
        return {"ok": True, "asset": main_asset, "raw_copy_asset": raw_copy_asset}

    def _list_all_tasks_with_system(self) -> list[dict[str, Any]]:
        if not hasattr(self.db, "list_tasks"):
            return []
        try:
            return self.db.list_tasks(include_system=True)
        except TypeError:
            return self.db.list_tasks()

    def sync_task_local_assets(self, task_id: str | None = None) -> None:
        """Read-only scan of task config assets and rendered outputs to index missing local media_assets rows while preserving Drive sync state."""
        with self._io_lock:
            tasks = [self._require_task(task_id)] if task_id else self._list_all_tasks_with_system()
            cfg = self._get_cfg()

            for task in tasks:
                tid = str(task.get("id") or "")
                if not tid:
                    continue
                existing_rows = self._dedupe_assets_by_key(self._db_list_media_assets(task_id=tid))
                by_key: dict[tuple[str, str], dict[str, Any]] = {}
                for r in existing_rows:
                    norm_p = os.path.normcase(os.path.realpath(str(r.get("local_path") or ""))) if r.get("local_path") else ""
                    by_key[(str(r.get("category") or ""), norm_p)] = r

                def _index_file(cat: str, fpath: Path, role_key: str = "", extra_meta: dict[str, Any] | None = None) -> None:
                    if not fpath.is_file():
                        return
                    real_p = Path(os.path.realpath(fpath))
                    key = (cat, os.path.normcase(str(real_p)))
                    prev = by_key.get(key)
                    try:
                        st = real_p.stat()
                    except OSError:
                        return
                    if prev and str(prev.get("local_sha256") or "") and int(prev.get("file_bytes") or 0) == st.st_size:
                        prev_meta = _decode_json_field(prev.get("media_meta_json"), {})
                        if isinstance(prev_meta, dict) and prev_meta.get("mtime_ns") == int(st.st_mtime_ns):
                            return
                    fbytes, sha256_val, md5_val = compute_file_hashes(real_p)
                    if prev and str(prev.get("local_sha256") or "") == sha256_val and int(prev.get("file_bytes") or 0) == fbytes:
                        return
                    spec = inspect_local_media_spec(real_p, cat, cfg=cfg)
                    meta_merged = dict(spec["media_meta"])
                    meta_merged["mtime_ns"] = int(st.st_mtime_ns)
                    if extra_meta:
                        meta_merged.update(extra_meta)
                    aid = prev["asset_id"] if prev else f"ast_{uuid.uuid4().hex[:12]}"
                    saved = self._db_upsert_media_asset(
                        {
                            "asset_id": aid,
                            "task_id": tid,
                            "category": cat,
                            "role_key": role_key or (prev.get("role_key") if prev else ""),
                            "filename": real_p.name,
                            "local_path": str(real_p),
                            "file_bytes": fbytes,
                            "local_sha256": sha256_val,
                            "local_md5": md5_val,
                            "mime_type": _guess_mime_type(real_p.name),
                            "media_meta_json": meta_merged,
                            "spec_ok": spec["spec_ok"],
                            "spec_level": spec["spec_level"],
                            "spec_issues_json": spec["spec_issues"],
                            "sync_status": "local_only",
                            "drive_file_id": "",
                            "drive_web_url": "",
                            "remote_sha256": "",
                            "remote_md5": "",
                            "remote_size": None,
                            "checksum_algo": "",
                            "verified_at": "",
                        }
                    )
                    by_key[key] = saved

                assets_dir = Path(str(task.get("assets_dir") or (self.data_dir / "tasks" / tid / "assets")))
                cfg_path = Path(str(task.get("config_path") or (self.data_dir / "tasks" / tid / "project_config.json")))
                proj_cfg: dict[str, Any] = {}
                if cfg_path.is_file():
                    try:
                        proj_cfg = load_json_utf8(cfg_path)
                    except Exception:
                        proj_cfg = {}

                input_assets = proj_cfg.get("input_assets") or {}
                images_meta = input_assets.get("images") or {}
                if isinstance(images_meta, dict) and assets_dir.is_dir():
                    for rk, info in images_meta.items():
                        if not isinstance(info, dict):
                            continue
                        fn = str(info.get("filename") or "").strip()
                        if not is_valid_asset_filename(fn):
                            continue
                        fp = assets_dir / fn
                        if fp.is_file():
                            cat = _infer_image_category(str(rk), fn, str(info.get("role") or ""))
                            _index_file(cat, fp, role_key=str(rk))

                voices_meta = input_assets.get("voice_seeds") or {}
                if isinstance(voices_meta, dict) and assets_dir.is_dir():
                    for rk, info in voices_meta.items():
                        if not isinstance(info, dict):
                            continue
                        fn = str(info.get("filename") or "").strip()
                        if not is_valid_asset_filename(fn):
                            continue
                        cand = assets_dir / "voice" / fn
                        if not cand.is_file():
                            cand = assets_dir / fn
                        if cand.is_file():
                            _index_file("voice", cand, role_key=str(rk))

                raw_dir = assets_dir / "raw_original"
                if raw_dir.is_dir():
                    for f in sorted(raw_dir.iterdir()):
                        if f.is_file() and not f.name.startswith("."):
                            _index_file("raw_original", f)

                # Scan final deliverables and preview clips
                deliv = self.db.latest_task_delivery(tid) if hasattr(self.db, "latest_task_delivery") else None
                if deliv:
                    for cat, col in (
                        ("delivery_9x16", "final_9x16_mp4_path"),
                        ("preview", "preview_mp4_path"),
                        ("contact_sheet", "contact_sheet_path"),
                    ):
                        p_str = deliv.get(col)
                        if p_str:
                            _index_file(cat, Path(str(p_str)), extra_meta={"delivery_id": deliv.get("delivery_id")})

                # Scan per-shot raw clips outputs/<batch>/<shot_run_id>/*_raw*.mp4
                outputs_root = self.data_dir / "tasks" / tid / "outputs"
                if outputs_root.is_dir():
                    for batch_dir in sorted(outputs_root.iterdir()):
                        if not batch_dir.is_dir() or batch_dir.name in ("delivery", "deliveries") or batch_dir.name.startswith("."):
                            continue
                        for sub in sorted(batch_dir.iterdir()):
                            if not sub.is_dir() or sub.name == batch_dir.name or sub.name.startswith((".", "_")):
                                continue
                            meta_obj: dict[str, Any] = {}
                            meta_cands = sorted(sub.glob("*_meta.json"))
                            if meta_cands:
                                try:
                                    meta_obj = load_json_utf8(meta_cands[0])
                                except Exception:
                                    meta_obj = {}
                            for raw_mp4 in sorted(sub.glob("*_raw*.mp4")):
                                extra = {
                                    "batch": batch_dir.name,
                                    "shot_run_id": sub.name,
                                    "shot_id": meta_obj.get("shot_id") or (sub.name.split("_", 1)[0] if "_" in sub.name else sub.name),
                                    "seed": meta_obj.get("seed"),
                                    "frames": meta_obj.get("frames"),
                                }
                                _index_file("shot_raw", raw_mp4, role_key=str(extra["shot_id"]), extra_meta=extra)

    def _load_latest_precheck_summary(self, task_id: str) -> dict[str, Any]:
        tid = _validate_safe_token(task_id, "task_id")
        out_dir = self.precheck_root / tid
        report_path = out_dir / "precheck_assets_report.json"
        sheet_path = out_dir / "assets_phone_contact_sheet_270x480.jpg"
        precheck_assets = [self._format_asset_public(a) for a in self._db_list_media_assets(task_id=tid, category="precheck")]

        if not report_path.is_file():
            return {
                "task_id": tid,
                "has_report": False,
                "checked_at": None,
                "checked_image_count": 0,
                "warning_count": 0,
                "warnings": [],
                "source_assets_untouched": None,
                "image_url": f"/api/assets/precheck-image/{tid}" if sheet_path.is_file() else None,
                "precheck_assets": precheck_assets,
            }

        try:
            rep = load_json_utf8(report_path)
        except Exception:
            rep = {}

        warnings: list[str] = []
        for img_rec in rep.get("images") or []:
            if not isinstance(img_rec, dict):
                continue
            akey = str(img_rec.get("asset_key") or img_rec.get("filename") or "")
            for w in img_rec.get("warnings") or []:
                warnings.append(f"[{akey}] {w}" if akey else str(w))

        mtime_tag = int(sheet_path.stat().st_mtime) if sheet_path.is_file() else 0
        return {
            "task_id": tid,
            "has_report": True,
            "checked_at": rep.get("generated_at_utc"),
            "checked_image_count": int(rep.get("checked_image_count") or 0),
            "warning_count": len(warnings),
            "warnings": warnings,
            "source_assets_untouched": rep.get("source_assets_untouched"),
            "image_url": f"/api/assets/precheck-image/{tid}?t={mtime_tag}" if sheet_path.is_file() else None,
            "precheck_assets": precheck_assets,
        }

    def run_precheck(self, task_id: str) -> dict[str, Any]:
        """Run 0-CCU precheck_assets.py into an isolated output directory, verify source assets untouched, and record in media_assets."""
        task = self._require_task(task_id)
        tid = str(task["id"])
        cfg_path = Path(str(task.get("config_path") or (self.data_dir / "tasks" / tid / "project_config.json")))
        if not cfg_path.is_file():
            raise DriveError("task_config_missing", f"Task config file not found: {cfg_path.name}", 422)

        assets_dir = self._task_assets_dir(task)
        cfg = self._get_cfg()
        h3_dir = resolve_h3_dir(cfg, project_dir=str(self.project_dir))
        precheck_script = Path(h3_dir) / "precheck_assets.py"
        if not precheck_script.is_file():
            raise DriveError(
                "precheck_script_missing",
                f"precheck_assets.py not found in resolve_h3_dir() directory: {h3_dir}",
                422,
            )

        out_dir = Path(os.path.realpath(self.precheck_root / tid))
        try:
            assets_real = os.path.realpath(assets_dir)
            if os.path.commonpath([assets_real, str(out_dir)]) == assets_real:
                raise DriveError("invalid_precheck_output_dir", "Precheck output directory must not reside inside assets_dir", 422)
        except ValueError:
            pass
        out_dir.mkdir(parents=True, exist_ok=True)

        # Generate a BOM-free temp config via save_json_utf8_no_bom for precheck_assets.py without altering the task config hash
        proj_cfg = load_json_utf8(cfg_path)
        nobom_cfg_path = out_dir / "precheck_config.json"
        save_json_utf8_no_bom(nobom_cfg_path, proj_cfg)

        spec = importlib.util.spec_from_file_location(f"_framegrid_precheck_{uuid.uuid4().hex[:8]}", str(precheck_script))
        if spec is None or spec.loader is None:
            raise DriveError("precheck_load_failed", f"Failed to load precheck script: {precheck_script}", 500)
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except ModuleNotFoundError as exc:
            raise DriveError(
                "precheck_dependency_missing",
                f"Precheck script missing Python dependency '{exc.name}'; install it in the panel virtualenv first",
                422,
                detail={"missing_module": exc.name},
            ) from exc
        run_fn = getattr(mod, "run_asset_precheck", None)
        if not callable(run_fn):
            raise DriveError("precheck_entry_missing", "precheck_assets.py is missing run_asset_precheck function", 500)

        try:
            report = run_fn(
                config_path=str(nobom_cfg_path),
                assets_dir=str(assets_dir),
                output_dir=str(out_dir),
                thumb_w=270,
                thumb_h=480,
            )
        except FileNotFoundError as exc:
            raise DriveError("precheck_asset_missing", f"First-frame precheck failed; missing asset file: {exc}", 422) from exc
        except ModuleNotFoundError as exc:
            raise DriveError(
                "precheck_dependency_missing",
                f"First-frame precheck missing dependency '{exc.name}'; install it in the panel virtualenv first",
                422,
                detail={"missing_module": exc.name},
            ) from exc
        except Exception as exc:
            raise DriveError("precheck_failed", f"First-frame precheck execution failed: {exc}", 500) from exc

        if not isinstance(report, dict) or report.get("source_assets_untouched") is not True:
            raise DriveError(
                "source_assets_modified",
                "First-frame precheck safety gate failed: source_assets_untouched was not verified; indexing aborted",
                500,
            )

        existing_precheck = {
            a["filename"]: a for a in self._db_list_media_assets(task_id=tid, category="precheck")
        }
        artifacts: list[Path] = []
        sheet_p = report.get("phone_contact_sheet_path")
        rep_p = report.get("report_json_path")
        if sheet_p and Path(str(sheet_p)).is_file():
            artifacts.append(Path(str(sheet_p)))
        if rep_p and Path(str(rep_p)).is_file():
            artifacts.append(Path(str(rep_p)))

        for art in artifacts:
            fbytes, sha256_val, md5_val = compute_file_hashes(art)
            prev = existing_precheck.get(art.name)
            aid = prev["asset_id"] if prev else f"ast_{uuid.uuid4().hex[:12]}"
            unchanged = prev is not None and str(prev.get("local_sha256") or "") == sha256_val
            self._db_upsert_media_asset(
                {
                    "asset_id": aid,
                    "task_id": tid,
                    "category": "precheck",
                    "role_key": "precheck",
                    "filename": art.name,
                    "local_path": str(art),
                    "file_bytes": fbytes,
                    "local_sha256": sha256_val,
                    "local_md5": md5_val,
                    "mime_type": _guess_mime_type(art.name),
                    "media_meta_json": {
                        "checked_image_count": report.get("checked_image_count", 0),
                        "source_assets_untouched": True,
                    },
                    "spec_ok": True,
                    "spec_level": "ok",
                    "spec_issues_json": [],
                    "drive_folder_id": prev.get("drive_folder_id", "") if unchanged else "",
                    "drive_subfolder_path": prev.get("drive_subfolder_path", "") if unchanged else "",
                    "drive_file_id": prev.get("drive_file_id", "") if unchanged else "",
                    "drive_web_url": prev.get("drive_web_url", "") if unchanged else "",
                    "remote_sha256": prev.get("remote_sha256", "") if unchanged else "",
                    "remote_md5": prev.get("remote_md5", "") if unchanged else "",
                    "remote_size": prev.get("remote_size") if unchanged else None,
                    "checksum_algo": prev.get("checksum_algo", "") if unchanged else "",
                    "sync_status": prev.get("sync_status", "local_only") if unchanged else "local_only",
                    "verified_at": prev.get("verified_at", "") if unchanged else "",
                }
            )

        self._log_event("asset_precheck_done", f"Task {tid} completed 0-CCU first-frame precheck (source assets verified untouched)")
        self._notify_change()
        return {"ok": True, "precheck": self._load_latest_precheck_summary(tid)}

    def resolve_local_preview_file(self, asset_id: str) -> Path:
        aid = _validate_safe_token(asset_id, "asset_id")
        asset = self._db_get_media_asset(aid)
        if not asset or not asset.get("local_path"):
            raise DriveError("asset_not_found", f"Asset not found: {aid}", 404)
        fpath = _assert_safe_subpath(self.data_dir, Path(str(asset["local_path"])))
        if not fpath.is_file():
            raise DriveError("asset_file_missing", "Local asset file no longer exists", 404)
        if fpath.suffix.lower() not in IMAGE_EXTENSIONS:
            raise DriveError("preview_not_supported", "Image preview is not supported for this file type", 422)
        return fpath

    def resolve_precheck_image_file(self, task_id: str) -> Path:
        tid = _validate_safe_token(task_id, "task_id")
        target = _assert_safe_subpath(self.precheck_root, self.precheck_root / tid / "assets_phone_contact_sheet_270x480.jpg")
        if not target.is_file():
            raise DriveError("precheck_image_not_found", "First-frame precheck contact sheet not generated yet", 404)
        return target

    @staticmethod
    def _asset_dedupe_key(row: dict[str, Any]) -> tuple[str, str, str]:
        tid = str(row.get("task_id") or "")
        cat = str(row.get("category") or "")
        lp = str(row.get("local_path") or "").strip()
        if lp:
            try:
                norm_lp = os.path.normcase(os.path.realpath(lp))
            except OSError:
                norm_lp = os.path.normcase(lp)
        else:
            norm_lp = f"id:{row.get('asset_id') or ''}"
        return (tid, cat, norm_lp)

    @classmethod
    def _dedupe_assets_by_key(cls, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Deduplicate historical asset rows pointing to the same local path by sync status priority."""
        chosen: dict[tuple[str, str, str], tuple[tuple[int, int, str, int], dict[str, Any]]] = {}
        order: list[tuple[str, str, str]] = []
        for idx, row in enumerate(rows):
            key = cls._asset_dedupe_key(row)
            st = str(row.get("sync_status") or "local_only").strip().lower()
            has_url = 1 if str(row.get("drive_web_url") or "").startswith("https://drive.google.com/") else 0
            score = (_ASSET_SYNC_RANK.get(st, 0), has_url, str(row.get("updated_at") or ""), idx)
            if key not in chosen:
                chosen[key] = (score, row)
                order.append(key)
            elif score > chosen[key][0]:
                chosen[key] = (score, row)
        return [chosen[k][1] for k in order]

    @staticmethod
    def _task_drive_folder_summary(task: dict[str, Any]) -> tuple[str, str, str | None]:
        tid = str(task.get("id") or "")
        df_id = str(task.get("drive_folder_id") or "")
        df_name = str(task.get("drive_folder_name") or "")
        df_year = str(task.get("drive_folder_year") or datetime.now(TZ).strftime("%Y"))
        if df_id and df_name:
            display_path = f"FrameGrid-Studio / Video-Projects / {df_year} / {df_name}"
        else:
            sug_name = f"{datetime.now(TZ).strftime('%Y-%m-%d')}_{_sanitize_folder_component(task.get('title'), tid)}"
            display_path = f"FrameGrid-Studio / Video-Projects / {df_year} / {sug_name} (unconfirmed)"
        folder_url = f"https://drive.google.com/drive/folders/{df_id}" if df_id else None
        return df_id, display_path, folder_url

    @staticmethod
    def _summarize_outputs_sync(outs: list[dict[str, Any]], folder_url: str | None) -> dict[str, Any]:
        synced_outs = [a for a in outs if a["sync_status"] in ("synced", "verified")]
        paused_outs = [a for a in outs if a["sync_status"] == "paused"]
        unverified_outs = [a for a in outs if a["sync_status"] in ("unverified", "mismatch")]
        has_unverified = bool(unverified_outs) or any(a.get("checksum_algo") == "unverified" for a in outs)

        if not outs:
            agg_status = "empty"
        elif any(a["sync_status"] == "mismatch" for a in outs):
            agg_status = "mismatch"
        elif has_unverified and len(synced_outs) < len(outs):
            agg_status = "unverified"
        elif len(synced_outs) == len(outs):
            agg_status = "synced"
        elif paused_outs or any(a["sync_status"] in ("uploading", "queued", "pending", "verifying") for a in outs):
            agg_status = "partial"
        elif synced_outs:
            agg_status = "partial"
        else:
            agg_status = "local_only"

        first_file_url = next((a["drive_web_url"] for a in synced_outs if a.get("drive_web_url")), None)
        open_url = folder_url or first_file_url
        can_open = bool(
            open_url
            and str(open_url).startswith("https://drive.google.com/")
            and not has_unverified
            and len(synced_outs) > 0
        )
        return {
            "total_files": len(outs),
            "synced_files": len(synced_outs),
            "paused_files": len(paused_outs),
            "unverified_files": len(unverified_outs),
            "status": agg_status,
            "has_unverified": has_unverified,
            "can_open_drive": can_open,
            "drive_web_url": open_url,
        }

    def get_task_qc_snapshot(self, task_id: str) -> dict[str, Any]:
        """Return sanitized Drive connection state and per-shot/delivery sync snapshot for the task QC page."""
        tid = _validate_safe_token(task_id, "task_id")
        task = self._require_task(tid)
        self.sync_task_local_assets(tid)

        st = self.get_status()
        df_id, display_path, folder_url = self._task_drive_folder_summary(task)

        raw_rows = self._dedupe_assets_by_key(self._db_list_media_assets(task_id=tid))
        shot_raw_by_run_id: dict[str, dict[str, Any]] = {}
        shot_raw_by_path: dict[str, dict[str, Any]] = {}
        delivery_outs: list[dict[str, Any]] = []

        for row in raw_rows:
            pub = self._format_asset_public(row)
            cat = pub["category"]
            sync_st = str(pub.get("sync_status") or "local_only").lower()
            web_url = str(pub.get("drive_web_url") or "")
            algo = str(pub.get("checksum_algo") or "")
            can_open_one = bool(
                sync_st in ("synced", "verified")
                and web_url.startswith("https://drive.google.com/")
                and algo != "unverified"
            )
            item_brief = {
                "asset_id": pub["asset_id"],
                "category": cat,
                "filename": pub["filename"],
                "sync_status": sync_st,
                "checksum_algo": algo,
                "drive_file_id": pub["drive_file_id"],
                "drive_web_url": web_url if can_open_one else "",
                "can_open_drive": can_open_one,
            }
            if cat == "shot_raw":
                meta = pub.get("media_meta") or {}
                srid = str(meta.get("shot_run_id") or "").strip()
                if srid:
                    shot_raw_by_run_id[srid] = item_brief
                lp = str(row.get("local_path") or "").strip()
                if lp:
                    try:
                        shot_raw_by_path[os.path.normcase(os.path.realpath(lp))] = item_brief
                    except OSError:
                        shot_raw_by_path[os.path.normcase(lp)] = item_brief
            elif cat in ("delivery_9x16", "preview", "contact_sheet"):
                delivery_outs.append(pub)

        deliv_sum = self._summarize_outputs_sync(delivery_outs, folder_url)
        delivery_drive = {
            "total_files": deliv_sum["total_files"],
            "synced_files": deliv_sum["synced_files"],
            "paused_files": deliv_sum["paused_files"],
            "unverified_files": deliv_sum["unverified_files"],
            "status": deliv_sum["status"],
            "has_unverified": deliv_sum["has_unverified"],
            "can_open_drive": deliv_sum["can_open_drive"],
            "drive_web_url": deliv_sum["drive_web_url"] if deliv_sum["can_open_drive"] else "",
            "drive_folder_display": display_path,
            "files": [
                {
                    "asset_id": a["asset_id"],
                    "category": a["category"],
                    "filename": a["filename"],
                    "sync_status": str(a.get("sync_status") or "local_only").lower(),
                    "checksum_algo": str(a.get("checksum_algo") or ""),
                    "drive_web_url": (
                        str(a.get("drive_web_url") or "")
                        if (
                            str(a.get("sync_status") or "").lower() in ("synced", "verified")
                            and str(a.get("drive_web_url") or "").startswith("https://drive.google.com/")
                            and str(a.get("checksum_algo") or "") != "unverified"
                        )
                        else ""
                    ),
                }
                for a in delivery_outs
            ],
        }

        return {
            "drive_status": {
                "status": st["status"],
                "connected": st["connected"],
                "authorizing": st["authorizing"],
                "reauth_required": st["reauth_required"],
                "last_auth_error": st["last_auth_error"],
                "drive_folder_id": df_id,
                "drive_folder_confirmed": bool(task.get("drive_folder_confirmed")),
                "drive_folder_display": display_path,
                "drive_web_url": folder_url,
            },
            "shot_raw_by_run_id": shot_raw_by_run_id,
            "shot_raw_by_path": shot_raw_by_path,
            "delivery_drive": delivery_drive,
        }

    def list_assets_payload(self, task_id: str | None = None) -> dict[str, Any]:
        """Aggregate three-column asset library, precheck summary, per-task output library, and sanitized sync jobs."""
        self.sync_task_local_assets(task_id)

        all_tasks = self._list_all_tasks_with_system()
        task_map = {str(t["id"]): t for t in all_tasks if t.get("id")}
        sel_tid = _validate_safe_token(task_id, "task_id") if task_id else None
        if sel_tid and sel_tid not in task_map:
            raise DriveError("task_not_found", f"Task not found: {sel_tid}", 404)

        raw_assets = self._dedupe_assets_by_key(self._db_list_media_assets(task_id=sel_tid))
        assets_pub: list[dict[str, Any]] = []
        for r in raw_assets:
            item = self._format_asset_public(r)
            trow = task_map.get(item["task_id"]) or {}
            item["task_title"] = str(trow.get("title") or item["task_id"])
            assets_pub.append(item)

        jobs_pub = self._db_list_jobs_public(task_id=sel_tid)
        non_sys_tasks = [
            t
            for t in all_tasks
            if str(t.get("id") or "") != "studio_workspace" and str(t.get("source_type") or "") != "system_workspace"
        ]

        precheck_tid = sel_tid or (str(non_sys_tasks[0]["id"]) if non_sys_tasks else None)
        precheck_summary = (
            self._load_latest_precheck_summary(precheck_tid)
            if precheck_tid
            else {
                "task_id": None,
                "has_report": False,
                "checked_at": None,
                "checked_image_count": 0,
                "warning_count": 0,
                "warnings": [],
                "source_assets_untouched": None,
                "image_url": None,
                "precheck_assets": [],
            }
        )

        # Group outputs by task (exclude system studio_workspace container unless explicitly selected)
        assets_by_task: dict[str, list[dict[str, Any]]] = {}
        for a in assets_pub:
            assets_by_task.setdefault(a["task_id"], []).append(a)

        target_tasks = [task_map[sel_tid]] if sel_tid else non_sys_tasks
        task_outputs: list[dict[str, Any]] = []
        for t in target_tasks:
            tid = str(t["id"])
            t_assets = assets_by_task.get(tid) or [
                self._format_asset_public(x) for x in self._dedupe_assets_by_key(self._db_list_media_assets(task_id=tid))
            ]
            outs = [a for a in t_assets if a["category"] in OUTPUT_CATEGORIES]
            shot_raw_cnt = sum(1 for a in outs if a["category"] == "shot_raw")
            deliv_cnt = sum(1 for a in outs if a["category"] == "delivery_9x16")
            prev_cnt = sum(1 for a in outs if a["category"] == "preview")
            sheet_cnt = sum(1 for a in outs if a["category"] == "contact_sheet")

            df_id, display_path, folder_url = self._task_drive_folder_summary(t)
            sum_obj = self._summarize_outputs_sync(outs, folder_url)

            task_outputs.append(
                {
                    "task_id": tid,
                    "title": str(t.get("title") or tid),
                    "status": str(t.get("status") or "draft"),
                    "shot_raw_count": shot_raw_cnt,
                    "delivery_9x16_count": deliv_cnt,
                    "preview_count": prev_cnt,
                    "contact_sheet_count": sheet_cnt,
                    "drive_folder_id": df_id,
                    "drive_folder_confirmed": bool(t.get("drive_folder_confirmed")),
                    "drive_folder_display": display_path,
                    "drive_web_url": sum_obj["drive_web_url"],
                    "sync_summary": {
                        "total_files": sum_obj["total_files"],
                        "synced_files": sum_obj["synced_files"],
                        "paused_files": sum_obj["paused_files"],
                        "unverified_files": sum_obj["unverified_files"],
                        "status": sum_obj["status"],
                        "has_unverified": sum_obj["has_unverified"],
                        "can_open_drive": sum_obj["can_open_drive"],
                    },
                    "outputs_assets": outs,
                }
            )

        tasks_brief = [
            {
                "id": str(t["id"]),
                "title": str(t.get("title") or t["id"]),
                "status": str(t.get("status") or "draft"),
                "is_system_workspace": bool(
                    str(t.get("id") or "") == "studio_workspace" or str(t.get("source_type") or "") == "system_workspace"
                ),
                "drive_folder_id": str(t.get("drive_folder_id") or ""),
                "drive_folder_name": str(t.get("drive_folder_name") or ""),
                "drive_folder_year": str(t.get("drive_folder_year") or ""),
                "drive_folder_confirmed": bool(t.get("drive_folder_confirmed")),
            }
            for t in all_tasks
            if t.get("id")
        ]

        return {
            "tasks": tasks_brief,
            "selected_task_id": sel_tid,
            "assets": assets_pub,
            "jobs": jobs_pub,
            "precheck": precheck_summary,
            "task_outputs": task_outputs,
        }

    # ------------------------------------------------------------------
    # Project Folder Confirmation, Lookup-Before-Create, Resumable Upload, Verification & Backfill
    # ------------------------------------------------------------------
    def _ensure_drive_subfolder(self, parent_id: str, folder_name: str) -> dict[str, Any]:
        """Lookup-before-create subfolder inside the write sandbox; never creates duplicate folder names."""
        self.assert_write_sandbox(parent_id)
        name_clean = _sanitize_folder_component(folder_name, "folder")
        escaped_name = name_clean.replace("\\", "\\\\").replace("'", "\\'")
        children = self._list_children_all_pages(
            parent_id,
            extra_q=f"mimeType = '{DRIVE_FOLDER_MIME}' and name = '{escaped_name}'",
        )
        matched = [
            c for c in children
            if str(c.get("name") or "") == name_clean
            and str(c.get("mimeType") or "") == DRIVE_FOLDER_MIME
            and not bool(c.get("trashed"))
            and not c.get("driveId")
        ]
        if matched:
            return matched[0]

        resp = self._request_with_retry(
            "POST",
            f"{DRIVE_API_BASE}/files",
            params={"fields": "id,name,mimeType,parents,webViewLink,trashed,driveId"},
            json_body={
                "name": name_clean,
                "mimeType": DRIVE_FOLDER_MIME,
                "parents": [parent_id],
            },
        )
        if resp.status_code not in (200, 201):
            self._raise_for_drive_http_error(resp, f"Create Drive folder '{name_clean}'")
        created = resp.json()
        if not isinstance(created, dict) or not created.get("id"):
            raise DriveError("drive_invalid_response", "Drive folder creation response missing id", 502)
        return created

    def _list_existing_project_folders_best_effort(self) -> list[dict[str, str]]:
        """Best-effort list of existing year and project folders under Video-Projects for binding modal."""
        try:
            proj_root = self._writable_root_id()
            self.assert_write_sandbox(proj_root)
            top_items = self._list_children_all_pages(
                proj_root,
                extra_q=f"mimeType = '{DRIVE_FOLDER_MIME}'",
            )
        except Exception:
            return []

        results: list[dict[str, str]] = []
        for item in top_items:
            if str(item.get("mimeType") or "") != DRIVE_FOLDER_MIME or bool(item.get("trashed")) or item.get("driveId"):
                continue
            name = str(item.get("name") or "")
            fid = str(item.get("id") or "")
            if re.fullmatch(r"20\d{2}", name):
                try:
                    sub_items = self._list_children_all_pages(fid, extra_q=f"mimeType = '{DRIVE_FOLDER_MIME}'")
                    for sub in sub_items:
                        if str(sub.get("mimeType") or "") == DRIVE_FOLDER_MIME and not bool(sub.get("trashed")) and not sub.get("driveId"):
                            results.append(
                                {
                                    "id": str(sub["id"]),
                                    "name": str(sub.get("name") or sub["id"]),
                                    "year": name,
                                    "web_view_link": str(sub.get("webViewLink") or f"https://drive.google.com/drive/folders/{sub['id']}"),
                                }
                            )
                except Exception:
                    pass
            else:
                results.append(
                    {
                        "id": fid,
                        "name": name,
                        "year": "",
                        "web_view_link": str(item.get("webViewLink") or f"https://drive.google.com/drive/folders/{fid}"),
                    }
                )
        return results

    def confirm_project_folder(
        self,
        task_id: str,
        *,
        folder_name: str | None = None,
        year: str | None = None,
        drive_folder_id: str | None = None,
    ) -> dict[str, Any]:
        """Confirm creating a new project folder or binding an existing folder under Video-Projects, persisted to tasks."""
        task = self._require_task(task_id)
        tid = str(task["id"])

        if drive_folder_id and str(drive_folder_id).strip():
            fid = str(drive_folder_id).strip()
            meta, chain = self._verify_sandbox_realtime(fid, allow_workspace_root=False)
            if str(meta.get("mimeType") or "") != DRIVE_FOLDER_MIME:
                raise DriveError("not_a_folder", "Only a Google Drive folder can be bound as the project folder", 422)
            year_val = ""
            for node in chain[1:]:
                nname = str(node.get("name") or "")
                if re.fullmatch(r"20\d{2}", nname):
                    year_val = nname
                    break
            resolved_id = str(meta["id"])
            resolved_name = str(meta.get("name") or fid)
            web_url = str(meta.get("webViewLink") or f"https://drive.google.com/drive/folders/{resolved_id}")
        else:
            yr = str(year or datetime.now(TZ).strftime("%Y")).strip()
            if not re.fullmatch(r"20\d{2}", yr):
                raise DriveError("invalid_year", f"Invalid year folder name: {yr}", 422)
            fname = _sanitize_folder_component(folder_name or f"{datetime.now(TZ).strftime('%Y-%m-%d')}_{task.get('title') or tid}")
            year_node = self._ensure_drive_subfolder(self._writable_root_id(), yr)
            proj_node = self._ensure_drive_subfolder(str(year_node["id"]), fname)
            resolved_id = str(proj_node["id"])
            resolved_name = str(proj_node.get("name") or fname)
            year_val = yr
            web_url = str(proj_node.get("webViewLink") or f"https://drive.google.com/drive/folders/{resolved_id}")

        self._db_update_task_drive_folder(
            tid,
            drive_folder_id=resolved_id,
            drive_folder_name=resolved_name,
            drive_folder_year=year_val,
            drive_folder_confirmed=True,
        )
        self._log_event("drive_project_folder_confirmed", f"Task {tid} bound to Drive project folder: {resolved_name}", {"task_id": tid, "drive_folder_id": resolved_id})
        self._notify_change()
        return {
            "ok": True,
            "task_id": tid,
            "drive_folder_id": resolved_id,
            "drive_folder_name": resolved_name,
            "drive_folder_year": year_val,
            "drive_folder_confirmed": True,
            "drive_web_url": web_url,
        }

    def _resolve_project_folder_for_upload(self, task: dict[str, Any]) -> tuple[str, str]:
        """Resolve the task's bound Drive project folder ID; raise 409 if unconfirmed, or verify live write sandbox."""
        tid = str(task["id"])
        db_fid = str(task.get("drive_folder_id") or "").strip()

        cfg_fid = ""
        cfg_path = Path(str(task.get("config_path") or (self.data_dir / "tasks" / tid / "project_config.json")))
        if cfg_path.is_file():
            try:
                proj_cfg = load_json_utf8(cfg_path)
                raw_cfid = proj_cfg.get("project_drive_folder_id")
                if not is_placeholder_value(raw_cfid):
                    cfg_fid = str(raw_cfid).strip()
            except Exception:
                cfg_fid = ""

        chosen_fid = db_fid or cfg_fid
        if not chosen_fid:
            today = datetime.now(TZ).strftime("%Y-%m-%d")
            clean_title = _sanitize_folder_component(str(task.get("title") or tid), tid)
            suggested = f"{today}_{clean_title}"
            existing = self._list_existing_project_folders_best_effort()
            raise DriveError(
                "project_folder_unconfirmed",
                "Confirm a Drive project folder name or bind an existing folder under Video-Projects before first upload",
                409,
                detail={
                    "reason": "project_folder_unconfirmed",
                    "task_id": tid,
                    "suggested_name": suggested,
                    "suggested_year": today[:4],
                    "existing_folders": existing,
                },
            )

        meta = self.assert_write_sandbox(chosen_fid)
        if not db_fid and cfg_fid:
            self._db_update_task_drive_folder(
                tid,
                drive_folder_id=chosen_fid,
                drive_folder_name=str(meta.get("name") or chosen_fid),
                drive_folder_year=str(task.get("drive_folder_year") or ""),
                drive_folder_confirmed=True,
            )
        return chosen_fid, str(meta.get("name") or chosen_fid)

    def _create_resumable_session(self, folder_id: str, filename: str, total_bytes: int, mime_type: str) -> str:
        self.assert_write_sandbox(folder_id)
        fields = "id,name,size,sha256Checksum,md5Checksum,webViewLink,parents"
        resp = self._request_with_retry(
            "POST",
            f"{DRIVE_UPLOAD_BASE}/files",
            params={"uploadType": "resumable", "fields": fields},
            headers={
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": mime_type,
                "X-Upload-Content-Length": str(total_bytes),
            },
            json_body={"name": filename, "parents": [folder_id]},
        )
        if resp.status_code not in (200, 201):
            self._raise_for_drive_http_error(resp, f"Initiate resumable upload session ({filename})")

        location = resp.headers.get("Location") or resp.headers.get("location") or ""
        if not location:
            raise DriveError("missing_resumable_location", "Drive upload init response missing Location header", 502)
        if location.startswith("/"):
            location = urljoin(DRIVE_UPLOAD_BASE, location)
        return location

    def _probe_resumable_offset(self, session_uri: str, total_bytes: int) -> tuple[str, int, str | None]:
        """Probe resumable upload progress. Returns (action, offset, file_id_if_done) with action in ('resume', 'done', 'recreate')."""
        resp = self._request_with_retry(
            "PUT",
            session_uri,
            headers={
                "Content-Length": "0",
                "Content-Range": f"bytes */{total_bytes}",
            },
        )
        if resp.status_code in (200, 201):
            body = resp.json() if resp.content else {}
            fid = str((body or {}).get("id") or "")
            return "done", total_bytes, fid or None
        if resp.status_code == 308:
            range_hdr = resp.headers.get("Range") or resp.headers.get("range") or ""
            if not range_hdr:
                return "resume", 0, None
            m = _RANGE_LAST_RE.search(range_hdr)
            if not m:
                return "resume", 0, None
            last_byte = int(m.group(1))
            offset = min(total_bytes, max(0, last_byte + 1))
            return "resume", offset, None
        if resp.status_code in (404, 410):
            return "recreate", 0, None
        self._raise_for_drive_http_error(resp, "Probe resumable upload offset")
        return "recreate", 0, None  # pragma: no cover

    def _upload_chunks_with_session(
        self,
        job_id: str,
        asset_id: str,
        local_path: Path,
        target_folder_id: str,
        target_filename: str,
        total_bytes: int,
        mime_type: str,
        *,
        existing_session_uri: str = "",
        probe_existing: bool = False,
    ) -> str:
        """Run chunked resumable upload and return the completed drive_file_id."""
        session_uri = existing_session_uri
        offset = 0
        recreated = False

        if session_uri and probe_existing:
            action, probed_offset, done_fid = self._probe_resumable_offset(session_uri, total_bytes)
            if action == "done" and done_fid:
                self._db_update_job(job_id, uploaded_bytes=total_bytes, drive_file_id=done_fid)
                return done_fid
            if action == "resume":
                offset = probed_offset
                self._db_update_job(job_id, uploaded_bytes=offset)
            else:
                session_uri = ""
                offset = 0
                self._db_update_job(job_id, resumable_session_uri="", uploaded_bytes=0)

        server_5xx_attempts = 0
        while True:
            if not session_uri:
                session_uri = self._create_resumable_session(target_folder_id, target_filename, total_bytes, mime_type)
                offset = 0
                self._db_update_job(job_id, resumable_session_uri=session_uri, uploaded_bytes=0)

            restart_with_new_session = False
            with open(local_path, "rb") as fh:
                fh.seek(offset)
                while offset < total_bytes:
                    chunk = fh.read(self.chunk_size)
                    if not chunk:
                        break
                    end = offset + len(chunk) - 1
                    resp = self._request_with_retry(
                        "PUT",
                        session_uri,
                        headers={
                            "Content-Length": str(len(chunk)),
                            "Content-Range": f"bytes {offset}-{end}/{total_bytes}",
                            "Content-Type": mime_type,
                        },
                        content=chunk,
                        timeout=120.0,
                    )
                    if resp.status_code in (200, 201):
                        body = resp.json() if resp.content else {}
                        fid = str((body or {}).get("id") or "")
                        if not fid:
                            raise DriveError("drive_invalid_response", "Upload completed but response missing file id", 502)
                        self._db_update_job(job_id, uploaded_bytes=total_bytes, drive_file_id=fid)
                        return fid
                    if resp.status_code == 308:
                        server_5xx_attempts = 0
                        range_hdr = resp.headers.get("Range") or resp.headers.get("range") or ""
                        m = _RANGE_LAST_RE.search(range_hdr) if range_hdr else None
                        if m:
                            offset = min(total_bytes, max(0, int(m.group(1)) + 1))
                        else:
                            offset = end + 1
                        fh.seek(offset)
                        self._db_update_job(job_id, uploaded_bytes=offset)
                        self._notify_change()
                        continue
                    if resp.status_code in (404, 410) and not recreated:
                        recreated = True
                        session_uri = ""
                        offset = 0
                        self._db_update_job(job_id, resumable_session_uri="", uploaded_bytes=0)
                        restart_with_new_session = True
                        break
                    if resp.status_code >= 500 and server_5xx_attempts < self.max_server_error_retries:
                        # On Drive 5xx, back off and probe server-received byte offset before resuming chunk transfer
                        delay = self.rate_limit_base_delay_sec * (2 ** server_5xx_attempts)
                        server_5xx_attempts += 1
                        if delay > 0:
                            self._sleep_fn(delay)
                        action, probed_offset, done_fid = self._probe_resumable_offset(session_uri, total_bytes)
                        if action == "done" and done_fid:
                            self._db_update_job(job_id, uploaded_bytes=total_bytes, drive_file_id=done_fid)
                            return done_fid
                        if action == "resume":
                            offset = probed_offset
                            fh.seek(offset)
                            self._db_update_job(job_id, uploaded_bytes=offset)
                            self._notify_change()
                            continue
                        if action == "recreate" and not recreated:
                            recreated = True
                            session_uri = ""
                            offset = 0
                            self._db_update_job(job_id, resumable_session_uri="", uploaded_bytes=0)
                            restart_with_new_session = True
                            break
                    self._raise_for_drive_http_error(resp, f"Upload chunk ({target_filename})")

            if restart_with_new_session:
                continue
            break

        raise DriveError("upload_incomplete", f"Chunk upload loop ended without Drive completion response: {target_filename}", 502)

    def _verify_uploaded_file_realtime(
        self,
        drive_file_id: str,
        *,
        total_bytes: int,
        local_sha256: str,
        local_md5: str,
    ) -> dict[str, Any]:
        """Verify uploaded file via live files.get readback: retry sha256 -> fallback md5 -> mark unverified if neither present."""
        meta: dict[str, Any] = {}
        attempts = 1 + len(self.checksum_retry_delays)
        for idx in range(attempts):
            meta = self.assert_write_sandbox(drive_file_id)
            if str(meta.get("sha256Checksum") or "").strip():
                break
            if idx < len(self.checksum_retry_delays):
                self._sleep_fn(self.checksum_retry_delays[idx])

        remote_size_raw = meta.get("size")
        remote_size = int(remote_size_raw) if remote_size_raw is not None and str(remote_size_raw).isdigit() else None
        remote_sha256 = str(meta.get("sha256Checksum") or "").strip().lower()
        remote_md5 = str(meta.get("md5Checksum") or "").strip().lower()
        web_url = str(meta.get("webViewLink") or f"https://drive.google.com/file/d/{drive_file_id}/view")

        if remote_size is not None and remote_size != total_bytes:
            return {
                "verified": False,
                "status": "mismatch",
                "checksum_algo": "size",
                "remote_size": remote_size,
                "remote_sha256": remote_sha256,
                "remote_md5": remote_md5,
                "web_url": web_url,
                "error": f"Remote file size mismatch: local {total_bytes} vs remote {remote_size}",
            }

        if remote_sha256:
            if remote_sha256 != local_sha256:
                return {
                    "verified": False,
                    "status": "mismatch",
                    "checksum_algo": "sha256",
                    "remote_size": remote_size,
                    "remote_sha256": remote_sha256,
                    "remote_md5": remote_md5,
                    "web_url": web_url,
                    "error": "Remote sha256Checksum does not match local file",
                }
            return {
                "verified": True,
                "status": "synced",
                "checksum_algo": "sha256",
                "remote_size": remote_size if remote_size is not None else total_bytes,
                "remote_sha256": remote_sha256,
                "remote_md5": remote_md5,
                "web_url": web_url,
                "error": "",
            }

        if remote_md5:
            if remote_md5 != local_md5:
                return {
                    "verified": False,
                    "status": "mismatch",
                    "checksum_algo": "md5",
                    "remote_size": remote_size,
                    "remote_sha256": "",
                    "remote_md5": remote_md5,
                    "web_url": web_url,
                    "error": "Remote md5Checksum does not match local file",
                }
            return {
                "verified": True,
                "status": "synced",
                "checksum_algo": "md5",
                "remote_size": remote_size if remote_size is not None else total_bytes,
                "remote_sha256": "",
                "remote_md5": remote_md5,
                "web_url": web_url,
                "error": "",
            }

        return {
            "verified": False,
            "status": "unverified",
            "checksum_algo": "unverified",
            "remote_size": remote_size,
            "remote_sha256": "",
            "remote_md5": "",
            "web_url": web_url,
            "error": "Drive did not return sha256Checksum or md5Checksum; marked unverified and excluded from config backfill",
        }

    def _list_tasks_bound_to_project_folder(self, project_folder_id: str, current_task: dict[str, Any]) -> list[dict[str, Any]]:
        """Find all tasks bound to the same Drive project folder (checking tasks.drive_folder_id and project_drive_folder_id)."""
        pfid = str(project_folder_id or "").strip()
        cur_tid = str(current_task.get("id") or "")
        all_tasks = self.db.list_tasks() if hasattr(self.db, "list_tasks") else []
        bound_by_id: dict[str, dict[str, Any]] = {}

        for t in all_tasks:
            tid = str(t.get("id") or "").strip()
            if not tid:
                continue
            t_fid = str(t.get("drive_folder_id") or "").strip()
            if not t_fid:
                cfg_path = Path(str(t.get("config_path") or (self.data_dir / "tasks" / tid / "project_config.json")))
                if cfg_path.is_file():
                    try:
                        proj_cfg = load_json_utf8(cfg_path)
                        raw_cfid = proj_cfg.get("project_drive_folder_id")
                        if not is_placeholder_value(raw_cfid):
                            t_fid = str(raw_cfid).strip()
                    except Exception:
                        t_fid = ""
            if t_fid == pfid:
                bound_by_id[tid] = t

        if cur_tid and cur_tid not in bound_by_id:
            bound_by_id[cur_tid] = current_task
        return list(bound_by_id.values())

    def _update_project_manifest(self, task: dict[str, Any], project_folder_id: str) -> dict[str, Any] | None:
        """Aggregate verified assets across all tasks bound to this project folder and create or PATCH the manifest in 00-README-Index/."""
        tid = str(task["id"])
        bound_tasks = self._list_tasks_bound_to_project_folder(project_folder_id, task)
        bound_task_ids = [str(t["id"]) for t in bound_tasks if t.get("id")]
        task_title_by_id = {str(t["id"]): str(t.get("title") or t["id"]) for t in bound_tasks if t.get("id")}

        verified_rows: list[dict[str, Any]] = []
        seen_file_keys: dict[tuple[str, str, str], dict[str, Any]] = {}
        for bt_id in bound_task_ids:
            for a in self._db_list_media_assets(task_id=bt_id):
                if (
                    str(a.get("sync_status") or "") == "synced"
                    and str(a.get("drive_file_id") or "")
                    and str(a.get("checksum_algo") or "") in ("sha256", "md5")
                ):
                    verified_rows.append(a)

        if not verified_rows:
            return None

        index_folder = self._ensure_drive_subfolder(project_folder_id, "00-README-Index")
        index_folder_id = str(index_folder["id"])
        project_folder_name = str(task.get("drive_folder_name") or "") or next(
            (str(t.get("drive_folder_name") or "") for t in bound_tasks if t.get("drive_folder_name")),
            project_folder_id,
        )

        entries: list[dict[str, Any]] = []
        md_lines = [
            f"# {project_folder_name} - Drive Verified File Manifest",
            "",
            f"- Project Folder ID: `{project_folder_id}`",
            f"- Bound Tasks: `{', '.join(bound_task_ids)}`",
            f"- Updated At: `{now_iso()}`",
            "",
            "| Task | Category | Drive Subfolder | Filename | file_id | Size (bytes) | Checksum Algo | Checksum Hash |",
            "|---|---|---|---|---|---:|---|---|",
        ]
        for row in verified_rows:
            row_tid = str(row.get("task_id") or tid)
            meta = _decode_json_field(row.get("media_meta_json"), {})
            algo = str(row.get("checksum_algo") or "")
            hash_val = str(row.get("remote_sha256") or row.get("local_sha256") or "") if algo == "sha256" else str(row.get("remote_md5") or row.get("local_md5") or "")
            sz = int(row.get("remote_size") or row.get("file_bytes") or 0)
            subpath = str(row.get("drive_subfolder_path") or "")
            fid_val = str(row["drive_file_id"])
            fname_val = str(row["filename"])
            dedup_key = (fid_val, subpath, fname_val)
            if dedup_key in seen_file_keys:
                prev_entry = seen_file_keys[dedup_key]
                tids_list = prev_entry.setdefault("task_ids", [prev_entry["task_id"]])
                if row_tid not in tids_list:
                    tids_list.append(row_tid)
                continue

            entry = {
                "asset_id": str(row["asset_id"]),
                "task_id": row_tid,
                "task_title": task_title_by_id.get(row_tid, row_tid),
                "task_ids": [row_tid],
                "category": str(row["category"]),
                "role_key": str(row.get("role_key") or ""),
                "drive_subfolder_path": subpath,
                "filename": fname_val,
                "file_id": fid_val,
                "size": sz,
                "checksum_algo": algo,
                "sha256": str(row.get("remote_sha256") or row.get("local_sha256") or ""),
                "md5": str(row.get("remote_md5") or row.get("local_md5") or ""),
                "web_url": str(row.get("drive_web_url") or ""),
                "verified_at": str(row.get("verified_at") or ""),
                "params": meta if isinstance(meta, dict) else {},
            }
            seen_file_keys[dedup_key] = entry
            entries.append(entry)
            md_lines.append(
                f"| `{row_tid}` | {entry['category']} | `{subpath}` | `{entry['filename']}` | `{entry['file_id']}` | {sz} | {algo} | `{hash_val}` |"
            )

        manifest_obj = {
            "schema_version": "1.0",
            "task_id": tid,
            "task_title": str(task.get("title") or tid),
            "task_ids": bound_task_ids,
            "project_id": str(task.get("project_id") or ""),
            "project_drive_folder_id": project_folder_id,
            "project_folder_name": project_folder_name,
            "updated_at": now_iso(),
            "file_count": len(entries),
            "files": entries,
        }
        json_bytes = (json.dumps(manifest_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        md_bytes = ("\n".join(md_lines) + "\n").encode("utf-8")
        for m_sub in {tid, _sanitize_folder_component(project_folder_id, tid)}:
            manifest_dir = self.manifests_root / m_sub
            manifest_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_bytes(manifest_dir / "panel_file_manifest.json", json_bytes)
            _atomic_write_bytes(manifest_dir / "panel_file_manifest.md", md_bytes)

        children = self._list_children_all_pages(index_folder_id)
        existing_by_name = {
            str(c.get("name") or ""): c
            for c in children
            if not bool(c.get("trashed")) and not c.get("driveId") and str(c.get("mimeType") or "") != DRIVE_FOLDER_MIME
        }

        results: dict[str, str] = {}
        for fname, raw_bytes, mime in (
            ("panel_file_manifest.json", json_bytes, "application/json; charset=utf-8"),
            ("panel_file_manifest.md", md_bytes, "text/markdown; charset=utf-8"),
        ):
            existing = existing_by_name.get(fname)
            if existing and existing.get("id"):
                efid = str(existing["id"])
                self.assert_write_sandbox(efid)
                resp = self._request_with_retry(
                    "PATCH",
                    f"{DRIVE_UPLOAD_BASE}/files/{efid}",
                    params={"uploadType": "media", "fields": "id,name,size,sha256Checksum,md5Checksum,webViewLink"},
                    headers={"Content-Type": mime},
                    content=raw_bytes,
                )
                if resp.status_code not in (200, 201):
                    self._raise_for_drive_http_error(resp, f"Patch manifest {fname}")
                results[fname] = efid
            else:
                self.assert_write_sandbox(index_folder_id)
                s_uri = self._create_resumable_session(index_folder_id, fname, len(raw_bytes), mime.split(";")[0])
                resp = self._request_with_retry(
                    "PUT",
                    s_uri,
                    headers={
                        "Content-Length": str(len(raw_bytes)),
                        "Content-Range": f"bytes 0-{len(raw_bytes) - 1}/{len(raw_bytes)}",
                        "Content-Type": mime.split(";")[0],
                    },
                    content=raw_bytes,
                )
                if resp.status_code not in (200, 201):
                    self._raise_for_drive_http_error(resp, f"Create manifest {fname}")
                created = resp.json() if resp.content else {}
                results[fname] = str((created or {}).get("id") or "")

        return {
            "index_folder_id": index_folder_id,
            "file_count": len(entries),
            "files": results,
        }

    def _run_backfill_for_task(
        self,
        task_id: str,
        *,
        project_folder_id: str,
        confirm_invalidate_approval: bool = False,
    ) -> dict[str, Any]:
        """Collect all verified assets for the task and invoke TaskManager.backfill_drive_to_config."""
        backfill_fn = getattr(self.tasks, "backfill_drive_to_config", None) if self.tasks is not None else None
        if not callable(backfill_fn):
            return {"written": False, "status": "backfill_unavailable"}

        verified = [
            a for a in self._db_list_media_assets(task_id=task_id)
            if str(a.get("sync_status") or "") == "synced"
            and str(a.get("drive_file_id") or "")
            and str(a.get("checksum_algo") or "") in ("sha256", "md5")
        ]
        if not verified:
            return {"written": False, "status": "no_verified_assets"}

        updates = [
            {
                "asset_id": str(a["asset_id"]),
                "category": str(a["category"]),
                "role_key": str(a.get("role_key") or ""),
                "filename": str(a["filename"]),
                "drive_file_id": str(a["drive_file_id"]),
                "sha256": str(a.get("remote_sha256") or a.get("local_sha256") or ""),
                "local_sha256": str(a.get("local_sha256") or ""),
                "checksum_algo": str(a["checksum_algo"]),
            }
            for a in verified
        ]
        res = backfill_fn(
            task_id,
            project_drive_folder_id=project_folder_id,
            asset_updates=updates,
            confirm_invalidate_approval=confirm_invalidate_approval,
        )
        if isinstance(res, dict):
            out = dict(res)
            out.setdefault("task_id", task_id)
            out.setdefault("project_drive_folder_id", project_folder_id)
            return out
        return {"written": False, "status": "unknown", "task_id": task_id}

    def _inspect_remote_name_conflict(
        self,
        target_folder_id: str,
        target_subfolder_path: str,
        target_filename: str,
        total_bytes: int,
        local_sha256: str,
        local_md5: str,
    ) -> dict[str, Any] | None:
        """Paginated dedupe check: reuse identical content, raise 409 on same-name different-content conflict, or return None."""
        escaped = target_filename.replace("\\", "\\\\").replace("'", "\\'")
        items = self._list_children_all_pages(target_folder_id, extra_q=f"name = '{escaped}'")
        same_name_items = [
            it for it in items
            if str(it.get("name") or "") == target_filename
            and not bool(it.get("trashed"))
            and not it.get("driveId")
        ]
        if not same_name_items:
            return None

        for it in same_name_items:
            mime = str(it.get("mimeType") or "")
            fid = str(it.get("id") or "")
            if mime == DRIVE_FOLDER_MIME or mime == DRIVE_SHORTCUT_MIME or mime.startswith(DRIVE_GOOGLE_APP_PREFIX):
                raise DriveError(
                    "remote_name_conflict",
                    f"Remote folder '{target_subfolder_path}' already contains a non-media item named '{target_filename}'; overwrite blocked",
                    409,
                    detail={
                        "reason": "remote_name_conflict",
                        "target_filename": target_filename,
                        "target_folder_id": target_folder_id,
                        "target_subfolder_path": target_subfolder_path,
                        "local_size": total_bytes,
                        "local_sha256": local_sha256,
                        "local_md5": local_md5,
                        "remote_file_id": fid,
                        "remote_size": None,
                        "remote_sha256": "",
                        "remote_md5": "",
                    },
                )

            if not (it.get("sha256Checksum") or it.get("md5Checksum")) or it.get("size") is None:
                it = self._get_file_metadata_realtime(fid)

            r_size_raw = it.get("size")
            r_size = int(r_size_raw) if r_size_raw is not None and str(r_size_raw).isdigit() else None
            r_sha256 = str(it.get("sha256Checksum") or "").strip().lower()
            r_md5 = str(it.get("md5Checksum") or "").strip().lower()

            size_match = (r_size is not None) and (r_size == total_bytes)
            if size_match and r_sha256 and r_sha256 == local_sha256:
                return {
                    "reused": True,
                    "drive_file_id": fid,
                    "remote_size": r_size,
                    "remote_sha256": r_sha256,
                    "remote_md5": r_md5,
                    "checksum_algo": "sha256",
                    "web_url": str(it.get("webViewLink") or f"https://drive.google.com/file/d/{fid}/view"),
                }
            if size_match and not r_sha256 and r_md5 and r_md5 == local_md5:
                return {
                    "reused": True,
                    "drive_file_id": fid,
                    "remote_size": r_size,
                    "remote_sha256": "",
                    "remote_md5": r_md5,
                    "checksum_algo": "md5",
                    "web_url": str(it.get("webViewLink") or f"https://drive.google.com/file/d/{fid}/view"),
                }

        first = same_name_items[0]
        if not (first.get("sha256Checksum") or first.get("md5Checksum")) or first.get("size") is None:
            first = self._get_file_metadata_realtime(str(first["id"]))
        r_size_raw = first.get("size")
        r_size = int(r_size_raw) if r_size_raw is not None and str(r_size_raw).isdigit() else None
        r_sha256 = str(first.get("sha256Checksum") or "").strip().lower()
        r_md5 = str(first.get("md5Checksum") or "").strip().lower()
        raise DriveError(
            "remote_name_conflict",
            f"Remote folder already contains '{target_filename}' with different content; overwrite blocked",
            409,
            detail={
                "reason": "remote_name_conflict",
                "target_filename": target_filename,
                "target_folder_id": target_folder_id,
                "target_subfolder_path": target_subfolder_path,
                "local_size": total_bytes,
                "local_sha256": local_sha256,
                "local_md5": local_md5,
                "remote_file_id": str(first.get("id") or ""),
                "remote_size": r_size,
                "remote_sha256": r_sha256,
                "remote_md5": r_md5,
            },
        )

    def _infer_shot_raw_date_and_batch(self, asset: dict[str, Any], task: dict[str, Any], date_str: str | None, batch: str | None) -> tuple[str, str]:
        meta = _decode_json_field(asset.get("media_meta_json"), {})
        raw_batch = str(batch or (meta.get("batch") if isinstance(meta, dict) else "") or task.get("profile") or "batch1")
        d_str = str(date_str or "").strip()
        if not d_str:
            m = _DATE_YYYYMMDD_RE.search(raw_batch) or _DATE_YYYYMMDD_RE.search(str(asset.get("filename") or ""))
            if m:
                d_str = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
            else:
                d_str = datetime.now(TZ).strftime("%Y-%m-%d")
        return d_str, raw_batch

    def _upload_single_asset(
        self,
        asset: dict[str, Any],
        task: dict[str, Any],
        *,
        project_folder_id: str,
        batch_group_id: str,
        target_filename: str | None = None,
        version: str = "v001",
        group_by_usage: bool = False,
        date_str: str | None = None,
        batch: str | None = None,
        production_count: int = 0,
    ) -> tuple[str, dict[str, Any]]:
        """Run complete single-file upload + readback verification, returning ('uploaded'|'reused'|'unverified', formatted_asset)."""
        aid = str(asset["asset_id"])
        tid = str(task["id"])
        local_path = Path(str(asset.get("local_path") or ""))
        if not local_path.is_file():
            raise DriveError("local_file_missing", f"Local file not found: {asset.get('filename')}", 404)

        upload_name = str(target_filename or asset.get("filename") or local_path.name).strip()
        validate_upload_extension(upload_name)

        total_bytes, local_sha256, local_md5 = compute_file_hashes(local_path)
        if total_bytes <= 0:
            raise DriveError("empty_file_denied", f"Uploading empty 0-byte file is forbidden: {upload_name}", 422)

        cat = str(asset.get("category") or "portrait")
        d_str, b_str = self._infer_shot_raw_date_and_batch(asset, task, date_str, batch)
        segments = resolve_drive_subfolder_segments(
            cat,
            version=version,
            date_str=d_str,
            batch=b_str,
            group_by_usage=group_by_usage,
            production_asset_count=production_count,
        )

        cur_parent_id = project_folder_id
        for seg in segments:
            folder_node = self._ensure_drive_subfolder(cur_parent_id, seg)
            cur_parent_id = str(folder_node["id"])
        target_folder_id = cur_parent_id
        target_subfolder_path = "/".join(segments)

        self.assert_write_sandbox(target_folder_id)

        reused_info = self._inspect_remote_name_conflict(
            target_folder_id,
            target_subfolder_path,
            upload_name,
            total_bytes,
            local_sha256,
            local_md5,
        )
        if reused_info is not None:
            saved = self._db_update_media_asset(
                aid,
                local_sha256=local_sha256,
                local_md5=local_md5,
                file_bytes=total_bytes,
                drive_folder_id=target_folder_id,
                drive_subfolder_path=target_subfolder_path,
                drive_file_id=reused_info["drive_file_id"],
                drive_web_url=reused_info["web_url"],
                remote_sha256=reused_info["remote_sha256"],
                remote_md5=reused_info["remote_md5"],
                remote_size=reused_info["remote_size"],
                checksum_algo=reused_info["checksum_algo"],
                sync_status="synced",
                verified_at=now_iso(),
            )
            self._db_create_job(
                {
                    "batch_group_id": batch_group_id,
                    "asset_id": aid,
                    "task_id": tid,
                    "direction": "upload",
                    "status": "completed",
                    "local_path": str(local_path),
                    "target_folder_id": target_folder_id,
                    "target_subfolder_path": target_subfolder_path,
                    "target_filename": upload_name,
                    "total_bytes": total_bytes,
                    "uploaded_bytes": total_bytes,
                    "chunk_size": self.chunk_size,
                    "local_sha256": local_sha256,
                    "local_md5": local_md5,
                    "drive_file_id": reused_info["drive_file_id"],
                    "remote_sha256": reused_info["remote_sha256"],
                    "remote_md5": reused_info["remote_md5"],
                    "remote_size": reused_info["remote_size"],
                    "checksum_algo": reused_info["checksum_algo"],
                    "attempt_count": 1,
                    "finished_at": now_iso(),
                }
            )
            return "reused", self._format_asset_public(saved or asset)

        job = self._db_create_job(
            {
                "batch_group_id": batch_group_id,
                "asset_id": aid,
                "task_id": tid,
                "direction": "upload",
                "status": "running",
                "local_path": str(local_path),
                "target_folder_id": target_folder_id,
                "target_subfolder_path": target_subfolder_path,
                "target_filename": upload_name,
                "total_bytes": total_bytes,
                "uploaded_bytes": 0,
                "chunk_size": self.chunk_size,
                "local_sha256": local_sha256,
                "local_md5": local_md5,
                "attempt_count": 1,
            }
        )
        job_id = str(job["job_id"])
        self._db_update_media_asset(
            aid,
            local_sha256=local_sha256,
            local_md5=local_md5,
            file_bytes=total_bytes,
            drive_folder_id=target_folder_id,
            drive_subfolder_path=target_subfolder_path,
            sync_status="uploading",
        )
        self._notify_change()

        return self._finish_job_upload_and_verify(
            job_id=job_id,
            asset_id=aid,
            local_path=local_path,
            target_folder_id=target_folder_id,
            target_subfolder_path=target_subfolder_path,
            target_filename=upload_name,
            total_bytes=total_bytes,
            local_sha256=local_sha256,
            local_md5=local_md5,
            mime_type=_guess_mime_type(upload_name),
            existing_session_uri="",
            probe_existing=False,
        )

    def _finish_job_upload_and_verify(
        self,
        *,
        job_id: str,
        asset_id: str,
        local_path: Path,
        target_folder_id: str,
        target_subfolder_path: str,
        target_filename: str,
        total_bytes: int,
        local_sha256: str,
        local_md5: str,
        mime_type: str,
        existing_session_uri: str,
        probe_existing: bool,
    ) -> tuple[str, dict[str, Any]]:
        try:
            drive_fid = self._upload_chunks_with_session(
                job_id,
                asset_id,
                local_path,
                target_folder_id,
                target_filename,
                total_bytes,
                mime_type,
                existing_session_uri=existing_session_uri,
                probe_existing=probe_existing,
            )
        except Exception as exc:
            cur_uri = self._db_get_job_secret_uri(job_id) or existing_session_uri
            is_transient = isinstance(exc, httpx.TransportError) or (
                isinstance(exc, DriveError)
                and (exc.code in ("network_error", "drive_server_error") or exc.status_code in (502, 503, 504))
            )
            raw_msg = exc.message if isinstance(exc, DriveError) else str(exc)
            if cur_uri and is_transient:
                pause_msg = (
                    raw_msg
                    if "Network interrupted; upload can be resumed" in raw_msg
                    else f"Network interrupted; upload can be resumed ({raw_msg})"
                )
                self._db_update_job(job_id, status="paused", error_message=pause_msg)
                if asset_id:
                    self._db_update_media_asset(asset_id, sync_status="paused")
                self._notify_change()
                if isinstance(exc, DriveError):
                    raise DriveError(exc.code, pause_msg, exc.status_code, detail=exc.detail) from exc
                raise DriveError("network_error", pause_msg, 503) from exc

            self._db_update_job(job_id, status="failed", error_message=raw_msg)
            if asset_id:
                self._db_update_media_asset(asset_id, sync_status="failed")
            self._notify_change()
            if isinstance(exc, httpx.TransportError):
                raise DriveError("network_error", f"Network interrupted; upload can be resumed ({type(exc).__name__}: {exc})", 503) from exc
            raise

        self._db_update_job(job_id, status="verifying", drive_file_id=drive_fid)
        self._db_update_media_asset(asset_id, sync_status="verifying")
        self._notify_change()

        ver = self._verify_uploaded_file_realtime(
            drive_fid,
            total_bytes=total_bytes,
            local_sha256=local_sha256,
            local_md5=local_md5,
        )
        if ver["status"] == "mismatch":
            self._db_update_job(
                job_id,
                status="failed",
                remote_size=ver["remote_size"],
                remote_sha256=ver["remote_sha256"],
                remote_md5=ver["remote_md5"],
                checksum_algo=ver["checksum_algo"],
                error_message=ver["error"],
                finished_at=now_iso(),
            )
            saved = self._db_update_media_asset(
                asset_id,
                drive_file_id="",
                drive_web_url="",
                remote_size=ver["remote_size"],
                remote_sha256=ver["remote_sha256"],
                remote_md5=ver["remote_md5"],
                checksum_algo=ver["checksum_algo"],
                sync_status="mismatch",
            )
            self._notify_change()
            return "mismatch", self._format_asset_public(saved or {})

        if ver["status"] == "unverified":
            self._db_update_job(
                job_id,
                status="completed",
                drive_file_id=drive_fid,
                remote_size=ver["remote_size"],
                remote_sha256="",
                remote_md5="",
                checksum_algo="unverified",
                error_message=ver["error"],
                finished_at=now_iso(),
            )
            saved = self._db_update_media_asset(
                asset_id,
                drive_folder_id=target_folder_id,
                drive_subfolder_path=target_subfolder_path,
                drive_file_id=drive_fid,
                drive_web_url=ver["web_url"],
                remote_size=ver["remote_size"],
                remote_sha256="",
                remote_md5="",
                checksum_algo="unverified",
                sync_status="unverified",
            )
            self._notify_change()
            return "unverified", self._format_asset_public(saved or {})

        self._db_update_job(
            job_id,
            status="completed",
            drive_file_id=drive_fid,
            remote_size=ver["remote_size"],
            remote_sha256=ver["remote_sha256"],
            remote_md5=ver["remote_md5"],
            checksum_algo=ver["checksum_algo"],
            error_message="",
            finished_at=now_iso(),
        )
        saved = self._db_update_media_asset(
            asset_id,
            drive_folder_id=target_folder_id,
            drive_subfolder_path=target_subfolder_path,
            drive_file_id=drive_fid,
            drive_web_url=ver["web_url"],
            remote_size=ver["remote_size"],
            remote_sha256=ver["remote_sha256"],
            remote_md5=ver["remote_md5"],
            checksum_algo=ver["checksum_algo"],
            sync_status="synced",
            verified_at=now_iso(),
        )
        self._notify_change()
        return "uploaded", self._format_asset_public(saved or {})

    def upload_assets(
        self,
        *,
        task_id: str | None = None,
        asset_id: str | None = None,
        scope: str = "all",
        limit: int | None = None,
        target_filename: str | None = None,
        version: str = "v001",
        group_by_usage: bool = False,
        date_str: str | None = None,
        batch: str | None = None,
        confirm_invalidate_approval: bool = False,
    ) -> dict[str, Any]:
        """Upload a single asset or task-scoped batch to Drive, verify checksums, update manifest, and backfill config."""
        with self._io_lock:
            target_assets: list[dict[str, Any]] = []
            if asset_id:
                aid = _validate_safe_token(asset_id, "asset_id")
                one = self._db_get_media_asset(aid)
                if not one:
                    raise DriveError("asset_not_found", f"Asset not found: {aid}", 404)
                tid = str(one.get("task_id") or "")
                if not tid:
                    raise DriveError("task_required", "Asset is not bound to a task; assign it to a task before uploading", 422)
                task = self._require_task(tid)
                target_assets = [one]
            elif task_id:
                task = self._require_task(task_id)
                tid = str(task["id"])
                self.sync_task_local_assets(tid)
                all_rows = self._dedupe_assets_by_key(self._db_list_media_assets(task_id=tid))
                sc = str(scope or "all").strip().lower()
                if sc == "precheck":
                    cand = [r for r in all_rows if r.get("category") == "precheck"]
                elif sc == "assets":
                    cand = [r for r in all_rows if r.get("category") in ("portrait", "scene", "voice", "raw_original")]
                elif sc == "deliveries":
                    cand = [r for r in all_rows if r.get("category") in ("delivery_9x16", "preview", "contact_sheet")]
                elif sc == "outputs":
                    order_map = {"delivery_9x16": 0, "preview": 1, "contact_sheet": 2, "shot_raw": 3}
                    cand = [r for r in all_rows if r.get("category") in OUTPUT_CATEGORIES]
                    cand.sort(key=lambda r: (order_map.get(str(r.get("category")), 9), str(r.get("filename") or "")))
                else:
                    cand = list(all_rows)
                target_assets = [r for r in cand if str(r.get("sync_status") or "") != "synced"]
                if not target_assets and cand:
                    target_assets = cand
                if limit is not None and int(limit) > 0:
                    target_assets = target_assets[: int(limit)]
            else:
                raise DriveError("missing_target", "Provide either asset_id or task_id", 422)

            if not target_assets:
                raise DriveError("no_assets_to_upload", "No uploadable local files found in the selected scope", 422)

            # Fast pre-validation of extensions and local files before prompting folder confirmation or making network calls
            for item in target_assets:
                up_name = str(target_filename or item.get("filename") or "").strip() if asset_id else str(item.get("filename") or "").strip()
                validate_upload_extension(up_name)
                lp = Path(str(item.get("local_path") or ""))
                if not lp.is_file():
                    raise DriveError("local_file_missing", f"Local file not found: {up_name}", 404)
                if lp.stat().st_size <= 0:
                    raise DriveError("empty_file_denied", f"Uploading empty 0-byte file is forbidden: {up_name}", 422)

            project_folder_id, _ = self._resolve_project_folder_for_upload(task)
            all_task_assets = self._db_list_media_assets(task_id=tid)
            prod_count = sum(1 for r in all_task_assets if r.get("category") in PRODUCTION_CATEGORIES)
            batch_group_id = f"bg_{uuid.uuid4().hex[:10]}"

            uploaded: list[dict[str, Any]] = []
            reused: list[dict[str, Any]] = []
            unverified: list[dict[str, Any]] = []
            mismatched: list[dict[str, Any]] = []
            loop_exc: Exception | None = None

            for idx, item in enumerate(target_assets):
                try:
                    outcome, fmt_asset = self._upload_single_asset(
                        item,
                        task,
                        project_folder_id=project_folder_id,
                        batch_group_id=batch_group_id,
                        target_filename=(target_filename if asset_id else None),
                        version=version,
                        group_by_usage=group_by_usage,
                        date_str=date_str,
                        batch=batch,
                        production_count=prod_count,
                    )
                except Exception as exc:
                    loop_exc = exc
                    # If current job paused due to network/5xx error, queue remaining batch files as pending for full-batch resume
                    is_paused_interrupt = isinstance(exc, DriveError) and (
                        exc.code in ("network_error", "drive_server_error") or exc.status_code in (502, 503, 504)
                    )
                    if is_paused_interrupt and idx + 1 < len(target_assets):
                        existing_pending_aids = {
                            str(j.get("asset_id") or "")
                            for j in self._db_list_jobs_public(task_id=tid, status=("paused", "pending"))
                        }
                        for rem in target_assets[idx + 1 :]:
                            rem_aid = str(rem.get("asset_id") or "")
                            rem_lp = Path(str(rem.get("local_path") or ""))
                            if not rem_aid or rem_aid in existing_pending_aids or not rem_lp.is_file():
                                continue
                            rem_name = str(rem.get("filename") or rem_lp.name).strip()
                            rem_cat = str(rem.get("category") or "portrait")
                            rem_d, rem_b = self._infer_shot_raw_date_and_batch(rem, task, date_str, batch)
                            rem_segs = resolve_drive_subfolder_segments(
                                rem_cat,
                                version=version,
                                date_str=rem_d,
                                batch=rem_b,
                                group_by_usage=group_by_usage,
                                production_asset_count=prod_count,
                            )
                            rem_bytes = int(rem.get("file_bytes") or rem_lp.stat().st_size)
                            self._db_create_job(
                                {
                                    "batch_group_id": batch_group_id,
                                    "asset_id": rem_aid,
                                    "task_id": tid,
                                    "direction": "upload",
                                    "status": "pending",
                                    "local_path": str(rem_lp),
                                    "target_folder_id": str(rem.get("drive_folder_id") or ""),
                                    "target_subfolder_path": "/".join(rem_segs),
                                    "target_filename": rem_name,
                                    "total_bytes": rem_bytes,
                                    "uploaded_bytes": 0,
                                    "chunk_size": self.chunk_size,
                                    "local_sha256": str(rem.get("local_sha256") or ""),
                                    "local_md5": str(rem.get("local_md5") or ""),
                                    "error_message": "Paused after prior file network interruption; waiting for batch resume",
                                }
                            )
                            self._db_update_media_asset(rem_aid, sync_status="paused")
                        self._notify_change()
                    break

                if outcome == "uploaded":
                    uploaded.append(fmt_asset)
                elif outcome == "reused":
                    reused.append(fmt_asset)
                elif outcome == "unverified":
                    unverified.append(fmt_asset)
                elif outcome == "mismatch":
                    mismatched.append(fmt_asset)

            # Even if a later file in the batch fails with 409/error, update Drive manifest and backfill earlier verified files
            manifest_res = None
            backfill_res: dict[str, Any] = {"written": False, "status": "no_verified_assets"}
            if uploaded or reused:
                try:
                    manifest_res = self._update_project_manifest(task, project_folder_id)
                except Exception as mf_exc:
                    if loop_exc is None:
                        raise
                    log.warning("Remote manifest update incomplete after partial batch success (preserving original error): %s", mf_exc)
                backfill_res = self._run_backfill_for_task(
                    tid,
                    project_folder_id=project_folder_id,
                    confirm_invalidate_approval=confirm_invalidate_approval,
                )

            if loop_exc is not None:
                if isinstance(loop_exc, DriveError):
                    det = dict(loop_exc.detail or {})
                    if uploaded or reused:
                        det["partial_uploaded_count"] = len(uploaded) + len(reused)
                        det["partial_manifest"] = manifest_res
                        det["partial_backfill"] = backfill_res
                    loop_exc.detail = det
                raise loop_exc

            if mismatched and not (uploaded or reused):
                raise DriveError(
                    "upload_checksum_mismatch",
                    f"Upload completed but remote checksum verification failed ({len(mismatched)} file(s)); indexing and backfill aborted",
                    422,
                    detail={"mismatched": mismatched},
                )

            return {
                "ok": len(mismatched) == 0,
                "task_id": tid,
                "project_drive_folder_id": project_folder_id,
                "uploaded": uploaded,
                "reused": reused,
                "unverified": unverified,
                "mismatched": mismatched,
                "manifest": manifest_res,
                "backfill": backfill_res,
            }

    def resume_jobs(
        self,
        *,
        task_id: str | None = None,
        job_id: str | None = None,
        confirm_invalidate_approval: bool = False,
    ) -> dict[str, Any]:
        """Resume interrupted upload jobs by probing 308 offset, uploading remaining chunks, verifying, updating manifest, and backfilling."""
        with self._io_lock:
            if job_id:
                jid = _validate_safe_token(job_id, "job_id")
                pub = self._db_get_job_public(jid)
                if not pub:
                    raise DriveError("job_not_found", f"Sync job not found: {jid}", 404)
                if pub.get("direction") != "upload":
                    raise DriveError("invalid_job_direction", "Only upload jobs can be resumed", 422)
                if pub.get("status") == "completed":
                    return {"ok": True, "resumed_jobs": [pub], "manifest": None, "backfill": {"written": False, "status": "already_completed"}}
                jobs_to_run = [pub]
            else:
                tid_filter = _validate_safe_token(task_id, "task_id") if task_id else None
                jobs_to_run = self._db_list_jobs_public(task_id=tid_filter, status=("paused", "pending"))
                jobs_to_run = [j for j in jobs_to_run if j.get("direction") == "upload"]

            if not jobs_to_run:
                raise DriveError("no_resumable_jobs", "No resumable upload jobs found", 422)

            resumed_results: list[dict[str, Any]] = []
            touched_tasks: dict[str, str] = {}
            resume_exc: Exception | None = None
            # Resume in ascending created_at order to preserve batch ordering
            ordered_jobs = sorted(jobs_to_run, key=lambda r: (str(r.get("created_at") or ""), str(r.get("job_id") or "")))

            for jpub in ordered_jobs:
                try:
                    jid = str(jpub["job_id"])
                    tid = str(jpub.get("task_id") or "")
                    aid = str(jpub.get("asset_id") or "")
                    task = self._require_task(tid)
                    project_folder_id, _ = self._resolve_project_folder_for_upload(task)

                    local_path = Path(str(jpub.get("local_path") or ""))
                    if not local_path.is_file():
                        raise DriveError("local_file_missing", f"Local file missing for resume: {local_path.name}", 404)
                    target_filename = str(jpub.get("target_filename") or local_path.name)
                    validate_upload_extension(target_filename)

                    target_subfolder_path = str(jpub.get("target_subfolder_path") or "")
                    target_folder_id = str(jpub.get("target_folder_id") or "")
                    if not target_folder_id:
                        segs = [s for s in target_subfolder_path.split("/") if s]
                        if not segs and aid:
                            asset_row = self._db_get_media_asset(aid) or {}
                            cat = str(asset_row.get("category") or "portrait")
                            d_str, b_str = self._infer_shot_raw_date_and_batch(asset_row, task, None, None)
                            segs = resolve_drive_subfolder_segments(cat, date_str=d_str, batch=b_str)
                            target_subfolder_path = "/".join(segs)
                        cur_pid = project_folder_id
                        for seg in segs:
                            fnode = self._ensure_drive_subfolder(cur_pid, seg)
                            cur_pid = str(fnode["id"])
                        target_folder_id = cur_pid
                        self._db_update_job(jid, target_folder_id=target_folder_id, target_subfolder_path=target_subfolder_path)
                    self.assert_write_sandbox(target_folder_id)

                    total_bytes, local_sha256, local_md5 = compute_file_hashes(local_path)
                    if total_bytes <= 0:
                        raise DriveError("empty_file_denied", f"Uploading empty 0-byte file is forbidden: {target_filename}", 422)

                    secret_uri = self._db_get_job_secret_uri(jid)
                    self._db_update_job(
                        jid,
                        status="running",
                        total_bytes=total_bytes,
                        local_sha256=local_sha256,
                        local_md5=local_md5,
                        attempt_count=int(jpub.get("attempt_count") or 0) + 1,
                        error_message="",
                    )
                    if aid:
                        self._db_update_media_asset(
                            aid,
                            drive_folder_id=target_folder_id,
                            drive_subfolder_path=target_subfolder_path,
                            sync_status="uploading",
                        )
                    self._notify_change()

                    if not secret_uri:
                        reused_info = self._inspect_remote_name_conflict(
                            target_folder_id,
                            target_subfolder_path,
                            target_filename,
                            total_bytes,
                            local_sha256,
                            local_md5,
                        )
                        if reused_info is not None:
                            self._db_update_job(
                                jid,
                                status="completed",
                                uploaded_bytes=total_bytes,
                                drive_file_id=reused_info["drive_file_id"],
                                remote_sha256=reused_info["remote_sha256"],
                                remote_md5=reused_info["remote_md5"],
                                remote_size=reused_info["remote_size"],
                                checksum_algo=reused_info["checksum_algo"],
                                finished_at=now_iso(),
                            )
                            if aid:
                                self._db_update_media_asset(
                                    aid,
                                    drive_folder_id=target_folder_id,
                                    drive_subfolder_path=target_subfolder_path,
                                    drive_file_id=reused_info["drive_file_id"],
                                    drive_web_url=reused_info["web_url"],
                                    remote_sha256=reused_info["remote_sha256"],
                                    remote_md5=reused_info["remote_md5"],
                                    remote_size=reused_info["remote_size"],
                                    checksum_algo=reused_info["checksum_algo"],
                                    sync_status="synced",
                                    verified_at=now_iso(),
                                )
                            touched_tasks[tid] = project_folder_id
                            resumed_results.append(self._db_get_job_public(jid) or jpub)
                            continue

                    outcome, _ = self._finish_job_upload_and_verify(
                        job_id=jid,
                        asset_id=aid,
                        local_path=local_path,
                        target_folder_id=target_folder_id,
                        target_subfolder_path=target_subfolder_path,
                        target_filename=target_filename,
                        total_bytes=total_bytes,
                        local_sha256=local_sha256,
                        local_md5=local_md5,
                        mime_type=_guess_mime_type(target_filename),
                        existing_session_uri=secret_uri,
                        probe_existing=bool(secret_uri),
                    )
                    if outcome == "uploaded":
                        touched_tasks[tid] = project_folder_id
                    resumed_results.append(self._db_get_job_public(jid) or jpub)
                except Exception as exc:
                    resume_exc = exc
                    break

            manifest_res = None
            backfill_res: dict[str, Any] = {"written": False, "status": "no_verified_assets"}
            for tid, pfid in touched_tasks.items():
                t_obj = self._require_task(tid)
                try:
                    manifest_res = self._update_project_manifest(t_obj, pfid)
                except Exception as mf_exc:
                    if resume_exc is None:
                        raise
                    log.warning("Remote manifest update incomplete after partial resume success (preserving original error): %s", mf_exc)
                backfill_res = self._run_backfill_for_task(
                    tid,
                    project_folder_id=pfid,
                    confirm_invalidate_approval=confirm_invalidate_approval,
                )

            if resume_exc is not None:
                raise resume_exc

            return {
                "ok": True,
                "resumed_jobs": resumed_results,
                "manifest": manifest_res,
                "backfill": backfill_res,
            }

    def confirm_backfill(self, task_id: str, *, confirm_invalidate_approval: bool = True) -> dict[str, Any]:
        """Confirm writing Drive backfill into an approved task config.json (invalidates approval and requires re-check)."""
        task = self._require_task(task_id)
        tid = str(task["id"])
        project_folder_id, _ = self._resolve_project_folder_for_upload(task)
        res = self._run_backfill_for_task(
            tid,
            project_folder_id=project_folder_id,
            confirm_invalidate_approval=bool(confirm_invalidate_approval),
        )
        self._notify_change()
        return {"ok": True, "task_id": tid, "backfill": res}


def _drive_err_response(exc: DriveError) -> JSONResponse:
    payload: dict[str, Any] = {
        "error": exc.message,
        "reason": exc.code,
        "detail": exc.detail,
    }
    if exc.status_code == 409 and isinstance(exc.detail, dict):
        for k in (
            "suggested_name",
            "suggested_year",
            "existing_folders",
            "target_filename",
            "target_subfolder_path",
            "local_size",
            "local_sha256",
            "local_md5",
            "remote_file_id",
            "remote_size",
            "remote_sha256",
            "remote_md5",
        ):
            if k in exc.detail and k not in payload:
                payload[k] = exc.detail[k]
    return JSONResponse(payload, status_code=exc.status_code)


async def _read_json_dict(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise DriveError("invalid_json", f"Invalid JSON request body: {exc}", 422) from exc
    if not isinstance(data, dict):
        raise DriveError("invalid_json", "JSON request body must be an object", 422)
    return data


def _handle_drive_route_exc(exc: Exception) -> JSONResponse:
    if isinstance(exc, DriveError):
        return _drive_err_response(exc)
    if isinstance(exc, httpx.TransportError):
        return _drive_err_response(
            DriveError("network_error", f"Network connection or transfer interrupted ({type(exc).__name__}): {exc}", 503)
        )
    if isinstance(exc, TaskError):
        return _drive_err_response(DriveError(exc.code, exc.message, exc.status_code, detail=exc.detail))
    log.exception("Unexpected exception in Drive router: %s", exc)
    return _drive_err_response(DriveError("internal_drive_error", f"Drive operation failed ({type(exc).__name__}): {exc}", 500))


def create_drive_router(drive_mgr: DriveManager) -> APIRouter:
    """Build REST router for asset library, first-frame precheck, and Google Drive sandbox sync."""
    router = APIRouter()

    @router.get("/api/drive/status")
    async def api_drive_status():
        try:
            return await asyncio.to_thread(drive_mgr.get_status)
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.post("/api/drive/auth/start")
    async def api_drive_auth_start():
        try:
            return await asyncio.to_thread(drive_mgr.start_auth)
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.post("/api/drive/disconnect")
    async def api_drive_disconnect():
        try:
            return await asyncio.to_thread(drive_mgr.disconnect)
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.get("/api/drive/browse")
    async def api_drive_browse(folder_id: str | None = None):
        try:
            return await asyncio.to_thread(drive_mgr.browse_folder, folder_id)
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.post("/api/drive/import")
    async def api_drive_import(request: Request):
        try:
            body = await _read_json_dict(request)
            task_id = str(body.get("task_id") or "").strip()
            if not task_id:
                raise DriveError("missing_task_id", "Select a target task before importing", 422)
            return await asyncio.to_thread(
                drive_mgr.import_from_drive,
                task_id,
                items=body.get("items"),
                file_ids=body.get("file_ids"),
                target_category=str(body.get("target_category") or body.get("category") or "portrait"),
                role_key=str(body.get("role_key") or ""),
                target_filename=body.get("target_filename"),
            )
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.post("/api/drive/project-folder/confirm")
    async def api_drive_project_folder_confirm(request: Request):
        try:
            body = await _read_json_dict(request)
            task_id = str(body.get("task_id") or "").strip()
            if not task_id:
                raise DriveError("missing_task_id", "Missing task_id", 422)
            return await asyncio.to_thread(
                drive_mgr.confirm_project_folder,
                task_id,
                folder_name=body.get("folder_name"),
                year=body.get("year"),
                drive_folder_id=body.get("drive_folder_id"),
            )
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.post("/api/drive/upload")
    async def api_drive_upload(request: Request):
        try:
            body = await _read_json_dict(request)
            return await asyncio.to_thread(
                drive_mgr.upload_assets,
                task_id=body.get("task_id"),
                asset_id=body.get("asset_id"),
                scope=str(body.get("scope") or "all"),
                limit=body.get("limit"),
                target_filename=body.get("target_filename"),
                version=str(body.get("version") or "v001"),
                group_by_usage=_parse_bool(body.get("group_by_usage"), False),
                date_str=body.get("date"),
                batch=body.get("batch"),
                confirm_invalidate_approval=_parse_bool(body.get("confirm_invalidate_approval"), False),
            )
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.post("/api/drive/jobs/resume")
    async def api_drive_jobs_resume(request: Request):
        try:
            body = await _read_json_dict(request)
            return await asyncio.to_thread(
                drive_mgr.resume_jobs,
                task_id=body.get("task_id"),
                job_id=body.get("job_id"),
                confirm_invalidate_approval=_parse_bool(body.get("confirm_invalidate_approval"), False),
            )
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.post("/api/drive/backfill-confirm")
    async def api_drive_backfill_confirm(request: Request):
        try:
            body = await _read_json_dict(request)
            task_id = str(body.get("task_id") or "").strip()
            if not task_id:
                raise DriveError("missing_task_id", "Missing task_id", 422)
            return await asyncio.to_thread(
                drive_mgr.confirm_backfill,
                task_id,
                confirm_invalidate_approval=_parse_bool(body.get("confirm_invalidate_approval"), True),
            )
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.get("/api/assets")
    async def api_assets_list(task_id: str | None = None):
        try:
            return await asyncio.to_thread(drive_mgr.list_assets_payload, task_id)
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.get("/api/assets/{asset_id}/preview")
    async def api_assets_preview(asset_id: str):
        try:
            fpath = await asyncio.to_thread(drive_mgr.resolve_local_preview_file, asset_id)
            return FileResponse(fpath, media_type=_guess_mime_type(fpath.name), headers={"Cache-Control": "no-store"})
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.post("/api/assets/upload-local")
    async def api_assets_upload_local(request: Request):
        try:
            fields, uploaded = await _parse_multipart_upload(request)
            task_id = str(fields.get("task_id") or "").strip()
            if not task_id:
                raise DriveError("missing_task_id", "Select a task first", 422)
            if uploaded is None:
                raise DriveError("missing_file", "Select a local file to upload", 422)
            fname, content = uploaded
            return await asyncio.to_thread(
                drive_mgr.upload_local_asset,
                task_id,
                category=str(fields.get("category") or "portrait"),
                filename=fname,
                content=content,
                role_key=str(fields.get("role_key") or ""),
                keep_raw_copy=_parse_bool(fields.get("keep_raw_copy"), False),
            )
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.post("/api/assets/precheck")
    async def api_assets_precheck(request: Request):
        try:
            body = await _read_json_dict(request)
            task_id = str(body.get("task_id") or "").strip()
            if not task_id:
                raise DriveError("missing_task_id", "Select a task to run precheck", 422)
            return await asyncio.to_thread(drive_mgr.run_precheck, task_id)
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    @router.get("/api/assets/precheck-image/{task_id}")
    async def api_assets_precheck_image(task_id: str):
        try:
            fpath = await asyncio.to_thread(drive_mgr.resolve_precheck_image_file, task_id)
            return FileResponse(fpath, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
        except Exception as exc:
            return _handle_drive_route_exc(exc)

    return router
