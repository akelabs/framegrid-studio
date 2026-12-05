"""Panel configuration loader, portable tool discovery, read-only external session
scanner, and write-request security guards.

Design boundaries:
1. Zero hardcoded personal paths, drive letters, usernames, or machine aliases.
   Settings such as colab_exe, host_alias, and h3_dir are resolved from
   data/panel_config.json first, then environment variables, PATH, and portable fallbacks.
2. When scanning local or external colab_sessions.json files, only session names and
   endpoints are extracted; connection tokens and proxy URLs are discarded and never
   cached, logged, or returned over HTTP.
3. All non-GET/HEAD requests must pass three guards: Host allowlist, Origin check,
   and custom header X-Colab-Panel: 1.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import sys
from typing import Any

log = logging.getLogger("panel.config")

PANEL_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(PANEL_DIR)
PROJECT_DIR = os.path.dirname(APP_DIR)

DEFAULT_VERSION = "0.7.0"

VERTEX_DEFAULT_HOST = "us-central1-aiplatform.googleapis.com"
VERTEX_DEFAULT_TEXT_MODEL = "gemini-2.5-flash"
STUDIO_WORKSPACE_TASK_ID = "studio_workspace"

DRIVE_CLIENT_SECRET_FILENAME = "drive_client_secret.json"
DRIVE_TOKEN_FILENAME = "drive_token.json"

_HOST_PORT_RE = re.compile(r"^(127\.0\.0\.1|localhost):(\d{1,5})$", re.IGNORECASE)

_CLOUD_SYNC_PATTERNS: tuple[tuple[str, str], ...] = (
    ("onedrive", "OneDrive"),
    ("dropbox", "Dropbox"),
    ("icloud", "iCloud Drive"),
    ("iclouddrive", "iCloud Drive"),
    ("mobile documents", "iCloud Drive"),
    ("google drive", "Google Drive"),
    ("googledrive", "Google Drive"),
    ("my drive", "Google Drive"),
    ("drivefs", "Google Drive"),
    ("synologydrive", "Synology Drive"),
    ("synology drive", "Synology Drive"),
    ("box sync", "Box Drive"),
    ("pcloud", "pCloud Drive"),
    ("nextcloud", "Nextcloud"),
)


def resolve_drive_secret_path(data_dir: str | os.PathLike[str]) -> str:
    """Return local Google Drive OAuth client config path (contents are never exposed)."""
    return os.path.join(os.path.abspath(os.fspath(data_dir)), DRIVE_CLIENT_SECRET_FILENAME)


def resolve_drive_token_path(data_dir: str | os.PathLike[str]) -> str:
    """Return local Google Drive OAuth token cache path (contents are never exposed)."""
    return os.path.join(os.path.abspath(os.fspath(data_dir)), DRIVE_TOKEN_FILENAME)


def detect_cloud_sync_dir(data_dir: str | os.PathLike[str]) -> dict[str, Any]:
    """Detect whether data_dir (or its resolved symlink target) lives inside a cloud sync folder."""
    abs_path = os.path.abspath(os.fspath(data_dir))
    real_path = os.path.realpath(abs_path)
    candidates = [abs_path]
    if os.path.normcase(real_path) != os.path.normcase(abs_path):
        candidates.append(real_path)

    matched_provider: str | None = None

    for env_key in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        env_val = (os.environ.get(env_key) or "").strip()
        if not env_val:
            continue
        env_abs = os.path.abspath(os.path.expanduser(env_val))
        env_real = os.path.realpath(env_abs)
        for cand in candidates:
            for base in (env_abs, env_real):
                try:
                    c_norm = os.path.normcase(cand)
                    b_norm = os.path.normcase(base)
                    if os.path.commonpath([b_norm, c_norm]) == b_norm:
                        matched_provider = f"OneDrive ({env_key})"
                        break
                except ValueError:
                    continue
            if matched_provider:
                break
        if matched_provider:
            break

    if matched_provider is None:
        for cand in candidates:
            parts = [p.lower() for p in Path(cand).parts if p]
            low_full = cand.lower()
            for token, provider in _CLOUD_SYNC_PATTERNS:
                if any(token in part for part in parts) or token in low_full:
                    matched_provider = provider
                    break
            if matched_provider:
                break

    if matched_provider:
        return {
            "warn": True,
            "provider": matched_provider,
            "path": abs_path,
            "message": (
                f"Detected runtime data directory inside a cloud-synced folder ({matched_provider}). "
                "Do not store data/ (including drive_token.json, drive_client_secret.json, and SQLite DBs) "
                "inside cloud sync folders to prevent credential leaks and SQLite lock corruption."
            ),
        }

    return {
        "warn": False,
        "provider": None,
        "path": abs_path,
        "message": None,
    }


def load_panel_config(data_dir: str) -> dict:
    """Load <data_dir>/panel_config.json, returning an empty dict if missing or malformed."""
    path = os.path.join(data_dir, "panel_config.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        log.warning("Failed to read panel_config.json: %s", exc)
        return {}


def resolve_colab_exe(
    explicit_exe: str | None = None,
    cfg: dict | None = None,
    project_dir: str | None = None,
) -> str:
    """Resolve the Colab CLI executable path with zero hardcoded personal directories:
    explicit argument -> panel_config.json['colab_exe'] -> COLAB_EXE env -> PATH -> adjacent virtualenv.
    """
    if explicit_exe and str(explicit_exe).strip():
        return str(explicit_exe).strip()

    cfg_exe = (cfg or {}).get("colab_exe")
    if isinstance(cfg_exe, str) and cfg_exe.strip():
        return os.path.expanduser(cfg_exe.strip())

    env_exe = os.environ.get("COLAB_EXE")
    if env_exe and env_exe.strip():
        return os.path.expanduser(env_exe.strip())

    which_exe = shutil.which("colab") or shutil.which("colab.exe")
    if which_exe:
        return os.path.abspath(which_exe)

    proj = os.path.abspath(project_dir or PROJECT_DIR)
    parent = os.path.dirname(proj)
    search_roots = (
        proj,
        parent,
        os.path.join(parent, "colab-cli"),
        os.getcwd(),
    )
    for base in search_roots:
        for rel in (
            os.path.join(".venv", "Scripts", "colab.exe"),
            os.path.join(".venv", "bin", "colab"),
        ):
            candidate = os.path.join(base, rel)
            if os.path.isfile(candidate):
                return os.path.abspath(candidate)

    return "colab"


def resolve_python_for_colab(colab_exe: str) -> str:
    """Locate the Python interpreter adjacent to the colab_cli binary."""
    if colab_exe and os.path.sep in colab_exe:
        scripts_dir = os.path.dirname(os.path.abspath(colab_exe))
        for py_name in ("python.exe", "python3", "python"):
            candidate = os.path.join(scripts_dir, py_name)
            if os.path.isfile(candidate):
                return candidate
    return sys.executable


def resolve_host_alias(cfg: dict | None = None) -> str:
    """Resolve display alias for this host: panel_config -> PANEL_HOST_ALIAS env -> hostname."""
    for key in ("host_alias", "host"):
        val = (cfg or {}).get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    env_val = os.environ.get("PANEL_HOST_ALIAS")
    if env_val and env_val.strip():
        return env_val.strip()
    try:
        hn = socket.gethostname().strip()
        if hn:
            return hn
    except Exception:
        pass
    return "local"


def _iter_ancestors(start_dir: str, max_levels: int = 4):
    """Yield start_dir and up to max_levels parent directories."""
    cur = os.path.abspath(start_dir)
    yield cur
    for _ in range(max_levels):
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        yield parent
        cur = parent


def _find_workflows_dir(project_dir: str | None = None) -> str | None:
    """Search up to 4 ancestor levels for a bundled workflows/ directory."""
    roots = (
        [os.path.abspath(project_dir)]
        if project_dir
        else list(dict.fromkeys([os.path.abspath(PROJECT_DIR), os.path.abspath(APP_DIR)]))
    )
    for start in roots:
        for anc in _iter_ancestors(start, max_levels=4):
            cand = os.path.join(anc, "workflows")
            if os.path.isdir(cand):
                return os.path.abspath(cand)
    return None


def resolve_h3_dir(cfg: dict | None = None, project_dir: str | None = None) -> str:
    """Resolve the remote GPU orchestration scripts directory:
    1. cfg['h3_dir'] if provided (no ancestor fallback, keeping test runs isolated);
    2. Ancestor workflows/video-pipeline directory if present;
    3. Fallback to <project_dir>/h3.
    """
    val = (cfg or {}).get("h3_dir")
    if isinstance(val, str) and val.strip():
        return os.path.abspath(os.path.expanduser(val.strip()))

    roots = (
        [os.path.abspath(project_dir)]
        if project_dir
        else list(dict.fromkeys([os.path.abspath(PROJECT_DIR), os.path.abspath(APP_DIR)]))
    )
    for start in roots:
        for anc in _iter_ancestors(start, max_levels=4):
            cand = os.path.join(anc, "workflows", "video-pipeline")
            if os.path.isdir(cand):
                return os.path.abspath(cand)

    return os.path.join(os.path.abspath(project_dir or PROJECT_DIR), "h3")


def resolve_bootstrap_config(cfg: dict | None = None, h3_dir: str | None = None) -> str:
    """Resolve baseline model bootstrap config path used when starting ComfyUI."""
    val = (cfg or {}).get("bootstrap_config")
    if isinstance(val, str) and val.strip():
        return os.path.abspath(os.path.expanduser(val.strip()))
    base_h3 = h3_dir or resolve_h3_dir(cfg)
    return os.path.join(base_h3, "template_project_config.json")


def resolve_sample_demo_config(cfg: dict | None = None, project_dir: str | None = None) -> str:
    """Resolve an optional sample project config file:
    1. cfg['sample_demo_config'] if provided;
    2. Ancestor workflows/sample-demo/demo_config.json if present;
    3. Fallback to resolve_h3_dir()/demo_config.json.
    """
    val = (cfg or {}).get("sample_demo_config")
    if isinstance(val, str) and val.strip():
        return os.path.abspath(os.path.expanduser(val.strip()))

    roots = (
        [os.path.abspath(project_dir)]
        if project_dir
        else list(dict.fromkeys([os.path.abspath(PROJECT_DIR), os.path.abspath(APP_DIR)]))
    )
    for start in roots:
        for anc in _iter_ancestors(start, max_levels=4):
            cand = os.path.join(anc, "workflows", "sample-demo", "demo_config.json")
            if os.path.isfile(cand):
                return os.path.abspath(cand)

    base_h3 = resolve_h3_dir(cfg, project_dir=project_dir)
    return os.path.join(base_h3, "demo_config.json")


def _collect_config_files_under(path_str: str, out: list[str], seen: set[str], recursive: bool = True) -> None:
    if not path_str:
        return
    p = os.path.abspath(os.path.expanduser(path_str))
    if os.path.isfile(p):
        if p.lower().endswith("_config.json"):
            key = os.path.normcase(p)
            if key not in seen:
                seen.add(key)
                out.append(p)
        return
    if not os.path.isdir(p):
        return
    if recursive:
        for root, dirs, files in os.walk(p):
            dirs.sort()
            for fn in sorted(files):
                if fn.lower().endswith("_config.json"):
                    full = os.path.abspath(os.path.join(root, fn))
                    key = os.path.normcase(full)
                    if key not in seen:
                        seen.add(key)
                        out.append(full)
    else:
        for fn in sorted(os.listdir(p)):
            if fn.lower().endswith("_config.json"):
                full = os.path.abspath(os.path.join(p, fn))
                if os.path.isfile(full):
                    key = os.path.normcase(full)
                    if key not in seen:
                        seen.add(key)
                        out.append(full)


def resolve_sample_configs(cfg: dict | None = None, project_dir: str | None = None) -> list[str]:
    """Discover existing *_config.json templates across h3_dir, workflows/, and extra_config_dirs."""
    cfg = cfg or {}
    out: list[str] = []
    seen: set[str] = set()

    h3_dir = resolve_h3_dir(cfg, project_dir=project_dir)
    _collect_config_files_under(h3_dir, out, seen, recursive=True)

    workflows_dir = _find_workflows_dir(project_dir=project_dir)
    if workflows_dir:
        _collect_config_files_under(workflows_dir, out, seen, recursive=True)

    extra_dirs = cfg.get("extra_config_dirs") or []
    if isinstance(extra_dirs, str):
        extra_dirs = [extra_dirs]
    if isinstance(extra_dirs, list):
        for d in extra_dirs:
            if isinstance(d, str) and d.strip():
                _collect_config_files_under(d.strip(), out, seen, recursive=True)

    demo_cfg = resolve_sample_demo_config(cfg, project_dir=project_dir)
    if demo_cfg:
        _collect_config_files_under(demo_cfg, out, seen, recursive=False)

    return out


def _sibling_probe_from_ffmpeg(ffmpeg_path: str | None) -> str | None:
    if not ffmpeg_path or not os.path.isfile(ffmpeg_path):
        return None
    parent = os.path.dirname(os.path.abspath(ffmpeg_path))
    for cand_name in ("ffprobe.exe", "ffprobe"):
        cand = os.path.join(parent, cand_name)
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return None


def resolve_media_bin(tool_name: str, cfg: dict | None = None) -> str | None:
    """Resolve media CLI executables (ffmpeg / ffprobe):
    1. panel_config.json['<tool>_exe']
    2. <TOOL>_EXE environment variable
    3. System PATH (shutil.which)
    When resolving ffprobe, also checks sibling binary alongside the resolved ffmpeg executable.
    """
    name = (tool_name or "").strip().lower()
    if not name:
        return None
    cfg = cfg or {}

    cfg_exe = cfg.get(f"{name}_exe")
    if isinstance(cfg_exe, str) and cfg_exe.strip():
        cand = os.path.abspath(os.path.expanduser(cfg_exe.strip()))
        if os.path.isfile(cand):
            return cand

    if name == "ffprobe":
        cfg_ff = cfg.get("ffmpeg_exe")
        if isinstance(cfg_ff, str) and cfg_ff.strip():
            sib = _sibling_probe_from_ffmpeg(os.path.abspath(os.path.expanduser(cfg_ff.strip())))
            if sib:
                return sib

    env_exe = os.environ.get(f"{name.upper()}_EXE")
    if env_exe and env_exe.strip():
        cand = os.path.abspath(os.path.expanduser(env_exe.strip()))
        if os.path.isfile(cand):
            return cand

    if name == "ffprobe":
        env_ff = os.environ.get("FFMPEG_EXE")
        if env_ff and env_ff.strip():
            sib = _sibling_probe_from_ffmpeg(os.path.abspath(os.path.expanduser(env_ff.strip())))
            if sib:
                return sib

    which_exe = shutil.which(name) or shutil.which(f"{name}.exe")
    if which_exe:
        return os.path.abspath(which_exe)

    if name == "ffprobe":
        which_ff = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
        sib = _sibling_probe_from_ffmpeg(which_ff)
        if sib:
            return sib

    return None


def read_session_endpoints_only(json_path: str) -> dict[str, str]:
    """Read-only scan of a colab_sessions.json file, extracting only {session_name: endpoint}.
    Tokens, proxy URLs, and all other fields are strictly ignored.
    """
    if not json_path or not os.path.isfile(json_path):
        return {}
    try:
        with open(json_path, "r", encoding="utf-8-sig") as f:
            raw_obj = json.load(f)
    except Exception:
        return {}

    if not isinstance(raw_obj, dict):
        return {}

    # Support both top-level {name: {...}} and {"sessions": {name: {...}}}
    container = raw_obj.get("sessions") if isinstance(raw_obj.get("sessions"), dict) else raw_obj
    out: dict[str, str] = {}
    for k, v in container.items():
        if not isinstance(k, str) or not isinstance(v, dict):
            continue
        ep = v.get("endpoint")
        sess_name = v.get("name") if isinstance(v.get("name"), str) and v.get("name").strip() else k.strip()
        if sess_name and isinstance(ep, str) and ep.strip():
            out[sess_name] = ep.strip()
    return out


def scan_external_sessions(
    config_entries: list[str] | None,
    own_config_path: str | None = None,
) -> dict[str, str]:
    """Read-only scan of directories/files listed in panel_config.json['external_session_configs'],
    returning {endpoint: external_session_name}. Only session names and endpoints are kept.
    """
    if not config_entries or not isinstance(config_entries, list):
        return {}
    own_abs = os.path.abspath(own_config_path) if own_config_path else None
    ep_to_name: dict[str, str] = {}
    for item in config_entries:
        if not isinstance(item, str) or not item.strip():
            continue
        expanded = os.path.abspath(os.path.expanduser(item.strip()))
        target_file = (
            os.path.join(expanded, "colab_sessions.json")
            if os.path.isdir(expanded) or not expanded.lower().endswith(".json")
            else expanded
        )
        if own_abs and os.path.abspath(target_file) == own_abs:
            continue
        pairs = read_session_endpoints_only(target_file)
        for s_name, ep in pairs.items():
            if ep not in ep_to_name:
                ep_to_name[ep] = s_name
    return ep_to_name


def verify_write_request(
    *,
    method: str,
    host_header: str | None,
    origin_header: str | None,
    panel_header: str | None,
    server_scope: tuple[str, int] | None = None,
    configured_port: int | None = None,
    cfg: dict | None = None,
) -> tuple[bool, str | None, str | None]:
    """Enforce three security guards on non-GET/HEAD requests: Host, Origin, and X-Colab-Panel: 1.
    Returns (allowed, reason_code, error_message).
    """
    if method.upper() in ("GET", "HEAD"):
        return True, None, None

    cfg = cfg or {}
    host_norm = (host_header or "").strip().lower()

    # Resolve listening port
    eff_port: int | None = configured_port
    if eff_port is None and server_scope and len(server_scope) >= 2:
        srv_host = str(server_scope[0] or "").strip().lower()
        srv_port = server_scope[1]
        if srv_host not in ("", "testserver") and isinstance(srv_port, int) and srv_port > 0:
            eff_port = srv_port
    if eff_port is None:
        m = _HOST_PORT_RE.match(host_norm)
        if m:
            p_val = int(m.group(2))
            if 1 <= p_val <= 65535:
                eff_port = p_val

    allowed_hosts: set[str] = set()
    if eff_port is not None:
        allowed_hosts.add(f"127.0.0.1:{eff_port}")
        allowed_hosts.add(f"localhost:{eff_port}")

    extra_hosts_raw = cfg.get("allowed_hosts") or []
    extra_hosts: list[str] = []
    if isinstance(extra_hosts_raw, list):
        for h in extra_hosts_raw:
            if isinstance(h, str) and h.strip():
                hn = h.strip().lower()
                allowed_hosts.add(hn)
                extra_hosts.append(hn)

    if not host_norm or host_norm not in allowed_hosts:
        return (
            False,
            "invalid_host",
            f"Write request blocked: invalid Host header (received {host_header!r}; only loopback or configured allowlist is permitted)",
        )

    allowed_origins: set[str] = set()
    if eff_port is not None:
        allowed_origins.add(f"http://127.0.0.1:{eff_port}")
        allowed_origins.add(f"http://localhost:{eff_port}")
    for hn in extra_hosts:
        if "://" in hn:
            allowed_origins.add(hn)
        else:
            allowed_origins.add(f"http://{hn}")
            allowed_origins.add(f"https://{hn}")
    extra_origins_raw = cfg.get("allowed_origins") or []
    if isinstance(extra_origins_raw, list):
        for o in extra_origins_raw:
            if isinstance(o, str) and o.strip():
                allowed_origins.add(o.strip().lower().rstrip("/"))

    if origin_header is not None:
        origin_norm = origin_header.strip().lower().rstrip("/")
        if not origin_norm or origin_norm == "null" or origin_norm not in allowed_origins:
            return (
                False,
                "invalid_origin",
                f"Write request blocked: invalid Origin header (received {origin_header!r})",
            )

    if (panel_header or "").strip() != "1":
        return (
            False,
            "missing_panel_header",
            "Write request blocked: missing required header X-Colab-Panel: 1",
        )

    return True, None, None


def resolve_vertex_ai_config(cfg: dict | None = None) -> dict[str, Any]:
    """Read Vertex AI prompt-compiler configuration (pinned to us-central1-aiplatform.googleapis.com).
    Never write api_key into logs, databases, or public API responses.
    """
    cfg = cfg or {}
    vcfg = cfg.get("vertex_ai") if isinstance(cfg.get("vertex_ai"), dict) else {}
    api_key = str(
        vcfg.get("api_key")
        or cfg.get("vertex_api_key")
        or os.environ.get("VERTEX_API_KEY")
        or ""
    ).strip()
    raw_host = str(
        vcfg.get("host")
        or cfg.get("vertex_host")
        or os.environ.get("VERTEX_HOST")
        or VERTEX_DEFAULT_HOST
    ).strip()
    # Pin regional endpoint to avoid global endpoint routing 404s
    host = VERTEX_DEFAULT_HOST if (not raw_host or raw_host == "aiplatform.googleapis.com") else raw_host
    model = str(
        vcfg.get("model")
        or cfg.get("vertex_model")
        or os.environ.get("VERTEX_MODEL")
        or VERTEX_DEFAULT_TEXT_MODEL
    ).strip() or VERTEX_DEFAULT_TEXT_MODEL
    timeout_raw = vcfg.get("timeout_sec") or cfg.get("vertex_timeout_sec") or 20.0
    try:
        timeout_sec = max(2.0, min(120.0, float(timeout_raw)))
    except (TypeError, ValueError):
        timeout_sec = 20.0
    return {
        "enabled": bool(api_key),
        "api_key": api_key,
        "host": host,
        "model": model,
        "timeout_sec": timeout_sec,
    }


def resolve_studio_samples_dir(data_dir: str | os.PathLike[str], cfg: dict | None = None) -> str:
    """Resolve local studio sample cache directory (default <data_dir>/studio_samples)."""
    cfg = cfg or {}
    explicit = cfg.get("studio_samples_dir")
    if isinstance(explicit, str) and explicit.strip():
        return os.path.abspath(os.path.expanduser(explicit.strip()))
    return os.path.join(os.path.abspath(os.fspath(data_dir)), "studio_samples")
