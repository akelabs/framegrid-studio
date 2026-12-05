"""Cloud Drive sandbox integration, resumable chunked upload, checksum
verification, four-state config backfill, and startup recovery tests (0 CCU).

Runs strictly on httpx.MockTransport and isolated tmp_path directories without
relying on host data/ or external pipeline directories.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import math
import os
import re
import struct
import sys
import threading
import time
import uuid
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

APP_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = APP_DIR.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from panel.config import resolve_h3_dir  # noqa: E402
from panel.db import DB  # noqa: E402
from panel.drive import (  # noqa: E402
    DRIVE_FOLDER_MIME,
    DRIVE_SANDBOX_ROOT_PROJECTS,
    DRIVE_SANDBOX_ROOT_WORKSPACE,
    DRIVE_SHORTCUT_MIME,
    PRODUCTION_USAGE_SUBDIRS,
    DriveError,
    DriveManager,
    create_drive_router,
    detect_cloud_sync_dir,
    inspect_local_image,
    inspect_local_voice_wav,
    resolve_drive_subfolder_segments,
    validate_upload_extension,
)
from panel.tasks import TaskManager, save_json_utf8_no_bom  # noqa: E402


# ==============================================================================
# Isolated fixtures & Fake Google Drive REST v3 server (httpx.MockTransport)
# ==============================================================================


class FakeDriveServer:
    """In-memory Google Drive REST v3 & OAuth2 revoke simulator."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.nodes: dict[str, dict[str, Any]] = {}
        self.contents: dict[str, bytes] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.revoked_tokens: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.seq = 100

        # Programmable fault/latency hooks
        self.file_get_hook: Any = None  # (file_id, call_idx, node) -> dict | httpx.Response | None
        self.list_hook: Any = None  # (params, call_idx) -> httpx.Response | None
        self.upload_init_hook: Any = None  # (params, body, call_idx) -> httpx.Response | None
        self.upload_put_hook: Any = None  # (session_id, headers, body, call_idx) -> httpx.Response | None
        self.download_hook: Any = None  # (file_id, call_idx) -> httpx.Response | None
        self.create_folder_hook: Any = None  # (body, call_idx) -> httpx.Response | None
        self.revoke_status: int = 200
        self._call_counts: dict[str, int] = {}

        # Standard sandbox chain: External Drive Root -> FrameGrid-Studio -> Video-Projects / Shared-Assets
        self.add_node(
            node_id="outside_root",
            name="External Drive Root",
            mime_type=DRIVE_FOLDER_MIME,
            parents=[],
        )
        self.add_node(
            node_id=DRIVE_SANDBOX_ROOT_WORKSPACE,
            name="FrameGrid-Studio",
            mime_type=DRIVE_FOLDER_MIME,
            parents=["outside_root"],
        )
        self.add_node(
            node_id=DRIVE_SANDBOX_ROOT_PROJECTS,
            name="Video-Projects",
            mime_type=DRIVE_FOLDER_MIME,
            parents=[DRIVE_SANDBOX_ROOT_WORKSPACE],
        )
        self.add_node(
            node_id="folder_shared_assets",
            name="Shared-Assets",
            mime_type=DRIVE_FOLDER_MIME,
            parents=[DRIVE_SANDBOX_ROOT_WORKSPACE],
        )

    def _next_id(self, prefix: str = "drv") -> str:
        self.seq += 1
        return f"{prefix}_{self.seq}"

    def add_node(
        self,
        *,
        node_id: str | None = None,
        name: str,
        mime_type: str,
        parents: list[str],
        content: bytes | None = None,
        trashed: bool = False,
        drive_id: str | None = None,
        sha256: str | None = None,
        md5: str | None = None,
        size: int | None = None,
        omit_sha256: bool = False,
        omit_md5: bool = False,
    ) -> str:
        with self.lock:
            fid = node_id or self._next_id("node")
            if content is not None:
                self.contents[fid] = content
                calc_size = len(content) if size is None else size
                calc_sha256 = hashlib.sha256(content).hexdigest() if sha256 is None else sha256
                calc_md5 = hashlib.md5(content).hexdigest() if md5 is None else md5
            else:
                calc_size = size
                calc_sha256 = sha256 or ""
                calc_md5 = md5 or ""

            node: dict[str, Any] = {
                "id": fid,
                "name": name,
                "mimeType": mime_type,
                "parents": list(parents),
                "trashed": bool(trashed),
                "webViewLink": (
                    f"https://drive.google.com/drive/folders/{fid}"
                    if mime_type == DRIVE_FOLDER_MIME
                    else f"https://drive.google.com/file/d/{fid}/view"
                ),
                "modifiedTime": "2026-11-16T02:00:00Z",
            }
            if drive_id:
                node["driveId"] = drive_id
            if calc_size is not None:
                node["size"] = str(calc_size)
            if not omit_sha256 and calc_sha256:
                node["sha256Checksum"] = calc_sha256
            if not omit_md5 and calc_md5:
                node["md5Checksum"] = calc_md5
            self.nodes[fid] = node
            return fid

    def _bump(self, key: str) -> int:
        self._call_counts[key] = self._call_counts.get(key, 0) + 1
        return self._call_counts[key]

    @staticmethod
    def _parse_q(q: str) -> tuple[str | None, str | None, str | None]:
        parent_m = re.search(r"'([^']+)'\s+in\s+parents", q or "")
        mime_m = re.search(r"mimeType\s*=\s*'([^']+)'", q or "")
        name_m = re.search(r"name\s*=\s*'((?:\\.|[^'])*)'", q or "")
        name_val = name_m.group(1).replace("\\'", "'").replace("\\\\", "\\") if name_m else None
        return (
            parent_m.group(1) if parent_m else None,
            mime_m.group(1) if mime_m else None,
            name_val,
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        parsed = urlparse(url)
        path = parsed.path
        qs = parse_qs(parsed.query)
        method = request.method.upper()

        with self.lock:
            self.requests.append(
                {
                    "method": method,
                    "url": url,
                    "path": path,
                    "query": dict(qs),
                    "headers": {k.lower(): v for k, v in request.headers.items()},
                }
            )

            # Hard safety invariant: never allow DELETE requests against Drive
            assert method != "DELETE", f"Safety violation: unexpected Drive DELETE request {url}"

            # 1. OAuth2 revoke
            if parsed.netloc == "oauth2.googleapis.com" and path == "/revoke":
                body_txt = request.content.decode("utf-8", errors="replace")
                tok = parse_qs(body_txt).get("token", [""])[0]
                self.revoked_tokens.append(tok)
                return httpx.Response(
                    self.revoke_status,
                    json={} if self.revoke_status == 200 else {"error": "invalid_token"},
                )

            # 2. Resumable session PUT
            if path == "/upload/drive/v3/files" and "upload_id" in qs:
                sid = qs["upload_id"][0]
                idx = self._bump(f"put:{sid}")
                hdrs = {k.lower(): v for k, v in request.headers.items()}
                if callable(self.upload_put_hook):
                    override = self.upload_put_hook(sid, hdrs, request.content, idx)
                    if isinstance(override, httpx.Response):
                        return override

                sess = self.sessions.get(sid)
                if not sess:
                    return httpx.Response(404, json={"error": {"message": "Session not found"}})

                cr = hdrs.get("content-range", "")
                if cr.startswith("bytes */"):
                    total = int(cr.split("/", 1)[1])
                    if sess.get("probe_mode") == "no_range":
                        return httpx.Response(308)
                    if sess.get("probe_mode") == "expired":
                        return httpx.Response(410, json={"error": {"message": "Session expired"}})
                    if sess["uploaded"] == 0:
                        return httpx.Response(308)
                    return httpx.Response(308, headers={"Range": f"bytes=0-{sess['uploaded'] - 1}"})

                m = re.match(r"bytes\s+(\d+)-(\d+)/(\d+)", cr)
                if not m:
                    return httpx.Response(400, json={"error": {"message": f"Bad Content-Range: {cr}"}})
                start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if start != sess["uploaded"]:
                    return httpx.Response(
                        400,
                        json={"error": {"message": f"Expected offset {sess['uploaded']}, got {start}"}},
                    )

                sess["buf"].extend(request.content)
                sess["uploaded"] = end + 1
                sess["total"] = total
                if sess["uploaded"] < total:
                    return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})

                raw = bytes(sess["buf"])
                fid = self.add_node(
                    name=sess["name"],
                    mime_type=sess["mime_type"],
                    parents=[sess["parent_id"]],
                    content=raw,
                )
                return httpx.Response(200, json=copy.deepcopy(self.nodes[fid]))

            # 3. Resumable upload init
            if path == "/upload/drive/v3/files" and qs.get("uploadType") == ["resumable"] and method == "POST":
                idx = self._bump("upload_init")
                body = json.loads(request.content.decode("utf-8"))
                if callable(self.upload_init_hook):
                    override = self.upload_init_hook(qs, body, idx)
                    if isinstance(override, httpx.Response):
                        return override
                sid = self._next_id("sess")
                self.sessions[sid] = {
                    "name": body["name"],
                    "parent_id": body["parents"][0],
                    "mime_type": request.headers.get("x-upload-content-type", "application/octet-stream"),
                    "total": int(request.headers.get("x-upload-content-length", "0")),
                    "uploaded": 0,
                    "buf": bytearray(),
                }
                loc = f"https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id={sid}"
                return httpx.Response(200, headers={"Location": loc}, json={})

            # 4. PATCH uploadType=media (manifest in-place update)
            if path.startswith("/upload/drive/v3/files/") and method == "PATCH":
                fid = path.rsplit("/", 1)[-1]
                if fid not in self.nodes:
                    return httpx.Response(404, json={"error": {"message": "Not found"}})
                raw = request.content
                self.contents[fid] = raw
                self.nodes[fid]["size"] = str(len(raw))
                self.nodes[fid]["sha256Checksum"] = hashlib.sha256(raw).hexdigest()
                self.nodes[fid]["md5Checksum"] = hashlib.md5(raw).hexdigest()
                return httpx.Response(200, json=copy.deepcopy(self.nodes[fid]))

            # 5. files.list
            if path == "/drive/v3/files" and method == "GET":
                idx = self._bump("files_list")
                if callable(self.list_hook):
                    override = self.list_hook(qs, idx)
                    if isinstance(override, httpx.Response):
                        return override
                q = qs.get("q", [""])[0]
                page_size = int(qs.get("pageSize", ["100"])[0])
                page_token = qs.get("pageToken", ["0"])[0]
                offset = int(page_token) if str(page_token).isdigit() else 0
                parent_id, mime_filter, name_filter = self._parse_q(q)
                matched = []
                for n in self.nodes.values():
                    if parent_id and parent_id not in (n.get("parents") or []):
                        continue
                    if "trashed = false" in q and n.get("trashed"):
                        continue
                    if mime_filter and n.get("mimeType") != mime_filter:
                        continue
                    if name_filter is not None and n.get("name") != name_filter:
                        continue
                    matched.append(copy.deepcopy(n))
                matched.sort(key=lambda x: str(x["id"]))
                chunk = matched[offset : offset + page_size]
                next_tok = str(offset + page_size) if (offset + page_size) < len(matched) else None
                res: dict[str, Any] = {"files": chunk}
                if next_tok:
                    res["nextPageToken"] = next_tok
                return httpx.Response(200, json=res)

            # 6. files.create (folder)
            if path == "/drive/v3/files" and method == "POST":
                idx = self._bump("files_create")
                body = json.loads(request.content.decode("utf-8"))
                if callable(self.create_folder_hook):
                    override = self.create_folder_hook(body, idx)
                    if isinstance(override, httpx.Response):
                        return override
                fid = self.add_node(
                    name=body["name"],
                    mime_type=body.get("mimeType", DRIVE_FOLDER_MIME),
                    parents=body.get("parents") or [],
                )
                return httpx.Response(200, json=copy.deepcopy(self.nodes[fid]))

            # 7. files.get (metadata or alt=media)
            if path.startswith("/drive/v3/files/") and method == "GET":
                fid = path.rsplit("/", 1)[-1]
                if qs.get("alt") == ["media"]:
                    idx = self._bump(f"download:{fid}")
                    if callable(self.download_hook):
                        override = self.download_hook(fid, idx)
                        if isinstance(override, httpx.Response):
                            return override
                    if fid not in self.contents:
                        return httpx.Response(404, json={"error": {"message": "No content"}})
                    return httpx.Response(200, content=self.contents[fid])

                idx = self._bump(f"get:{fid}")
                node = self.nodes.get(fid)
                if callable(self.file_get_hook):
                    override = self.file_get_hook(fid, idx, copy.deepcopy(node) if node else None)
                    if isinstance(override, httpx.Response):
                        return override
                    if isinstance(override, dict):
                        return httpx.Response(200, json=override)
                if not node:
                    return httpx.Response(404, json={"error": {"message": f"File {fid} not found"}})
                return httpx.Response(200, json=copy.deepcopy(node))

            return httpx.Response(404, json={"error": {"message": f"Unhandled {method} {path}"}})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


# ==============================================================================
# Local synthetic asset builders & isolated workspace helpers
# ==============================================================================


class _FakeCredentials:
    def __init__(self, info: dict[str, Any], scopes: list[str] | None = None) -> None:
        self.token = info.get("token") or info.get("access_token")
        self.refresh_token = info.get("refresh_token")
        self.token_uri = info.get("token_uri") or "https://oauth2.googleapis.com/token"
        self.client_id = info.get("client_id")
        self.client_secret = info.get("client_secret")
        self.scopes = list(scopes or [])
        self.expiry = info.get("expiry")
        self.expired = bool(info.get("expired", False))
        self.valid = bool(info.get("valid", True))
        self.refresh_calls = 0

    def refresh(self, _request: Any) -> None:
        self.refresh_calls += 1
        self.token = f"refreshed_tok_{self.refresh_calls}"
        self.expired = False
        self.valid = True
        self.expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def to_json(self) -> str:
        return json.dumps(
            {
                "token": self.token,
                "refresh_token": self.refresh_token,
                "token_uri": self.token_uri,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "scopes": self.scopes,
                "expiry": self.expiry,
            }
        )


def _make_portrait_jpg(
    path: Path, *, size: tuple[int, int] = (720, 1280), color: tuple[int, int, int] = (60, 140, 210)
) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color)
    # Bright center block ensures non-flat contrast for precheck inspection
    for x in range(size[0] // 3, 2 * size[0] // 3):
        for y in range(size[1] // 4, 3 * size[1] // 4):
            im.putpixel((x, y), (220, 210, 190))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=92)
    raw = buf.getvalue()
    path.write_bytes(raw)
    return raw


def _make_voice_wav(
    path: Path,
    *,
    duration_sec: float = 3.0,
    sample_rate: int = 32000,
    channels: int = 2,
    sampwidth: int = 2,
) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    nframes = int(round(duration_sec * sample_rate))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(nframes):
            sample = int(10000 * math.sin(2.0 * math.pi * 440.0 * i / max(sample_rate, 1)))
            if sampwidth == 2:
                val = struct.pack("<h", sample)
            else:
                val = bytes([128])
            frames.extend(val * channels)
        wf.writeframes(bytes(frames))
    raw = buf.getvalue()
    path.write_bytes(raw)
    return raw


def _write_drive_credentials(
    data_dir: Path, *, token: str = "secret_access_tok_abc", refresh_token: str = "secret_refresh_tok_xyz"
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    save_json_utf8_no_bom(
        data_dir / "drive_client_secret.json",
        {
            "installed": {
                "client_id": "test-client-id.apps.googleusercontent.com",
                "client_secret": "GOCSPX-super-secret-client-value",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        },
    )
    exp = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    save_json_utf8_no_bom(
        data_dir / "drive_token.json",
        {
            "token": token,
            "refresh_token": refresh_token,
            "expiry": exp,
            "client_id": "test-client-id.apps.googleusercontent.com",
            "client_secret": "GOCSPX-super-secret-client-value",
        },
    )


_SYNTHETIC_PRECHECK_SCRIPT = '''"""Synthetic isolated asset precheck script for unit tests."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from PIL import Image


def run_asset_precheck(
    *,
    config_path: str,
    assets_dir: str,
    output_dir: str,
    thumb_w: int = 270,
    thumb_h: int = 480,
) -> dict:
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    a_dir = Path(assets_dir)
    o_dir = Path(output_dir)
    o_dir.mkdir(parents=True, exist_ok=True)

    images_map = ((cfg.get("input_assets") or {}).get("images") or {})
    records = []
    thumbs = []
    untouched = True

    for key, spec in images_map.items():
        if not isinstance(spec, dict):
            continue
        fname = str(spec.get("filename") or "").strip()
        if not fname:
            continue
        fpath = a_dir / fname
        if not fpath.is_file():
            raise FileNotFoundError(str(fpath))
        before_sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
        with Image.open(fpath) as im:
            im.load()
            w, h = im.size
            thumb = im.convert("RGB").resize((thumb_w, thumb_h))
            thumbs.append(thumb)
        after_sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
        if before_sha != after_sha:
            untouched = False
        records.append(
            {
                "asset_key": key,
                "filename": fname,
                "width": w,
                "height": h,
                "sha256": after_sha,
                "warnings": [],
            }
        )

    sheet_w = max(thumb_w, thumb_w * max(len(thumbs), 1))
    sheet = Image.new("RGB", (sheet_w, thumb_h), (240, 240, 240))
    for idx, t in enumerate(thumbs):
        sheet.paste(t, (idx * thumb_w, 0))
    sheet_path = o_dir / f"assets_phone_contact_sheet_{thumb_w}x{thumb_h}.jpg"
    sheet.save(sheet_path, format="JPEG", quality=88)

    report = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "checked_image_count": len(records),
        "source_assets_untouched": untouched,
        "images": records,
        "phone_contact_sheet_path": str(sheet_path),
        "report_json_path": str(o_dir / "precheck_assets_report.json"),
    }
    Path(report["report_json_path"]).write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return report
'''


def _build_isolated_workspace_layout(tmp_path: Path) -> tuple[Path, Path]:
    """Create a self-contained workspace layout with workflows/video-pipeline
    (including synthetic precheck_assets.py) and no host data/ or h3/ dependency.
    """
    ws_root = tmp_path / "workspace_clone"
    pipeline_dir = ws_root / "workflows" / "video-pipeline"
    pipeline_dir.mkdir(parents=True, exist_ok=True)
    proj_dir = ws_root / "apps" / "framegrid-studio"
    proj_dir.mkdir(parents=True, exist_ok=True)

    (pipeline_dir / "precheck_assets.py").write_text(_SYNTHETIC_PRECHECK_SCRIPT, encoding="utf-8")
    save_json_utf8_no_bom(
        pipeline_dir / "template_project_config.json",
        {
            "project_id": "sample-template",
            "title": "Sample Template",
            "canvas": {"width": 768, "height": 1344},
            "input_assets": {"images": {}, "voice_seeds": {}},
            "shots": [],
        },
    )
    return ws_root, proj_dir


def _seed_isolated_task(
    tmp_path: Path,
    *,
    task_id: str = "T-DRV-1",
    title: str = "Neon Skyline Cloud Test",
    status: str = "draft",
    drive_folder_id: str = "",
) -> tuple[DB, TaskManager, Path, Path, dict[str, Any]]:
    _ws_root, proj_dir = _build_isolated_workspace_layout(tmp_path)
    data_dir = tmp_path / "isolated_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db = DB(str(data_dir / "panel.db"))
    mgr = TaskManager(
        db,
        None,
        panel_config={},
        data_dir=data_dir,
        repo_root=proj_dir,
        runner_mode="mock",
    )

    task_dir = data_dir / "tasks" / task_id
    assets_dir = task_dir / "assets"
    (assets_dir / "voice").mkdir(parents=True, exist_ok=True)
    _make_portrait_jpg(assets_dir / "char_lead.jpg")
    _make_portrait_jpg(assets_dir / "scene_skyline.jpg", color=(40, 120, 80))
    _make_voice_wav(assets_dir / "voice" / "lead_voice.wav", duration_sec=3.0)

    cfg = {
        "project_id": "test-drive-proj",
        "title": title,
        "project_drive_folder_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
        "canvas": {"width": 768, "height": 1344},
        "input_assets": {
            "images": {
                "char_lead": {
                    "filename": "char_lead.jpg",
                    "role": "Lead character portrait",
                    "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                    "sha256": "<SHA256_PLACEHOLDER>",
                },
                "scene_skyline": {
                    "filename": "scene_skyline.jpg",
                    "role": "Skyline background scene",
                    "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                    "sha256": "<SHA256_PLACEHOLDER>",
                },
            },
            "voice_seeds": {
                "lead_voice": {
                    "filename": "lead_voice.wav",
                    "role": "Lead voice seed",
                    "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                    "sha256": "<SHA256_PLACEHOLDER>",
                }
            },
        },
        "shots": [
            {
                "shot_id": "S01",
                "frames": 124,
                "seeds": [2026110601],
                "prompt": "[English]<d>Test dialogue line.</d>",
                "first_frame": "char_lead",
                "env_ref": "scene_skyline",
            }
        ],
    }
    cfg_path = task_dir / "project_config.json"
    _, cfg_sha = save_json_utf8_no_bom(cfg_path, cfg)

    db.create_task(
        {
            "id": task_id,
            "title": title,
            "source_type": "import",
            "status": status,
            "config_path": str(cfg_path),
            "config_sha256": cfg_sha,
            "assets_dir": str(assets_dir),
            "profile": "speed",
            "shots_selection": "ALL",
            "max_minutes": 90,
            "drive_folder_id": drive_folder_id,
            "drive_folder_name": "2026-11-16_Neon_Skyline_Test" if drive_folder_id else "",
            "drive_folder_year": "2026" if drive_folder_id else "",
            "drive_folder_confirmed": 1 if drive_folder_id else 0,
        }
    )
    return db, mgr, data_dir, proj_dir, cfg


def _make_drive_mgr(
    db: DB,
    mgr: TaskManager,
    data_dir: Path,
    proj_dir: Path,
    srv: FakeDriveServer,
    *,
    chunk_size: int = 256 * 1024,
    page_size: int = 100,
    checksum_retry_delays: tuple[float, ...] = (0.0, 0.0, 0.0),
    rate_limit_base_delay_sec: float = 0.0,
    max_rate_limit_retries: int = 4,
    sleep_log: list[float] | None = None,
) -> DriveManager:
    _write_drive_credentials(data_dir)
    return DriveManager(
        db=db,
        tasks=mgr,
        data_dir=data_dir,
        project_dir=proj_dir,
        http_transport=srv.transport(),
        credentials_factory=lambda info, scopes: _FakeCredentials(info, scopes),
        sleep_fn=(lambda sec: sleep_log.append(sec)) if sleep_log is not None else (lambda _sec: None),
        chunk_size=chunk_size,
        page_size=page_size,
        checksum_retry_delays=checksum_retry_delays,
        rate_limit_base_delay_sec=rate_limit_base_delay_sec,
        max_rate_limit_retries=max_rate_limit_retries,
    )


# ==============================================================================
# 1. Sandbox security (403/422), six-folder mapping, and manifest updates
# ==============================================================================


def test_sandbox_read_vs_write_and_special_node_blocks(tmp_path: Path) -> None:
    """Browse/import allowed under FrameGrid-Studio subtree; writes limited to
    Video-Projects subtree; shortcuts, Google Docs, trashed, Shared Drive, and
    outside files are strictly blocked.
    """
    srv = FakeDriveServer()
    shared_img_bytes = _make_portrait_jpg(tmp_path / "tmp_shared.jpg")
    shared_file_id = srv.add_node(
        name="shared_ref.jpg",
        mime_type="image/jpeg",
        parents=["folder_shared_assets"],
        content=shared_img_bytes,
    )
    shortcut_id = srv.add_node(
        name="shortcut_to_project",
        mime_type=DRIVE_SHORTCUT_MIME,
        parents=[DRIVE_SANDBOX_ROOT_WORKSPACE],
    )
    gdoc_id = srv.add_node(
        name="storyboard_google_doc",
        mime_type="application/vnd.google-apps.document",
        parents=[DRIVE_SANDBOX_ROOT_WORKSPACE],
    )
    trashed_id = srv.add_node(
        name="trashed_asset.jpg",
        mime_type="image/jpeg",
        parents=[DRIVE_SANDBOX_ROOT_PROJECTS],
        content=b"trashed",
        trashed=True,
    )
    shared_drive_file_id = srv.add_node(
        name="shared_drive_asset.jpg",
        mime_type="image/jpeg",
        parents=[DRIVE_SANDBOX_ROOT_PROJECTS],
        content=b"shared-drive",
        drive_id="0AA_SHARED_DRIVE_ID",
    )
    outside_file_id = srv.add_node(
        name="outside_private.jpg",
        mime_type="image/jpeg",
        parents=["outside_root"],
        content=b"outside",
    )

    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(tmp_path)
    try:
        dm = _make_drive_mgr(db, mgr, data_dir, proj_dir, srv)

        # Browsing workspace root and Shared-Assets subfolder is allowed (read-only)
        root_browse = dm.browse_folder(DRIVE_SANDBOX_ROOT_WORKSPACE)
        assert root_browse["current_folder"]["is_readable"] is True
        assert root_browse["current_folder"]["is_writable"] is False
        by_id = {it["id"]: it for it in root_browse["items"]}
        assert by_id[shortcut_id]["is_shortcut"] is True
        assert by_id[shortcut_id]["selectable"] is False
        assert by_id[shortcut_id]["downloadable"] is False
        assert by_id[gdoc_id]["is_google_doc"] is True
        assert by_id[gdoc_id]["downloadable"] is False
        assert by_id[gdoc_id]["selectable"] is False

        shared_browse = dm.browse_folder("folder_shared_assets")
        assert shared_browse["current_folder"]["is_writable"] is False
        assert [it["id"] for it in shared_browse["items"]] == [shared_file_id]

        # Importing from Shared-Assets is allowed
        imp_res = dm.import_from_drive("T-DRV-1", file_ids=[shared_file_id], target_category="portrait")
        assert imp_res["count"] == 1

        # Writing to workspace root or Shared-Assets must return 403
        for ro_folder in (DRIVE_SANDBOX_ROOT_WORKSPACE, "folder_shared_assets"):
            with pytest.raises(DriveError) as exc_info:
                dm.assert_write_sandbox(ro_folder)
            assert exc_info.value.status_code == 403

            with pytest.raises(DriveError) as exc_conf:
                dm.confirm_project_folder("T-DRV-1", drive_folder_id=ro_folder)
            assert exc_conf.value.status_code == 403

        # Shortcuts: browse or import must return 403
        with pytest.raises(DriveError) as exc_sc_browse:
            dm.browse_folder(shortcut_id)
        assert exc_sc_browse.value.status_code == 403

        with pytest.raises(DriveError) as exc_sc_imp:
            dm.import_from_drive("T-DRV-1", file_ids=[shortcut_id], target_category="portrait")
        assert exc_sc_imp.value.status_code == 403

        # Google Docs: import must return 422
        with pytest.raises(DriveError) as exc_doc:
            dm.import_from_drive("T-DRV-1", file_ids=[gdoc_id], target_category="portrait")
        assert exc_doc.value.status_code == 422

        # Trashed / Shared Drive / Outside sandbox: all return 403
        for bad_id in (trashed_id, shared_drive_file_id, outside_file_id):
            with pytest.raises(DriveError) as exc_bad:
                dm.import_from_drive("T-DRV-1", file_ids=[bad_id], target_category="portrait")
            assert exc_bad.value.status_code == 403

            with pytest.raises(DriveError) as exc_bad_w:
                dm.assert_write_sandbox(bad_id)
            assert exc_bad_w.value.status_code == 403
    finally:
        db.close()


def test_write_sandbox_realtime_parent_check_no_cache(tmp_path: Path) -> None:
    """Every write operation queries the live parent chain; moving a folder out
    of Video-Projects immediately fails with 403 (no stale caching).
    """
    srv = FakeDriveServer()
    proj_folder_id = srv.add_node(
        name="2026-11-16_Realtime_Check",
        mime_type=DRIVE_FOLDER_MIME,
        parents=[DRIVE_SANDBOX_ROOT_PROJECTS],
    )
    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(tmp_path, drive_folder_id=proj_folder_id)
    try:
        dm = _make_drive_mgr(db, mgr, data_dir, proj_dir, srv)
        dm.sync_task_local_assets("T-DRV-1")

        # Initial check under Video-Projects succeeds
        meta = dm.assert_write_sandbox(proj_folder_id)
        assert meta["id"] == proj_folder_id

        # Simulate folder moved remotely into read-only Shared-Assets
        with srv.lock:
            srv.nodes[proj_folder_id]["parents"] = ["folder_shared_assets"]

        # Subsequent upload must immediately detect the updated parent chain and return 403
        with pytest.raises(DriveError) as exc_info:
            dm.upload_assets(task_id="T-DRV-1", scope="assets")
        assert exc_info.value.status_code == 403
    finally:
        db.close()


def test_six_folder_mapping_no_empty_dirs_and_manifest_inplace_patch(tmp_path: Path) -> None:
    """Verify six-folder path mapping, lazy folder creation (no empty dirs),
    blocked weight extensions, and in-place manifest PATCH under 00-README-Index.
    """
    # Pure subfolder mapping checks
    assert resolve_drive_subfolder_segments("raw_original") == ["01-Raw-Assets"]
    assert resolve_drive_subfolder_segments("portrait", version="v001") == ["02-Production-Assets", "v001"]
    assert resolve_drive_subfolder_segments("portrait", version="v001", production_asset_count=13) == [
        "02-Production-Assets",
        "v001",
        PRODUCTION_USAGE_SUBDIRS["portrait"],
    ]
    assert resolve_drive_subfolder_segments("scene", version="v001", group_by_usage=True) == [
        "02-Production-Assets",
        "v001",
        PRODUCTION_USAGE_SUBDIRS["scene"],
    ]
    assert resolve_drive_subfolder_segments("voice", version="v001", group_by_usage=True) == [
        "02-Production-Assets",
        "v001",
        PRODUCTION_USAGE_SUBDIRS["voice"],
    ]
    for _cat_key, _subdir in PRODUCTION_USAGE_SUBDIRS.items():
        assert _subdir and not re.search(r"[\u4e00-\u9fff]", _subdir)
    assert resolve_drive_subfolder_segments("precheck") == ["00-README-Index"]
    assert resolve_drive_subfolder_segments("shot_raw", date_str="2026-11-16", batch="batch1") == [
        "03-Generated-Clips",
        "2026-11-16_FG_batch1",
    ]
    assert resolve_drive_subfolder_segments("delivery_9x16", version="v001") == ["04-Final-Delivery", "v001"]
    assert resolve_drive_subfolder_segments("preview", version="v002") == ["04-Final-Delivery", "v002"]
    assert resolve_drive_subfolder_segments("package_zip") == ["90-Transfer-Bundles"]

    # Block model weight and temp file extensions
    for bad_name in ("lora.safetensors", "model.ckpt", "weights.pt", "cache.tmp", ".tmp_123"):
        with pytest.raises(DriveError) as exc_ext:
            validate_upload_extension(bad_name)
        assert exc_ext.value.status_code == 422

    srv = FakeDriveServer()
    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(tmp_path)
    try:
        dm = _make_drive_mgr(db, mgr, data_dir, proj_dir, srv)
        dm.sync_task_local_assets("T-DRV-1")
        assets = dm._db_list_media_assets(task_id="T-DRV-1")
        portrait = next(a for a in assets if a["category"] == "portrait")
        voice = next(a for a in assets if a["category"] == "voice")

        # 1) Unconfirmed project folder blocks upload with 409 project_folder_unconfirmed
        with pytest.raises(DriveError) as exc_unconf:
            dm.upload_assets(asset_id=portrait["asset_id"])
        assert exc_unconf.value.status_code == 409
        assert exc_unconf.value.code == "project_folder_unconfirmed"
        assert exc_unconf.value.detail["suggested_year"]

        # 2) Confirm project folder
        conf = dm.confirm_project_folder("T-DRV-1", folder_name="2026-11-16_Neon_Skyline", year="2026")
        proj_fid = conf["drive_folder_id"]

        # 3) Uploading one portrait creates only 02-Production-Assets and 00-README-Index (no empty 01/03/04/90 dirs)
        up1 = dm.upload_assets(asset_id=portrait["asset_id"])
        assert up1["ok"] is True and len(up1["uploaded"]) == 1
        proj_children_names = {
            n["name"]
            for n in srv.nodes.values()
            if proj_fid in (n.get("parents") or []) and n["mimeType"] == DRIVE_FOLDER_MIME
        }
        assert proj_children_names == {"02-Production-Assets", "00-README-Index"}

        index_fid = up1["manifest"]["index_folder_id"]
        manifest_json_fid = up1["manifest"]["files"]["panel_file_manifest.json"]
        manifest_md_fid = up1["manifest"]["files"]["panel_file_manifest.md"]

        # 4) Uploading a second file updates manifest in-place via PATCH (same file_id, no duplicates)
        up2 = dm.upload_assets(asset_id=voice["asset_id"])
        assert up2["manifest"]["files"]["panel_file_manifest.json"] == manifest_json_fid
        assert up2["manifest"]["files"]["panel_file_manifest.md"] == manifest_md_fid
        patch_reqs = [
            r
            for r in srv.requests
            if r["method"] == "PATCH" and f"/upload/drive/v3/files/{manifest_json_fid}" in r["path"]
        ]
        assert len(patch_reqs) == 1

        index_children = [
            n
            for n in srv.nodes.values()
            if index_fid in (n.get("parents") or []) and n["name"] == "panel_file_manifest.json"
        ]
        assert len(index_children) == 1
        manifest_data = json.loads(srv.contents[manifest_json_fid].decode("utf-8"))
        assert manifest_data["file_count"] == 2
        assert {f["filename"] for f in manifest_data["files"]} == {"char_lead.jpg", "lead_voice.wav"}
    finally:
        db.close()


# ==============================================================================
# 2. Full pagination (>100 items via nextPageToken)
# ==============================================================================


def test_browse_and_list_all_pages_over_100_items(tmp_path: Path) -> None:
    """Verify files.list fetches all 125 items across multiple nextPageToken pages."""
    srv = FakeDriveServer()
    big_folder = srv.add_node(
        name="Bulk_Assets_Folder",
        mime_type=DRIVE_FOLDER_MIME,
        parents=[DRIVE_SANDBOX_ROOT_WORKSPACE],
    )
    expected_ids: set[str] = set()
    for i in range(125):
        fid = srv.add_node(
            node_id=f"item_{i:03d}",
            name=f"shot_{i:03d}.jpg",
            mime_type="image/jpeg",
            parents=[big_folder],
            content=f"img-{i}".encode("utf-8"),
        )
        expected_ids.add(fid)

    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(tmp_path)
    try:
        # Use Drive max page_size=100 to force 2 pages (100 + 25)
        dm = _make_drive_mgr(db, mgr, data_dir, proj_dir, srv, page_size=100)
        res = dm.browse_folder(big_folder)
        assert res["all_pages_fetched"] is True
        assert res["total"] == 125
        assert {it["id"] for it in res["items"]} == expected_ids

        list_calls = [r for r in srv.requests if r["method"] == "GET" and r["path"] == "/drive/v3/files"]
        assert len(list_calls) >= 2
        assert any("pageToken" in c["query"] for c in list_calls)
    finally:
        db.close()


# ==============================================================================
# 3. Resumable chunked uploads, probe variants, and rate-limit backoff
# ==============================================================================


def test_chunked_upload_resume_probe_variants_and_rate_limit(tmp_path: Path) -> None:
    """Test multi-chunk upload, 308 without/with Range resume, 404/410 recreate,
    429 & 403 userRateLimitExceeded backoff, and immediate failure on normal 403.
    """
    srv = FakeDriveServer()
    proj_folder_id = srv.add_node(
        name="2026-11-16_Resume_Test",
        mime_type=DRIVE_FOLDER_MIME,
        parents=[DRIVE_SANDBOX_ROOT_PROJECTS],
    )
    sub_folder_id = srv.add_node(
        name="04-Final-Delivery",
        mime_type=DRIVE_FOLDER_MIME,
        parents=[proj_folder_id],
    )
    ver_folder_id = srv.add_node(
        name="v001",
        mime_type=DRIVE_FOLDER_MIME,
        parents=[sub_folder_id],
    )

    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(tmp_path, drive_folder_id=proj_folder_id)
    try:
        sleep_log: list[float] = []
        chunk_sz = 256 * 1024  # 256 KiB
        dm = _make_drive_mgr(
            db,
            mgr,
            data_dir,
            proj_dir,
            srv,
            chunk_size=chunk_sz,
            rate_limit_base_delay_sec=0.5,
            sleep_log=sleep_log,
        )

        # Generate a 600 KiB file (256K + 256K + 88K = 3 chunks)
        big_bytes = os.urandom(600 * 1024)
        big_path = data_dir / "tasks" / "T-DRV-1" / "outputs" / "delivery_big.mp4"
        big_path.parent.mkdir(parents=True, exist_ok=True)
        big_path.write_bytes(big_bytes)
        big_sha256 = hashlib.sha256(big_bytes).hexdigest()
        big_md5 = hashlib.md5(big_bytes).hexdigest()

        dm._db_upsert_media_asset(
            {
                "asset_id": "ast_big_1",
                "task_id": "T-DRV-1",
                "category": "delivery_9x16",
                "role_key": "final",
                "filename": "delivery_big.mp4",
                "local_path": str(big_path),
                "file_bytes": len(big_bytes),
                "local_sha256": big_sha256,
                "local_md5": big_md5,
                "mime_type": "video/mp4",
                "spec_ok": True,
                "sync_status": "local_only",
            }
        )

        # 3a) Normal 3-chunk upload encountering 429 and 403(userRateLimitExceeded) succeeds via retry
        put_attempts = {"n": 0}

        def put_rate_limit_hook(sid: str, hdrs: dict[str, str], _body: bytes, _idx: int):
            if hdrs.get("content-range", "").startswith("bytes 0-"):
                put_attempts["n"] += 1
                if put_attempts["n"] == 1:
                    return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": {"message": "Rate limit"}})
                if put_attempts["n"] == 2:
                    return httpx.Response(
                        403,
                        json={"error": {"errors": [{"reason": "userRateLimitExceeded"}], "message": "User rate limit"}},
                    )
            return None

        srv.upload_put_hook = put_rate_limit_hook
        up_res = dm.upload_assets(asset_id="ast_big_1")
        assert up_res["ok"] is True
        assert up_res["uploaded"][0]["local_sha256"] == big_sha256
        put_reqs = [r for r in srv.requests if r["method"] == "PUT" and "upload_id=" in r["url"]]
        assert len(put_reqs) >= 5
        assert len(sleep_log) >= 2

        # 3b) Plain 403 (forbidden) fails immediately with zero retries
        srv.upload_put_hook = lambda *_a: httpx.Response(
            403,
            json={"error": {"errors": [{"reason": "forbidden"}], "message": "Permission denied"}},
        )
        sleep_before = len(sleep_log)
        dm._db_upsert_media_asset(
            {
                "asset_id": "ast_forbid",
                "task_id": "T-DRV-1",
                "category": "preview",
                "filename": "forbid_test.mp4",
                "local_path": str(big_path),
                "file_bytes": len(big_bytes),
                "local_sha256": big_sha256,
                "local_md5": big_md5,
                "mime_type": "video/mp4",
                "spec_ok": True,
                "sync_status": "local_only",
            }
        )
        with pytest.raises(DriveError) as exc_forbid:
            dm.upload_assets(asset_id="ast_forbid")
        assert exc_forbid.value.status_code == 403
        assert len(sleep_log) == sleep_before

        # 3c) Three resume probe branches
        srv.upload_put_hook = None
        # Branch 1: 308 without Range header -> restart from offset 0
        sid_no_range = "sess_no_range"
        srv.sessions[sid_no_range] = {
            "name": "resume_no_range.mp4",
            "parent_id": ver_folder_id,
            "mime_type": "video/mp4",
            "total": len(big_bytes),
            "uploaded": 0,
            "buf": bytearray(),
            "probe_mode": "no_range",
        }
        dm._db_create_job(
            {
                "job_id": "dsj_no_range",
                "asset_id": "ast_forbid",
                "task_id": "T-DRV-1",
                "direction": "upload",
                "status": "paused",
                "local_path": str(big_path),
                "target_folder_id": ver_folder_id,
                "target_subfolder_path": "04-Final-Delivery/v001",
                "target_filename": "resume_no_range.mp4",
                "total_bytes": len(big_bytes),
                "uploaded_bytes": chunk_sz,
                "chunk_size": chunk_sz,
                "resumable_session_uri": f"https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id={sid_no_range}",
                "local_sha256": big_sha256,
                "local_md5": big_md5,
            }
        )
        res_nr = dm.resume_jobs(job_id="dsj_no_range")
        assert res_nr["resumed_jobs"][0]["status"] == "completed"
        put_nr = [r for r in srv.requests if f"upload_id={sid_no_range}" in r["url"] and r["method"] == "PUT"]
        assert put_nr[0]["headers"]["content-range"] == f"bytes */{len(big_bytes)}"
        assert put_nr[1]["headers"]["content-range"].startswith("bytes 0-")

        # Branch 2: 308 with Range: bytes=0-<last> -> resume at last+1
        sid_with_range = "sess_with_range"
        srv.sessions[sid_with_range] = {
            "name": "resume_with_range.mp4",
            "parent_id": ver_folder_id,
            "mime_type": "video/mp4",
            "total": len(big_bytes),
            "uploaded": chunk_sz,
            "buf": bytearray(big_bytes[:chunk_sz]),
        }
        dm._db_create_job(
            {
                "job_id": "dsj_with_range",
                "asset_id": "ast_forbid",
                "task_id": "T-DRV-1",
                "direction": "upload",
                "status": "paused",
                "local_path": str(big_path),
                "target_folder_id": ver_folder_id,
                "target_subfolder_path": "04-Final-Delivery/v001",
                "target_filename": "resume_with_range.mp4",
                "total_bytes": len(big_bytes),
                "uploaded_bytes": chunk_sz,
                "chunk_size": chunk_sz,
                "resumable_session_uri": f"https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id={sid_with_range}",
                "local_sha256": big_sha256,
                "local_md5": big_md5,
            }
        )
        res_wr = dm.resume_jobs(job_id="dsj_with_range")
        assert res_wr["resumed_jobs"][0]["status"] == "completed"
        put_wr = [r for r in srv.requests if f"upload_id={sid_with_range}" in r["url"] and r["method"] == "PUT"]
        assert put_wr[0]["headers"]["content-range"] == f"bytes */{len(big_bytes)}"
        assert put_wr[1]["headers"]["content-range"].startswith(f"bytes {chunk_sz}-")

        # Branch 3: Probe returns 404/410 -> clear session_uri, recreate session, and complete upload
        dm._db_create_job(
            {
                "job_id": "dsj_expired",
                "asset_id": "ast_forbid",
                "task_id": "T-DRV-1",
                "direction": "upload",
                "status": "paused",
                "local_path": str(big_path),
                "target_folder_id": ver_folder_id,
                "target_subfolder_path": "04-Final-Delivery/v001",
                "target_filename": "resume_expired.mp4",
                "total_bytes": len(big_bytes),
                "uploaded_bytes": chunk_sz,
                "chunk_size": chunk_sz,
                "resumable_session_uri": "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=sess_missing_410",
                "local_sha256": big_sha256,
                "local_md5": big_md5,
            }
        )
        res_exp = dm.resume_jobs(job_id="dsj_expired")
        assert res_exp["resumed_jobs"][0]["status"] == "completed"
        assert res_exp["resumed_jobs"][0]["drive_file_id"]
    finally:
        db.close()


# ==============================================================================
# 4. Checksum verification branches, 409 conflict guards, and atomic download
# ==============================================================================


def test_checksum_verification_branches_and_never_backfill_unverified(tmp_path: Path) -> None:
    """Verify delayed sha256 readback, md5 fallback, unverified skip (no backfill),
    and mismatch error handling.
    """
    srv = FakeDriveServer()
    proj_folder_id = srv.add_node(
        name="2026-11-16_Checksum_Test",
        mime_type=DRIVE_FOLDER_MIME,
        parents=[DRIVE_SANDBOX_ROOT_PROJECTS],
    )
    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(tmp_path, drive_folder_id=proj_folder_id)
    try:
        dm = _make_drive_mgr(db, mgr, data_dir, proj_dir, srv)
        dm.sync_task_local_assets("T-DRV-1")
        assets = dm._db_list_media_assets(task_id="T-DRV-1")
        a_portrait = next(a for a in assets if a["filename"] == "char_lead.jpg")
        a_scene = next(a for a in assets if a["filename"] == "scene_skyline.jpg")
        a_voice = next(a for a in assets if a["filename"] == "lead_voice.wav")

        # 4a) sha256Checksum missing on first readback, present on retry -> succeeds and backfills
        verify_calls: dict[str, int] = {}

        def delayed_sha256_hook(fid: str, _idx: int, node: dict[str, Any] | None):
            if node and node.get("name") == "char_lead.jpg":
                verify_calls[fid] = verify_calls.get(fid, 0) + 1
                if verify_calls[fid] == 1:
                    node.pop("sha256Checksum", None)
                return node
            return None

        srv.file_get_hook = delayed_sha256_hook
        res_p = dm.upload_assets(asset_id=a_portrait["asset_id"])
        assert res_p["uploaded"][0]["checksum_algo"] == "sha256"
        assert res_p["uploaded"][0]["sync_status"] == "synced"
        assert res_p["backfill"]["written"] is True
        cfg_after_p = json.loads(Path(db.get_task("T-DRV-1")["config_path"]).read_text(encoding="utf-8"))
        assert cfg_after_p["input_assets"]["images"]["char_lead"]["drive_file_id"] == res_p["uploaded"][0]["drive_file_id"]

        # 4b) sha256 always absent -> fall back to md5Checksum
        def md5_only_hook(_fid: str, _idx: int, node: dict[str, Any] | None):
            if node and node.get("name") == "scene_skyline.jpg":
                node.pop("sha256Checksum", None)
                return node
            return None

        srv.file_get_hook = md5_only_hook
        res_s = dm.upload_assets(asset_id=a_scene["asset_id"])
        assert res_s["uploaded"][0]["checksum_algo"] == "md5"
        assert res_s["uploaded"][0]["sync_status"] == "synced"

        # 4c) Both sha256 and md5 absent -> marked unverified and never backfilled into config.json
        def no_checksum_hook(_fid: str, _idx: int, node: dict[str, Any] | None):
            if node and node.get("name") == "lead_voice.wav":
                node.pop("sha256Checksum", None)
                node.pop("md5Checksum", None)
                return node
            return None

        srv.file_get_hook = no_checksum_hook
        res_v = dm.upload_assets(asset_id=a_voice["asset_id"])
        assert len(res_v["unverified"]) == 1
        assert res_v["unverified"][0]["checksum_algo"] == "unverified"
        assert res_v["unverified"][0]["sync_status"] == "unverified"
        cfg_after_v = json.loads(Path(db.get_task("T-DRV-1")["config_path"]).read_text(encoding="utf-8"))
        assert cfg_after_v["input_assets"]["voice_seeds"]["lead_voice"]["drive_file_id"] == "<DRIVE_FILE_ID_PLACEHOLDER>"

        # 4d) Remote checksum mismatch -> marked mismatch, raises 422, no backfill
        bad_img_path = data_dir / "tasks" / "T-DRV-1" / "assets" / "mismatch.jpg"
        _make_portrait_jpg(bad_img_path)
        bad_bytes = bad_img_path.read_bytes()
        dm._db_upsert_media_asset(
            {
                "asset_id": "ast_mismatch",
                "task_id": "T-DRV-1",
                "category": "portrait",
                "role_key": "extra_bad",
                "filename": "mismatch.jpg",
                "local_path": str(bad_img_path),
                "file_bytes": len(bad_bytes),
                "local_sha256": hashlib.sha256(bad_bytes).hexdigest(),
                "local_md5": hashlib.md5(bad_bytes).hexdigest(),
                "mime_type": "image/jpeg",
                "spec_ok": True,
                "sync_status": "local_only",
            }
        )

        def bad_hash_hook(_fid: str, _idx: int, node: dict[str, Any] | None):
            if node and node.get("name") == "mismatch.jpg":
                node["sha256Checksum"] = "0" * 64
                return node
            return None

        srv.file_get_hook = bad_hash_hook
        with pytest.raises(DriveError) as exc_mm:
            dm.upload_assets(asset_id="ast_mismatch")
        assert exc_mm.value.status_code == 422
        assert dm._db_get_media_asset("ast_mismatch")["sync_status"] == "mismatch"
    finally:
        db.close()


def test_remote_and_local_409_conflicts_and_atomic_download_cleanup(tmp_path: Path) -> None:
    """Same-name different-content files return 409 without overwriting on both
    upload and download; corrupted downloads clean up temp files cleanly.
    """
    srv = FakeDriveServer()
    proj_folder_id = srv.add_node(
        name="2026-11-16_Conflict_Test",
        mime_type=DRIVE_FOLDER_MIME,
        parents=[DRIVE_SANDBOX_ROOT_PROJECTS],
    )
    sub02 = srv.add_node(name="02-Production-Assets", mime_type=DRIVE_FOLDER_MIME, parents=[proj_folder_id])
    v001 = srv.add_node(name="v001", mime_type=DRIVE_FOLDER_MIME, parents=[sub02])

    remote_diff_bytes = b"REMOTE-DIFFERENT-CONTENT-123456"
    remote_conflict_fid = srv.add_node(
        name="char_lead.jpg",
        mime_type="image/jpeg",
        parents=[v001],
        content=remote_diff_bytes,
    )

    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(tmp_path, drive_folder_id=proj_folder_id)
    try:
        dm = _make_drive_mgr(db, mgr, data_dir, proj_dir, srv)
        dm.sync_task_local_assets("T-DRV-1")
        assets = dm._db_list_media_assets(task_id="T-DRV-1")
        a_portrait = next(a for a in assets if a["filename"] == "char_lead.jpg")

        # 1) Upload detects remote same-name different-content -> 409 without overwrite or duplicate
        with pytest.raises(DriveError) as exc_up_conf:
            dm.upload_assets(asset_id=a_portrait["asset_id"])
        assert exc_up_conf.value.status_code == 409
        assert exc_up_conf.value.code == "remote_name_conflict"
        d = exc_up_conf.value.detail
        assert d["local_size"] == a_portrait["file_bytes"]
        assert d["local_sha256"] == a_portrait["local_sha256"]
        assert d["remote_size"] == len(remote_diff_bytes)
        assert d["remote_sha256"] == hashlib.sha256(remote_diff_bytes).hexdigest()
        assert srv.contents[remote_conflict_fid] == remote_diff_bytes
        same_name_count = sum(
            1 for n in srv.nodes.values() if v001 in (n.get("parents") or []) and n["name"] == "char_lead.jpg"
        )
        assert same_name_count == 1

        # 2) Import detects local same-name different-content -> 409 without overwriting local file
        local_before = Path(a_portrait["local_path"]).read_bytes()
        with pytest.raises(DriveError) as exc_dl_conf:
            dm.import_from_drive("T-DRV-1", file_ids=[remote_conflict_fid], target_category="portrait")
        assert exc_dl_conf.value.status_code == 409
        assert exc_dl_conf.value.code == "local_name_conflict"
        assert Path(a_portrait["local_path"]).read_bytes() == local_before

        # 3) Corrupted download cleans up temp file and never creates target filename
        bad_dl_fid = srv.add_node(
            name="corrupted_dl.jpg",
            mime_type="image/jpeg",
            parents=["folder_shared_assets"],
            content=b"actual-bytes",
            sha256="f" * 64,
        )
        with pytest.raises(DriveError) as exc_dl_bad:
            dm.import_from_drive("T-DRV-1", file_ids=[bad_dl_fid], target_category="portrait")
        assert exc_dl_bad.value.status_code == 422
        assets_dir = Path(db.get_task("T-DRV-1")["assets_dir"])
        assert not (assets_dir / "corrupted_dl.jpg").exists()
        assert not list(assets_dir.glob(".tmp_dl_*"))
    finally:
        db.close()


# ==============================================================================
# 5. Four-state config backfill and atomic save_json_utf8_no_bom
# ==============================================================================


def test_save_json_utf8_no_bom_atomic_replace_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify save_json_utf8_no_bom writes to a same-dir temp file, swaps via
    os.replace without UTF-8 BOM, and cleans up temp files on failure.
    """
    target = tmp_path / "cfg" / "project_config.json"
    save_json_utf8_no_bom(target, {"step": "initial", "title": "Initial Config"})
    raw_init = target.read_bytes()
    assert not raw_init.startswith(b"\xef\xbb\xbf")
    assert json.loads(raw_init.decode("utf-8"))["step"] == "initial"

    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        replace_calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    _, sha = save_json_utf8_no_bom(target, {"step": "updated", "title": "Updated UTF-8 No BOM"})
    assert len(replace_calls) == 1
    tmp_src, dst = replace_calls[0]
    assert dst == target
    assert tmp_src.parent == target.parent
    assert tmp_src.name.startswith(".tmp_project_config.json_")
    assert hashlib.sha256(target.read_bytes()).hexdigest() == sha
    assert not target.read_bytes().startswith(b"\xef\xbb\xbf")
    assert not list(target.parent.glob(".tmp_*"))

    # On os.replace failure: original file stays intact and temp file is removed
    def failing_replace(_src: Any, _dst: Any) -> None:
        raise OSError("Simulated disk full or atomic replace failure")

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError):
        save_json_utf8_no_bom(target, {"step": "broken"})
    assert json.loads(target.read_text(encoding="utf-8"))["step"] == "updated"
    assert not list(target.parent.glob(".tmp_*"))


def test_backfill_four_states_skip_confirm_invalidate_and_direct_write(tmp_path: Path) -> None:
    """Verify four-state backfill: active/queued/booting/pausing skips config write;
    approved requires confirmation then invalidates approval; draft/pending/completed writes directly.
    """
    srv = FakeDriveServer()
    proj_folder_id = srv.add_node(
        name="2026-11-16_Four_State_Backfill",
        mime_type=DRIVE_FOLDER_MIME,
        parents=[DRIVE_SANDBOX_ROOT_PROJECTS],
    )
    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(
        tmp_path, task_id="T-STATE", status="draft", drive_folder_id=proj_folder_id
    )
    try:
        dm = _make_drive_mgr(db, mgr, data_dir, proj_dir, srv)
        dm.sync_task_local_assets("T-STATE")
        assets = dm._db_list_media_assets(task_id="T-STATE")
        a_portrait = next(a for a in assets if a["filename"] == "char_lead.jpg")
        a_scene = next(a for a in assets if a["filename"] == "scene_skyline.jpg")
        a_voice = next(a for a in assets if a["filename"] == "lead_voice.wav")

        cfg_path = Path(db.get_task("T-STATE")["config_path"])

        # 5a) Active state: running (tasks.status='running') -> skip config write, update media_assets only
        db.update_task("T-STATE", status="running")
        r_run = dm.upload_assets(asset_id=a_portrait["asset_id"])
        assert r_run["ok"] is True
        assert r_run["backfill"]["written"] is False
        assert r_run["backfill"]["status"] == "skipped_active"
        assert dm._db_get_media_asset(a_portrait["asset_id"])["sync_status"] == "synced"
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["project_drive_folder_id"] == "<DRIVE_FILE_ID_PLACEHOLDER>"

        # 5b) Active state: queued / pausing task_runs -> skip config write
        db.update_task("T-STATE", status="pending_approval")
        for run_id, r_status, r_phase in (("RUN-Q", "queued", "queued"), ("RUN-P", "pausing", "running_shots")):
            db.create_task_run(
                {
                    "id": run_id,
                    "task_id": "T-STATE",
                    "mode": "mock",
                    "status": r_status,
                    "phase": r_phase,
                    "session_name": "sess-1",
                }
            )
            r_active_run = mgr.backfill_drive_to_config(
                "T-STATE",
                project_drive_folder_id=proj_folder_id,
                asset_updates=[
                    {
                        "category": "portrait",
                        "role_key": "char_lead",
                        "filename": "char_lead.jpg",
                        "drive_file_id": r_run["uploaded"][0]["drive_file_id"],
                        "sha256": r_run["uploaded"][0]["local_sha256"],
                        "checksum_algo": "sha256",
                    }
                ],
            )
            assert r_active_run["written"] is False
            assert r_active_run["status"] == "skipped_active"
            db.update_task_run(run_id, status="completed", phase="completed", finished_at="2026-11-16T09:00:00+08:00")

        # 5c) Active state: booting (approved task with active power_job run_approved_tasks=True) -> skip
        cur_sha = hashlib.sha256(cfg_path.read_bytes()).hexdigest()
        db.update_task(
            "T-STATE",
            status="approved",
            config_sha256=cur_sha,
            self_check_passed=1,
            approval_json=json.dumps({"valid": True, "consumed": False, "config_sha256": cur_sha}),
        )
        db.save_power_job(
            {
                "job_id": "PJ-BOOT",
                "session_name": "gpu-boot",
                "status": "running",
                "phase": "new_machine",
                "started_at": "2026-11-16T09:00:00+08:00",
                "run_approved_tasks": True,
            }
        )
        r_boot = dm.upload_assets(asset_id=a_scene["asset_id"])
        assert r_boot["backfill"]["written"] is False
        assert r_boot["backfill"]["status"] == "skipped_active"

        # 5d) Approved (no active boot/run): do not auto-write; require confirmation then invalidate approval
        db.save_power_job(
            {
                "job_id": "PJ-BOOT",
                "session_name": "gpu-boot",
                "status": "completed",
                "phase": "done",
                "started_at": "2026-11-16T09:00:00+08:00",
                "finished_at": "2026-11-16T09:02:00+08:00",
                "run_approved_tasks": True,
            }
        )
        r_need_conf = dm.upload_assets(asset_id=a_voice["asset_id"])
        assert r_need_conf["backfill"]["written"] is False
        assert r_need_conf["backfill"]["requires_confirmation"] is True
        assert db.get_task("T-STATE")["status"] == "approved"
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["project_drive_folder_id"] == "<DRIVE_FILE_ID_PLACEHOLDER>"

        r_confirmed = dm.confirm_backfill("T-STATE", confirm_invalidate_approval=True)
        assert r_confirmed["backfill"]["written"] is True
        assert r_confirmed["backfill"]["status"] == "written_approval_invalidated"
        t_after = db.get_task("T-STATE")
        assert t_after["status"] == "pending_approval"
        approval_after = json.loads(t_after["approval_json"])
        assert approval_after["valid"] is False
        assert "backfill" in approval_after["invalid_reason"].lower()
        assert "Config modified by Drive file ID backfill" in approval_after["invalid_reason"]
        cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert cfg_after["project_drive_folder_id"] == proj_folder_id
        assert cfg_after["input_assets"]["images"]["char_lead"]["drive_file_id"] == r_run["uploaded"][0]["drive_file_id"]
        assert cfg_after["input_assets"]["voice_seeds"]["lead_voice"]["drive_file_id"] == r_need_conf["uploaded"][0]["drive_file_id"]
        assert t_after["config_sha256"] == hashlib.sha256(cfg_path.read_bytes()).hexdigest()

        # 5e) Draft / pending_approval / completed: atomic direct write and config_sha256 refresh
        for st in ("draft", "pending_approval", "completed"):
            db.update_task("T-STATE", status=st)
            new_fid = f"direct_fid_{st}"
            res_dir = mgr.backfill_drive_to_config(
                "T-STATE",
                project_drive_folder_id=proj_folder_id,
                asset_updates=[
                    {
                        "category": "portrait",
                        "role_key": "char_lead",
                        "filename": "char_lead.jpg",
                        "drive_file_id": new_fid,
                        "sha256": a_portrait["local_sha256"],
                        "checksum_algo": "sha256",
                    }
                ],
            )
            assert res_dir["written"] is True
            assert res_dir["status"] == "written"
            assert json.loads(cfg_path.read_text(encoding="utf-8"))["input_assets"]["images"]["char_lead"]["drive_file_id"] == new_fid
            assert db.get_task("T-STATE")["config_sha256"] == res_dir["config_sha256"]
    finally:
        db.close()


# ==============================================================================
# 6. OAuth thread/refresh/revoke, cloud-sync warning, local specs & precheck
# ==============================================================================


def test_oauth_thread_refresh_disconnect_and_sync_dir_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify OAuth worker thread, 120s preemptive refresh, invalid_grant reauth,
    disconnect revoke/cleanup, and cloud-sync directory warnings.
    """
    srv = FakeDriveServer()
    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(tmp_path)
    try:
        # 6a) Missing client secret -> missing_client_secret; start_auth raises 422
        dm = DriveManager(
            db=db,
            tasks=mgr,
            data_dir=data_dir,
            project_dir=proj_dir,
            http_transport=srv.transport(),
            credentials_factory=lambda info, scopes: _FakeCredentials(info, scopes),
            sleep_fn=lambda _s: None,
        )
        assert dm.get_status()["status"] == "missing_client_secret"
        with pytest.raises(DriveError) as exc_ms:
            dm.start_auth()
        assert exc_ms.value.status_code == 422

        # 6b) Secret present without token -> unauthorized; start_auth runs in worker thread & saves token without BOM
        save_json_utf8_no_bom(
            data_dir / "drive_client_secret.json",
            {
                "installed": {
                    "client_id": "cid-1",
                    "client_secret": "GOCSPX-secret-val",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            },
        )
        assert dm.get_status()["status"] == "unauthorized"

        auth_thread_ids: list[int] = []

        class _FakeFlow:
            def run_local_server(self, host: str, port: int, timeout_seconds: int):
                assert host == "127.0.0.1" and port == 0 and timeout_seconds > 0
                auth_thread_ids.append(threading.get_ident())
                return _FakeCredentials(
                    {
                        "token": "fresh_oauth_tok",
                        "refresh_token": "fresh_refresh_tok",
                        "client_secret": "GOCSPX-secret-val",
                        "expiry": (datetime.now(timezone.utc) + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                )

        dm._flow_factory = lambda _sp, _sc: _FakeFlow()
        auth_res = dm.start_auth(wait_for_thread=True)
        assert auth_res["started"] is True
        assert auth_thread_ids and auth_thread_ids[0] != threading.get_ident()
        assert dm.token_path.is_file()
        assert not dm.token_path.read_bytes().startswith(b"\xef\xbb\xbf")
        assert dm.get_status()["status"] == "connected"

        # 6c) Preemptive refresh when expiry < 120s
        refreshed_tok = dm._ensure_access_token()
        assert refreshed_tok.startswith("refreshed_tok_")
        assert json.loads(dm.token_path.read_text(encoding="utf-8"))["token"] == refreshed_tok

        # 6d) Refresh encountering invalid_grant marks reauth_required (401)
        from google.auth.exceptions import RefreshError

        class _InvalidGrantCreds(_FakeCredentials):
            def refresh(self, _req: Any) -> None:
                raise RefreshError("invalid_grant: Token has been expired or revoked.")

        dm._credentials_factory = lambda info, scopes: _InvalidGrantCreds(info, scopes)
        with pytest.raises(DriveError) as exc_reauth:
            dm._ensure_access_token(force_refresh=True)
        assert exc_reauth.value.status_code == 401
        assert exc_reauth.value.code == "reauth_required"
        assert dm.get_status()["status"] == "reauth_required"

        # 6e) Disconnect revokes refresh token and deletes local drive_token.json
        disc = dm.disconnect()
        assert disc["ok"] is True
        assert disc["revoked"] is True
        assert disc["local_token_deleted"] is True
        assert not dm.token_path.exists()
        assert srv.revoked_tokens == ["fresh_refresh_tok"]

        # 6f) Cloud-sync directory warnings (path keyword & OneDrive env var)
        onedrive_path = tmp_path / "OneDrive" / "panel_data"
        warn_kw = detect_cloud_sync_dir(onedrive_path)
        assert warn_kw["warn"] is True and "OneDrive" in str(warn_kw["provider"])

        custom_sync_root = tmp_path / "company_sync_root"
        custom_sync_root.mkdir()
        monkeypatch.setenv("OneDriveCommercial", str(custom_sync_root))
        warn_env = detect_cloud_sync_dir(custom_sync_root / "sub" / "data")
        assert warn_env["warn"] is True
    finally:
        db.close()


def test_local_specs_and_isolated_workspace_precheck_untouched(tmp_path: Path) -> None:
    """Verify 9:16 image spec check, 32k/2ch/2.5-4s voice WAV check, and 0-CCU
    precheck via isolated workflows/video-pipeline with zero mutation of source images.
    """
    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(tmp_path)
    try:
        # 1) Image specification inspection
        good_img = tmp_path / "good_9x16.jpg"
        _make_portrait_jpg(good_img, size=(720, 1280))
        res_good_img = inspect_local_image(good_img)
        assert res_good_img["spec_ok"] is True
        assert "Manual review" in res_good_img["media_meta"]["manual_check_hint"]

        bad_img = tmp_path / "bad_landscape.jpg"
        _make_portrait_jpg(bad_img, size=(1280, 720))
        res_bad_img = inspect_local_image(bad_img)
        assert res_bad_img["spec_ok"] is False
        assert res_bad_img["spec_level"] == "fail"

        # 2) Voice WAV specification inspection (2.5-4.0s, 32000Hz, 2ch, pcm_s16le)
        good_wav = tmp_path / "good_voice.wav"
        _make_voice_wav(good_wav, duration_sec=3.0, sample_rate=32000, channels=2, sampwidth=2)
        assert inspect_local_voice_wav(good_wav)["spec_ok"] is True

        bad_wav_48k = tmp_path / "bad_48k_mono_short.wav"
        _make_voice_wav(bad_wav_48k, duration_sec=1.2, sample_rate=48000, channels=1, sampwidth=2)
        res_bad_wav = inspect_local_voice_wav(bad_wav_48k)
        assert res_bad_wav["spec_ok"] is False
        assert len(res_bad_wav["spec_issues"]) >= 3

        # 3) Asset precheck resolves isolated workflows/video-pipeline/precheck_assets.py
        resolved_pipeline = Path(resolve_h3_dir({}, project_dir=str(proj_dir)))
        expected_pipeline_dir = tmp_path / "workspace_clone" / "workflows" / "video-pipeline"
        assert resolved_pipeline.resolve() == expected_pipeline_dir.resolve()
        assert not (proj_dir / "h3").exists()

        dm = DriveManager(
            db=db,
            tasks=mgr,
            data_dir=data_dir,
            project_dir=proj_dir,
            panel_config={},
        )
        assets_dir = Path(db.get_task("T-DRV-1")["assets_dir"])
        before_hashes = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in assets_dir.iterdir()
            if p.is_file()
        }
        pre_res = dm.run_precheck("T-DRV-1")
        assert pre_res["ok"] is True
        pre = pre_res["precheck"]
        assert pre["has_report"] is True
        assert pre["source_assets_untouched"] is True
        assert pre["checked_image_count"] == 2

        # Outputs land under isolated data/precheck/<task_id>/ with no UTF-8 BOM
        out_dir = data_dir / "precheck" / "T-DRV-1"
        assert (out_dir / "assets_phone_contact_sheet_270x480.jpg").is_file()
        assert (out_dir / "precheck_assets_report.json").is_file()
        assert not (out_dir / "precheck_config.json").read_bytes().startswith(b"\xef\xbb\xbf")

        # Source images remain byte-for-byte unchanged
        after_hashes = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in assets_dir.iterdir()
            if p.is_file()
        }
        assert before_hashes == after_hashes
    finally:
        db.close()


def test_rate_limit_403_ratelimitexceeded_and_404_probe_recreate(tmp_path: Path) -> None:
    """Verify backoff retry on 403 (reason=rateLimitExceeded) and session recreation on 404 probe."""
    srv = FakeDriveServer()
    proj_folder_id = srv.add_node(
        name="2026-11-16_RateLimit_404_Test",
        mime_type=DRIVE_FOLDER_MIME,
        parents=[DRIVE_SANDBOX_ROOT_PROJECTS],
    )
    sub04 = srv.add_node(name="04-Final-Delivery", mime_type=DRIVE_FOLDER_MIME, parents=[proj_folder_id])
    ver_id = srv.add_node(name="v001", mime_type=DRIVE_FOLDER_MIME, parents=[sub04])

    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(tmp_path, drive_folder_id=proj_folder_id)
    try:
        sleep_log: list[float] = []
        dm = _make_drive_mgr(
            db,
            mgr,
            data_dir,
            proj_dir,
            srv,
            chunk_size=256 * 1024,
            rate_limit_base_delay_sec=0.25,
            sleep_log=sleep_log,
        )
        big_bytes = os.urandom(300 * 1024)
        big_path = data_dir / "tasks" / "T-DRV-1" / "outputs" / "rl_404.mp4"
        big_path.parent.mkdir(parents=True, exist_ok=True)
        big_path.write_bytes(big_bytes)
        big_sha256 = hashlib.sha256(big_bytes).hexdigest()
        big_md5 = hashlib.md5(big_bytes).hexdigest()

        dm._db_upsert_media_asset(
            {
                "asset_id": "ast_rl403",
                "task_id": "T-DRV-1",
                "category": "preview",
                "filename": "rl_404.mp4",
                "local_path": str(big_path),
                "file_bytes": len(big_bytes),
                "local_sha256": big_sha256,
                "local_md5": big_md5,
                "mime_type": "video/mp4",
                "spec_ok": True,
                "sync_status": "local_only",
            }
        )

        # 1) 403 reason=rateLimitExceeded retries and succeeds
        rl_hits = {"n": 0}

        def rl_hook(_sid: str, _hdrs: dict[str, str], _body: bytes, _idx: int):
            rl_hits["n"] += 1
            if rl_hits["n"] == 1:
                return httpx.Response(
                    403,
                    json={"error": {"errors": [{"reason": "rateLimitExceeded"}], "message": "Rate limit exceeded"}},
                )
            return None

        srv.upload_put_hook = rl_hook
        res_rl = dm.upload_assets(asset_id="ast_rl403")
        assert res_rl["ok"] is True
        assert len(sleep_log) >= 1

        # 2) Probe returns 404 -> clear session_uri, recreate session, finish upload
        srv.upload_put_hook = None
        dm._db_create_job(
            {
                "job_id": "dsj_404_recreate",
                "asset_id": "ast_rl403",
                "task_id": "T-DRV-1",
                "direction": "upload",
                "status": "paused",
                "local_path": str(big_path),
                "target_folder_id": ver_id,
                "target_subfolder_path": "04-Final-Delivery/v001",
                "target_filename": "recreate_404.mp4",
                "total_bytes": len(big_bytes),
                "uploaded_bytes": 1024,
                "chunk_size": 256 * 1024,
                "resumable_session_uri": "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=missing_404_id",
                "local_sha256": big_sha256,
                "local_md5": big_md5,
            }
        )
        res_404 = dm.resume_jobs(job_id="dsj_404_recreate")
        assert res_404["resumed_jobs"][0]["status"] == "completed"
        assert res_404["resumed_jobs"][0]["drive_file_id"]
    finally:
        db.close()


def test_fastapi_e2e_restart_recovery_sse_redaction_and_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FastAPI E2E: startup recovery leaves orchestrator subprocess untouched,
    surfaces cloud-sync warning, exercises /api/assets & /api/drive/* routes,
    and redacts secrets from REST, timeline, and SSE outputs.
    """
    import socket
    import subprocess
    import uvicorn
    from panel import main as main_mod

    _ws_root, proj_dir = _build_isolated_workspace_layout(tmp_path)
    monkeypatch.setattr(main_mod, "PROJECT_DIR", str(proj_dir))

    # Place data_dir inside a OneDrive-named path to verify cloud-sync warning E2E
    data_dir = tmp_path / "OneDrive" / "panel_e2e_data"
    data_dir.mkdir(parents=True, exist_ok=True)

    sensitive_access = "SENSITIVE_ACCESS_TOKEN_111"
    sensitive_refresh = "SENSITIVE_REFRESH_TOKEN_222"
    sensitive_secret = "GOCSPX-SENSITIVE_CLIENT_SECRET_333"
    sensitive_uri = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=SENSITIVE_SESSION_URI_999"

    # Seed sensitive credential files in data_dir
    save_json_utf8_no_bom(
        data_dir / "drive_client_secret.json",
        {
            "installed": {
                "client_id": "cid-e2e",
                "client_secret": sensitive_secret,
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        },
    )
    save_json_utf8_no_bom(
        data_dir / "drive_token.json",
        {
            "token": sensitive_access,
            "refresh_token": sensitive_refresh,
            "client_secret": sensitive_secret,
            "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )

    # Seed task with in-flight jobs to verify startup recovery transitions all to paused
    db_pre = DB(str(data_dir / "panel_mock.db"))
    task_dir = data_dir / "tasks" / "T-E2E"
    assets_dir = task_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = task_dir / "project_config.json"
    _, cfg_sha = save_json_utf8_no_bom(
        cfg_path,
        {
            "project_id": "e2e-proj",
            "title": "E2E Integration Task",
            "project_drive_folder_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
            "canvas": {"width": 768, "height": 1344},
            "input_assets": {"images": {}, "voice_seeds": {}},
            "shots": [{"shot_id": "S01", "frames": 124, "seeds": [101], "prompt": "[English]<d>End to end.</d>"}],
        },
    )
    db_pre.create_task(
        {
            "id": "T-E2E",
            "title": "E2E Integration Task",
            "source_type": "import",
            "status": "draft",
            "config_path": str(cfg_path),
            "config_sha256": cfg_sha,
            "assets_dir": str(assets_dir),
            "profile": "speed",
            "shots_selection": "ALL",
            "max_minutes": 90,
        }
    )
    db_pre.create_media_asset(
        {
            "asset_id": "ast_rec_1",
            "task_id": "T-E2E",
            "category": "portrait",
            "filename": "rec_uploading.jpg",
            "local_path": str(assets_dir / "rec_uploading.jpg"),
            "file_bytes": 100,
            "sync_status": "uploading",
        }
    )
    db_pre.create_media_asset(
        {
            "asset_id": "ast_rec_2",
            "task_id": "T-E2E",
            "category": "scene",
            "filename": "rec_verifying.jpg",
            "local_path": str(assets_dir / "rec_verifying.jpg"),
            "file_bytes": 100,
            "sync_status": "verifying",
        }
    )
    db_pre.create_drive_sync_job(
        {
            "job_id": "dsj_rec_run",
            "asset_id": "ast_rec_1",
            "task_id": "T-E2E",
            "direction": "upload",
            "status": "running",
            "local_path": str(assets_dir / "rec_uploading.jpg"),
            "resumable_session_uri": sensitive_uri,
        }
    )
    db_pre.create_drive_sync_job(
        {
            "job_id": "dsj_rec_ver",
            "asset_id": "ast_rec_2",
            "task_id": "T-E2E",
            "direction": "upload",
            "status": "verifying",
            "local_path": str(assets_dir / "rec_verifying.jpg"),
            "resumable_session_uri": sensitive_uri + "_2",
        }
    )
    db_pre.close()

    # Spawn a mock orchestrator child process to verify restart recovery never kills it
    orch_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "orchestrate_g4.py"])
    srv = FakeDriveServer()

    try:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        base = f"http://127.0.0.1:{port}"
        headers = {"X-Colab-Panel": "1", "Origin": base}

        app = main_mod.create_app(
            mode="mock",
            data_dir=str(data_dir),
            seed_path=str(tmp_path / "empty_seed.json"),
            static_dir=str(APP_DIR / "panel" / "static"),
            startup_usage=False,
            port=port,
        )
        dm = app.state.panel.drive
        dm._http_transport = srv.transport()
        dm._credentials_factory = lambda info, scopes: _FakeCredentials(info, scopes)
        dm._sleep_fn = lambda _sec: None
        dm.checksum_retry_delays = (0.0, 0.0)

        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()

        try:
            for _ in range(100):
                try:
                    if httpx.get(base + "/api/health", timeout=1).status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.05)

            # 1) Startup recovery pauses in-flight jobs/assets while leaving orchestrator alive
            assert orch_proc.poll() is None
            j1 = app.state.panel.db.get_drive_sync_job_public("dsj_rec_run")
            j2 = app.state.panel.db.get_drive_sync_job_public("dsj_rec_ver")
            assert j1["status"] == "paused" and j1["has_resumable_session"] is True
            assert "resumable_session_uri" not in j1
            assert j2["status"] == "paused"
            assert app.state.panel.db.get_media_asset("ast_rec_1")["sync_status"] == "paused"
            assert app.state.panel.db.get_media_asset("ast_rec_2")["sync_status"] == "paused"

            # 2) Verify /assets page route and cloud-sync directory warning
            r_page = httpx.get(base + "/assets", timeout=5)
            assert r_page.status_code == 200 and "Assets & Cloud Storage" in r_page.text

            r_st = httpx.get(base + "/api/drive/status", timeout=5)
            assert r_st.status_code == 200
            st_json = r_st.json()
            assert st_json["status"] == "connected"
            assert st_json["data_dir_sync_warning"]["warn"] is True
            assert httpx.get(base + "/api/env", timeout=5).json()["data_dir_sync_warning"]["warn"] is True

            # 3) Write guard: missing X-Colab-Panel header returns 403
            r_no_hdr = httpx.post(base + "/api/drive/upload", json={"task_id": "T-E2E"}, timeout=5)
            assert r_no_hdr.status_code == 403

            # 4) Upload local portrait (with raw_original copy) and preview image
            img_buf = tmp_path / "e2e_portrait.jpg"
            img_raw = _make_portrait_jpg(img_buf)
            r_up_local = httpx.post(
                base + "/api/assets/upload-local",
                data={"task_id": "T-E2E", "category": "portrait", "role_key": "lead", "keep_raw_copy": "true"},
                files={"file": ("e2e_portrait.jpg", img_raw, "image/jpeg")},
                headers=headers,
                timeout=10,
            )
            assert r_up_local.status_code == 200
            up_local_json = r_up_local.json()
            lead_aid = up_local_json["asset"]["asset_id"]
            assert up_local_json["raw_copy_asset"]["category"] == "raw_original"

            # Register portrait in project_config.json so precheck scans it
            cfg_obj = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg_obj["input_assets"]["images"]["lead"] = {
                "filename": "e2e_portrait.jpg",
                "role": "Lead portrait",
                "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                "sha256": "<SHA256_PLACEHOLDER>",
            }
            _, new_sha = save_json_utf8_no_bom(cfg_path, cfg_obj)
            app.state.panel.db.update_task("T-E2E", config_sha256=new_sha)

            r_prev = httpx.get(base + f"/api/assets/{lead_aid}/preview", timeout=5)
            assert r_prev.status_code == 200 and r_prev.content.startswith(b"\xff\xd8")

            # 5) 0-CCU precheck and contact sheet preview endpoint
            r_pre = httpx.post(base + "/api/assets/precheck", json={"task_id": "T-E2E"}, headers=headers, timeout=10)
            assert r_pre.status_code == 200
            assert r_pre.json()["precheck"]["source_assets_untouched"] is True
            r_pre_img = httpx.get(base + "/api/assets/precheck-image/T-E2E", timeout=5)
            assert r_pre_img.status_code == 200 and r_pre_img.content.startswith(b"\xff\xd8")

            # 6) Trigger 409 project_folder_unconfirmed -> confirm folder -> upload portrait
            r_409 = httpx.post(base + "/api/drive/upload", json={"asset_id": lead_aid}, headers=headers, timeout=10)
            assert r_409.status_code == 409
            assert r_409.json()["reason"] == "project_folder_unconfirmed"

            r_conf = httpx.post(
                base + "/api/drive/project-folder/confirm",
                json={"task_id": "T-E2E", "folder_name": "2026-11-16_E2E_Run", "year": "2026"},
                headers=headers,
                timeout=10,
            )
            assert r_conf.status_code == 200

            r_up = httpx.post(base + "/api/drive/upload", json={"asset_id": lead_aid}, headers=headers, timeout=10)
            assert r_up.status_code == 200
            assert len(r_up.json()["uploaded"]) == 1

            # 7) Verify redaction across /api/assets, /api/drive/status, /api/timeline, and /api/stream
            r_assets = httpx.get(base + "/api/assets?task_id=T-E2E", timeout=5)
            assert r_assets.status_code == 200
            r_tl = httpx.get(base + "/api/timeline?limit=200", timeout=5)
            assert r_tl.status_code == 200

            sse_lines: list[str] = []
            with httpx.stream("GET", base + "/api/stream", timeout=10) as stream_resp:
                for line in stream_resp.iter_lines():
                    sse_lines.append(line)
                    if line.startswith("data:"):
                        break
            sse_blob = "\n".join(sse_lines)
            assert "drive" in sse_blob and "drive_jobs" in sse_blob

            combined_outputs = "\n".join(
                [
                    r_st.text,
                    r_assets.text,
                    r_tl.text,
                    sse_blob,
                    json.dumps(app.state.panel.status_payload(), ensure_ascii=False),
                ]
            )
            for secret_tok in (
                sensitive_access,
                sensitive_refresh,
                sensitive_secret,
                sensitive_uri,
                "SENSITIVE_SESSION_URI_999",
                "resumable_session_uri",
            ):
                assert secret_tok not in combined_outputs, f"Secret leaked into output: {secret_tok}"

            # 8) Disconnect revokes token and removes local drive_token.json
            r_disc = httpx.post(base + "/api/drive/disconnect", headers=headers, timeout=5)
            assert r_disc.status_code == 200
            assert r_disc.json()["revoked"] is True
            assert r_disc.json()["local_token_deleted"] is True
            assert not (data_dir / "drive_token.json").exists()
        finally:
            server.should_exit = True
            th.join(timeout=5)
    finally:
        if orch_proc.poll() is None:
            orch_proc.kill()
            orch_proc.wait(timeout=3)


def test_drive_static_source_no_delete_move_no_bom_no_hardcoded_colors() -> None:
    """Static source audit: drive.py/main.py/db.py/tasks.py never call Drive
    delete or parent-move operations; all static assets have zero UTF-8 BOM
    and zero hardcoded color literals.
    """
    import ast

    panel_dir = APP_DIR / "panel"
    static_dir = panel_dir / "static"

    # 1) Core backend modules: zero UTF-8 BOM and AST check for Drive delete/move
    backend_files = [
        panel_dir / "drive.py",
        panel_dir / "main.py",
        panel_dir / "db.py",
        panel_dir / "tasks.py",
        panel_dir / "config.py",
        Path(__file__),
    ]
    for fp in backend_files:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"Backend file must not contain UTF-8 BOM: {fp}"

    for py_path in (panel_dir / "drive.py", panel_dir / "main.py", panel_dir / "db.py", panel_dir / "tasks.py"):
        src = py_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_path))

        docstring_nodes: set[int] = set()
        allowed_route_decorators: set[int] = set()
        for n in ast.walk(tree):
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body:
                first = n.body[0]
                if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                    docstring_nodes.add(id(first.value))
            if py_path.name == "main.py" and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in n.decorator_list:
                    if (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and isinstance(dec.func.value, ast.Name)
                        and dec.func.value.id == "app"
                        and dec.func.attr == "delete"
                        and dec.args
                        and isinstance(dec.args[0], ast.Constant)
                        and str(dec.args[0].value).startswith(("/api/tasks/", "/api/mock/"))
                    ):
                        allowed_route_decorators.add(id(dec))

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute) and node.func.attr == "delete" and id(node) not in allowed_route_decorators:
                    raise AssertionError(f"{py_path.name}:{node.lineno} forbidden .delete() call")
                for arg in list(node.args) + [kw.value for kw in node.keywords]:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.strip().upper() == "DELETE":
                        raise AssertionError(f"{py_path.name}:{node.lineno} forbidden HTTP DELETE method literal")

            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_nodes:
                val = node.value
                assert "removeParents" not in val, f"{py_path.name}:{node.lineno} forbidden removeParents"
                assert "addParents" not in val, f"{py_path.name}:{node.lineno} forbidden addParents"

            if isinstance(node, ast.Dict):
                for k_node, v_node in zip(node.keys, node.values):
                    if (
                        isinstance(k_node, ast.Constant)
                        and k_node.value == "trashed"
                        and isinstance(v_node, ast.Constant)
                        and v_node.value is True
                    ):
                        raise AssertionError(f"{py_path.name}:{node.lineno} forbidden trashed=True payload")

    # 2) Static assets: zero UTF-8 BOM, zero hardcoded colors, all 7 desktop pages link /assets
    html_pages = [
        static_dir / "assets.html",
        static_dir / "overview.html",
        static_dir / "tasks.html",
        static_dir / "task_edit.html",
        static_dir / "task_run.html",
        static_dir / "review.html",
        static_dir / "ledger.html",
    ]
    static_files = html_pages + [
        static_dir / "js" / "assets.js",
        static_dir / "js" / "common.js",
        static_dir / "js" / "task_qc.js",
        static_dir / "js" / "tasks.js",
        static_dir / "css" / "pop.css",
    ]
    for fp in static_files:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"Static file must not contain UTF-8 BOM: {fp}"

    color_re = re.compile(r"#[0-9a-fA-F]{3,8}\b|\brgba?\s*\(|\bhsla?\s*\(", re.IGNORECASE)
    for fe in (
        static_dir / "assets.html",
        static_dir / "js" / "assets.js",
        static_dir / "js" / "common.js",
        static_dir / "js" / "task_qc.js",
    ):
        txt = fe.read_text(encoding="utf-8").replace("/tasks#create", "")
        m = color_re.search(txt)
        assert m is None, f"{fe.name} contains forbidden hardcoded color literal: {m.group(0)}"

    pop_txt = (static_dir / "css" / "pop.css").read_text(encoding="utf-8")
    sec_idx = pop_txt.find("Assets & Cloud Storage")
    assert sec_idx != -1, "pop.css missing 'Assets & Cloud Storage' section marker"
    m_pop = color_re.search(pop_txt[sec_idx:])
    assert m_pop is None, f"pop.css contains hardcoded color literal after Assets & Cloud Storage section: {m_pop.group(0)}"

    for page in html_pages:
        ht = page.read_text(encoding="utf-8")
        assert 'href="/assets"' in ht, f"{page.name} missing /assets navigation link"

    for static_text_file in list(static_dir.glob("*.html")) + list((static_dir / "js").glob("*.js")):
        content = static_text_file.read_text(encoding="utf-8")
        assert not re.search(r"[\u4e00-\u9fff]", content), f"{static_text_file.name} still contains non-English CJK characters"


# ==============================================================================
# Multi-task manifest aggregation, non-blocking token refresh, network resilience
# ==============================================================================


def test_project_manifest_aggregates_multiple_tasks_same_folder(tmp_path: Path) -> None:
    """When two tasks share the same Drive project folder and each uploads an asset,
    panel_file_manifest.json aggregates verified files from both tasks without clobbering.
    """
    srv = FakeDriveServer()
    shared_proj_id = srv.add_node(
        name="2026-11-06_Neon_Skyline_Trailer",
        mime_type=DRIVE_FOLDER_MIME,
        parents=[DRIVE_SANDBOX_ROOT_PROJECTS],
    )

    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(
        tmp_path,
        task_id="T-PROJ-1",
        title="Neon Skyline Part 1",
        drive_folder_id=shared_proj_id,
    )
    try:
        # Create a second task bound to the same Drive project folder
        t2_dir = data_dir / "tasks" / "T-PROJ-2"
        t2_assets = t2_dir / "assets"
        t2_assets.mkdir(parents=True, exist_ok=True)
        _make_portrait_jpg(t2_assets / "scene_second_task.jpg", color=(90, 140, 200))
        cfg2 = {
            "project_id": "neon-skyline-part2",
            "title": "Neon Skyline Part 2",
            "project_drive_folder_id": shared_proj_id,
            "canvas": {"width": 768, "height": 1344},
            "input_assets": {
                "images": {
                    "scene_2": {
                        "filename": "scene_second_task.jpg",
                        "role": "Part 2 scene",
                        "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                        "sha256": "<SHA256_PLACEHOLDER>",
                    }
                },
                "voice_seeds": {},
            },
            "shots": [{"shot_id": "S01", "frames": 124, "seeds": [1], "prompt": "[English]<d>Ready.</d>"}],
        }
        cfg2_path = t2_dir / "project_config.json"
        _, cfg2_sha = save_json_utf8_no_bom(cfg2_path, cfg2)
        db.create_task(
            {
                "id": "T-PROJ-2",
                "title": "Neon Skyline Part 2",
                "source_type": "import",
                "status": "draft",
                "config_path": str(cfg2_path),
                "config_sha256": cfg2_sha,
                "assets_dir": str(t2_assets),
                "profile": "speed",
                "shots_selection": "ALL",
                "max_minutes": 90,
                "drive_folder_id": shared_proj_id,
                "drive_folder_name": "2026-11-06_Neon_Skyline_Trailer",
                "drive_folder_year": "2026",
                "drive_folder_confirmed": 1,
            }
        )

        dm = _make_drive_mgr(db, mgr, data_dir, proj_dir, srv)
        dm.sync_task_local_assets("T-PROJ-1")
        dm.sync_task_local_assets("T-PROJ-2")

        a1 = next(a for a in dm._db_list_media_assets(task_id="T-PROJ-1") if a["filename"] == "char_lead.jpg")
        a2 = next(a for a in dm._db_list_media_assets(task_id="T-PROJ-2") if a["filename"] == "scene_second_task.jpg")

        res1 = dm.upload_assets(asset_id=a1["asset_id"])
        assert res1["ok"] is True
        res2 = dm.upload_assets(asset_id=a2["asset_id"])
        assert res2["ok"] is True

        # Inspect remote 00-README-Index/panel_file_manifest.json and .md
        mf_json_id = res2["manifest"]["files"]["panel_file_manifest.json"]
        mf_md_id = res2["manifest"]["files"]["panel_file_manifest.md"]
        mf_obj = json.loads(srv.contents[mf_json_id].decode("utf-8"))
        mf_md = srv.contents[mf_md_id].decode("utf-8")

        assert mf_obj["project_drive_folder_id"] == shared_proj_id
        assert set(mf_obj["task_ids"]) >= {"T-PROJ-1", "T-PROJ-2"}
        assert mf_obj["file_count"] == 2
        fnames_in_manifest = {f["filename"] for f in mf_obj["files"]}
        assert fnames_in_manifest == {"char_lead.jpg", "scene_second_task.jpg"}
        assert "char_lead.jpg" in mf_md and "scene_second_task.jpg" in mf_md
    finally:
        db.close()


def test_token_refresh_does_not_block_status_or_sse_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a background thread blocks on OAuth token refresh, /api/drive/status
    and /api/stream still respond immediately without lock contention.
    """
    import socket
    import uvicorn
    from panel import main as main_mod

    _ws_root, proj_dir = _build_isolated_workspace_layout(tmp_path)
    monkeypatch.setattr(main_mod, "PROJECT_DIR", str(proj_dir))
    data_dir = tmp_path / "refresh_lock_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    _write_drive_credentials(data_dir)
    tok_p = data_dir / "drive_token.json"
    tok_obj = json.loads(tok_p.read_text(encoding="utf-8"))
    tok_obj["expiry"] = "2020-01-01T00:00:00Z"
    save_json_utf8_no_bom(tok_p, tok_obj)

    srv = FakeDriveServer()
    refresh_entered = threading.Event()
    release_refresh = threading.Event()

    class _BlockingRefreshCreds(_FakeCredentials):
        def refresh(self, request: Any) -> None:
            refresh_entered.set()
            assert release_refresh.wait(timeout=10.0), "Test did not release token refresh barrier in time"
            super().refresh(request)

    app = main_mod.create_app(
        mode="mock",
        data_dir=str(data_dir),
        seed_path=str(tmp_path / "empty_seed.json"),
        startup_usage=False,
        poll_interval=60.0,
        idle_poll_interval=60.0,
    )
    panel = app.state.panel
    panel.drive._http_transport = srv.transport()
    panel.drive._credentials_factory = lambda info, sc: _BlockingRefreshCreds(info, sc)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    uv_srv = uvicorn.Server(uv_cfg)
    th = threading.Thread(target=uv_srv.run, daemon=True)
    th.start()

    base_url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(50):
            try:
                r_ping = httpx.get(f"{base_url}/api/health", timeout=1.0)
                if r_ping.status_code == 200:
                    break
            except Exception:
                time.sleep(0.05)

        browse_out: dict[str, Any] = {}

        def _bg_browse() -> None:
            r = httpx.get(f"{base_url}/api/drive/browse", timeout=15.0)
            browse_out["status"] = r.status_code
            browse_out["body"] = r.json()

        bg_th = threading.Thread(target=_bg_browse, daemon=True)
        bg_th.start()
        assert refresh_entered.wait(timeout=5.0), "Background request did not enter creds.refresh"

        # While creds.refresh is blocked, /api/drive/status and /api/stream must return promptly
        t0 = time.perf_counter()
        r_st = httpx.get(f"{base_url}/api/drive/status", timeout=1.5)
        dt_status = time.perf_counter() - t0
        assert r_st.status_code == 200
        assert dt_status < 1.0, f"/api/drive/status took too long: {dt_status:.3f}s"

        t1 = time.perf_counter()
        first_sse_lines: list[str] = []
        with httpx.Client(timeout=1.5) as sse_client:
            with sse_client.stream("GET", f"{base_url}/api/stream") as sse_resp:
                assert sse_resp.status_code == 200
                for line in sse_resp.iter_lines():
                    first_sse_lines.append(line)
                    if line.startswith("data:"):
                        break
        dt_sse = time.perf_counter() - t1
        assert dt_sse < 1.0, f"/api/stream initial packet blocked: {dt_sse:.3f}s"
        assert any(l.startswith("data:") for l in first_sse_lines)

        # Unblock refresh and verify original browse completes
        release_refresh.set()
        bg_th.join(timeout=5.0)
        assert browse_out.get("status") == 200
    finally:
        release_refresh.set()
        uv_srv.should_exit = True
        th.join(timeout=5.0)


def test_network_error_and_5xx_pause_resumable_and_probe_before_continue(tmp_path: Path) -> None:
    """httpx transport errors map to 503; transient 5xx probes offset before
    resuming; drops or persistent 5xx mark resumable jobs paused for batch resume.
    """
    from fastapi import FastAPI

    srv = FakeDriveServer()
    proj_folder_id = srv.add_node(
        name="2026-11-16_Network_5xx_Resume",
        mime_type=DRIVE_FOLDER_MIME,
        parents=[DRIVE_SANDBOX_ROOT_PROJECTS],
    )
    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(tmp_path, drive_folder_id=proj_folder_id)
    try:
        chunk_sz = 256 * 1024
        dm = _make_drive_mgr(
            db,
            mgr,
            data_dir,
            proj_dir,
            srv,
            chunk_size=chunk_sz,
            rate_limit_base_delay_sec=0.0,
        )
        dm.max_server_error_retries = 2

        api = FastAPI()
        api.include_router(create_drive_router(dm))
        client = TestClient(api, raise_server_exceptions=True)

        # 1) Browse encountering httpx.ConnectError returns 503 network_error (not 500)
        srv.list_hook = lambda _p, _idx: (_ for _ in ()).throw(httpx.ConnectError("simulated DNS/TCP drop"))
        r_net = client.get("/api/drive/browse")
        assert r_net.status_code == 503
        assert r_net.json()["reason"] == "network_error"
        srv.list_hook = None

        # Seed two delivery files for task-level batch resume verification
        out_dir = data_dir / "tasks" / "T-DRV-1" / "outputs"
        out_dir.mkdir(parents=True, exist_ok=True)
        f1_bytes = os.urandom(chunk_sz * 2 + 4096)
        f2_bytes = os.urandom(chunk_sz + 8192)
        f1_path = out_dir / "final_delivery_9x16_1080x1920.mp4"
        f2_path = out_dir / "preview_concat.mp4"
        f1_path.write_bytes(f1_bytes)
        f2_path.write_bytes(f2_bytes)

        db.create_task_delivery(
            {
                "delivery_id": "deliv_net_resume",
                "task_id": "T-DRV-1",
                "final_9x16_mp4_path": str(f1_path),
                "final_9x16_sha256": hashlib.sha256(f1_bytes).hexdigest(),
                "preview_mp4_path": str(f2_path),
                "preview_sha256": hashlib.sha256(f2_bytes).hexdigest(),
                "bt709_verified": True,
            }
        )

        # 2) Single 503 triggers offset probe and continues; timeout on last chunk pauses job
        put_state = {"chunk2_503_fired": False, "drop_on_last_chunk": True, "probe_seen": 0}

        def put_hook(_sid: str, hdrs: dict[str, str], _body: bytes, _idx: int):
            cr = hdrs.get("content-range") or hdrs.get("Content-Range") or ""
            if cr.startswith("bytes */"):
                put_state["probe_seen"] += 1
                return None
            if cr.startswith(f"bytes {chunk_sz}-") and not put_state["chunk2_503_fired"]:
                put_state["chunk2_503_fired"] = True
                return httpx.Response(503, json={"error": {"message": "Backend transient 503"}})
            if cr.startswith(f"bytes {chunk_sz * 2}-") and put_state["drop_on_last_chunk"]:
                raise httpx.ReadTimeout("connection lost on final chunk")
            return None

        srv.upload_put_hook = put_hook
        r_up = client.post("/api/drive/upload", json={"task_id": "T-DRV-1", "scope": "deliveries"})
        assert r_up.status_code == 503
        assert put_state["chunk2_503_fired"] is True
        assert put_state["probe_seen"] >= 1, "Must send bytes */total probe on 5xx before retrying"

        jobs_after_drop = dm._db_list_jobs_public(task_id="T-DRV-1")
        by_fn = {j["target_filename"]: j for j in jobs_after_drop}
        assert by_fn["final_delivery_9x16_1080x1920.mp4"]["status"] == "paused"
        assert "Network interrupted; upload can be resumed" in by_fn["final_delivery_9x16_1080x1920.mp4"]["error_message"]
        assert by_fn["final_delivery_9x16_1080x1920.mp4"]["has_resumable_session"] is True
        assert by_fn["preview_concat.mp4"]["status"] == "pending"

        # 3) Network recovers -> task-level resume completes both paused and pending files
        put_state["drop_on_last_chunk"] = False
        srv.upload_put_hook = None
        r_res = client.post("/api/drive/jobs/resume", json={"task_id": "T-DRV-1"})
        assert r_res.status_code == 200, r_res.text
        res_data = r_res.json()
        assert res_data["ok"] is True
        completed_names = {j["target_filename"] for j in res_data["resumed_jobs"] if j["status"] == "completed"}
        assert completed_names == {"final_delivery_9x16_1080x1920.mp4", "preview_concat.mp4"}

        # 4) Persistent 5xx exhausting retries also pauses (not failed)
        f3_bytes = os.urandom(chunk_sz + 1024)
        f3_path = out_dir / "Persistent503.mp4"
        f3_path.write_bytes(f3_bytes)
        dm._db_upsert_media_asset(
            {
                "asset_id": "ast_503_persist",
                "task_id": "T-DRV-1",
                "category": "shot_raw",
                "filename": "Persistent503.mp4",
                "local_path": str(f3_path),
                "file_bytes": len(f3_bytes),
                "local_sha256": hashlib.sha256(f3_bytes).hexdigest(),
                "local_md5": hashlib.md5(f3_bytes).hexdigest(),
                "mime_type": "video/mp4",
                "spec_ok": True,
                "sync_status": "local_only",
            }
        )
        srv.upload_put_hook = lambda _sid, hdrs, _b, _i: (
            None
            if (hdrs.get("content-range") or hdrs.get("Content-Range") or "").startswith("bytes */")
            else httpx.Response(502, json={"error": {"message": "Bad Gateway"}})
        )
        r_502 = client.post("/api/drive/upload", json={"asset_id": "ast_503_persist"})
        assert r_502.status_code == 503
        j_502 = next(j for j in dm._db_list_jobs_public(task_id="T-DRV-1") if j["asset_id"] == "ast_503_persist")
        assert j_502["status"] == "paused"
        assert "Network interrupted; upload can be resumed" in j_502["error_message"]
    finally:
        db.close()


def test_partial_batch_manifest_chunk_multiple_import_name_and_recheck_hint(tmp_path: Path) -> None:
    """Combined edge-case verification:
    - Partial batch 409 still updates manifest and backfills already-uploaded files;
    - chunk_size is normalized to multiples of 256 KiB;
    - Drive import blocks illegal filenames (e.g. ':') and supports rename;
    - Backfill during pending_approval explicitly prompts to re-run self-check.
    """
    from panel.drive import DRIVE_CHUNK_MULTIPLE, normalize_drive_chunk_size

    # Chunk size normalization to 256 KiB multiples
    assert normalize_drive_chunk_size(100) == DRIVE_CHUNK_MULTIPLE
    assert normalize_drive_chunk_size(300_000) == DRIVE_CHUNK_MULTIPLE
    assert normalize_drive_chunk_size(600_000) == 2 * DRIVE_CHUNK_MULTIPLE

    srv = FakeDriveServer()
    proj_folder_id = srv.add_node(
        name="2026-11-16_Edge_Cases_Test",
        mime_type=DRIVE_FOLDER_MIME,
        parents=[DRIVE_SANDBOX_ROOT_PROJECTS],
    )
    # Pre-seed conflicting scene_skyline.jpg under 02-Production-Assets/v001 to trigger 409 on 2nd file
    sub02 = srv.add_node(name="02-Production-Assets", mime_type=DRIVE_FOLDER_MIME, parents=[proj_folder_id])
    v001 = srv.add_node(name="v001", mime_type=DRIVE_FOLDER_MIME, parents=[sub02])
    srv.add_node(
        name="scene_skyline.jpg",
        mime_type="image/jpeg",
        parents=[v001],
        content=b"different-remote-bytes-causing-409",
    )
    # Seed a file with ':' (Windows ADS risk) under Shared-Assets to test import filename validation
    good_img_bytes = _make_portrait_jpg(tmp_path / "colon_src.jpg")
    colon_file_id = srv.add_node(
        name="role:ads_stream.jpg",
        mime_type="image/jpeg",
        parents=["folder_shared_assets"],
        content=good_img_bytes,
    )

    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(
        tmp_path,
        task_id="T-BATCH-EDGE",
        status="pending_approval",
        drive_folder_id=proj_folder_id,
    )
    try:
        db.update_task("T-BATCH-EDGE", self_check_passed=True)
        dm = DriveManager(
            db=db,
            tasks=mgr,
            data_dir=data_dir,
            project_dir=proj_dir,
            panel_config={"drive_chunk_size": 500_000},
            http_transport=srv.transport(),
            credentials_factory=lambda info, scopes: _FakeCredentials(info, scopes),
            sleep_fn=lambda _s: None,
        )
        _write_drive_credentials(data_dir)
        assert dm.chunk_size == DRIVE_CHUNK_MULTIPLE
        assert dm.chunk_size % DRIVE_CHUNK_MULTIPLE == 0

        # Direct import with ':' fails with 422 and suggested_filename; explicit rename succeeds
        with pytest.raises(DriveError) as exc_colon:
            dm.import_from_drive("T-BATCH-EDGE", file_ids=[colon_file_id], target_category="portrait")
        assert exc_colon.value.status_code == 422
        assert exc_colon.value.code == "invalid_asset_filename"
        assert ":" not in exc_colon.value.detail["suggested_filename"]

        imp_ok = dm.import_from_drive(
            "T-BATCH-EDGE",
            file_ids=[colon_file_id],
            target_category="portrait",
            target_filename="role_safe_renamed.jpg",
        )
        assert imp_ok["count"] == 1
        assert (data_dir / "tasks" / "T-BATCH-EDGE" / "assets" / "role_safe_renamed.jpg").is_file()

        # Batch upload: char_lead.jpg succeeds, then scene_skyline.jpg triggers 409
        with pytest.raises(DriveError) as exc_409:
            dm.upload_assets(task_id="T-BATCH-EDGE", scope="assets")
        assert exc_409.value.status_code == 409
        assert exc_409.value.code == "remote_name_conflict"

        # Already-uploaded char_lead.jpg updates manifest, backfills config, and prompts re-run self-check
        det = exc_409.value.detail
        assert det["partial_uploaded_count"] >= 1
        assert det["partial_manifest"] is not None
        mf_fid = det["partial_manifest"]["files"]["panel_file_manifest.json"]
        mf_parsed = json.loads(srv.contents[mf_fid].decode("utf-8"))
        assert any(f["filename"] == "char_lead.jpg" for f in mf_parsed["files"])

        bf = det["partial_backfill"]
        assert bf["written"] is True
        assert bf["recheck_required"] is True
        assert "re-run self-check" in bf["message"]

        cfg_after = json.loads((data_dir / "tasks" / "T-BATCH-EDGE" / "project_config.json").read_text(encoding="utf-8"))
        assert cfg_after["project_drive_folder_id"] == proj_folder_id
        assert cfg_after["input_assets"]["images"]["char_lead"]["drive_file_id"] != "<DRIVE_FILE_ID_PLACEHOLDER>"
    finally:
        db.close()


def test_task_qc_drive_snapshot_upload_and_dedupe(tmp_path: Path) -> None:
    """/api/tasks/{id}/qc returns live Drive status, shot raw & delivery sync
    state, supports inline upload, deduplicates stale asset rows, and blocks
    external link access for unverified artifacts.
    """
    from fastapi import FastAPI
    from panel.qc import create_qc_router

    srv = FakeDriveServer()
    db, mgr, data_dir, proj_dir, _ = _seed_isolated_task(
        tmp_path,
        task_id="T-QC-DRV",
        title="Task Page Drive Upload Test",
        status="completed",
    )
    try:
        # Build S01 shot take and delivery artifacts
        task_dir = data_dir / "tasks" / "T-QC-DRV"
        shot_dir = task_dir / "outputs" / "speed_20261117-100000" / "S01_2026111701"
        shot_dir.mkdir(parents=True, exist_ok=True)
        raw_mp4 = shot_dir / "S01_2026111701_raw_768x1344.mp4"
        final_9x16 = shot_dir / "S01_2026111701_9x16_1080x1920.mp4"
        raw_mp4.write_bytes(b"fake-raw-mp4-bytes-for-qc-drive")
        final_9x16.write_bytes(b"fake-9x16-mp4-bytes")
        save_json_utf8_no_bom(
            shot_dir / "S01_2026111701_meta.json",
            {"shot_id": "S01", "seed": 12345, "frames": 107},
        )

        deliv_dir = task_dir / "outputs" / "delivery"
        deliv_dir.mkdir(parents=True, exist_ok=True)
        prev_mp4 = deliv_dir / "preview_concat.mp4"
        deliv_mp4 = deliv_dir / "final_delivery_9x16_1080x1920.mp4"
        sheet_jpg = deliv_dir / "cut_points_contact_sheet.jpg"
        prev_mp4.write_bytes(b"fake-preview-mp4")
        deliv_mp4.write_bytes(b"fake-final-delivery-mp4")
        _make_portrait_jpg(sheet_jpg)
        db.create_task_delivery(
            {
                "task_id": "T-QC-DRV",
                "preview_mp4_path": str(prev_mp4),
                "preview_sha256": hashlib.sha256(prev_mp4.read_bytes()).hexdigest(),
                "final_9x16_mp4_path": str(deliv_mp4),
                "final_9x16_sha256": hashlib.sha256(deliv_mp4.read_bytes()).hexdigest(),
                "contact_sheet_path": str(sheet_jpg),
                "bt709_verified": True,
                "shot_ids_json": ["S01"],
            }
        )

        dm = DriveManager(
            db=db,
            tasks=mgr,
            data_dir=data_dir,
            project_dir=proj_dir,
            http_transport=srv.transport(),
            credentials_factory=lambda info, scopes: _FakeCredentials(info, scopes),
            sleep_fn=lambda _s: None,
        )
        api = FastAPI()
        api.include_router(create_qc_router(db, mgr, None, lambda: {}, drive=dm))
        api.include_router(create_drive_router(dm))
        client = TestClient(api, raise_server_exceptions=True)

        # 1. Unauthorized state: drive_status.connected is False; shot and delivery assets are indexed
        qc_unauth = client.get("/api/tasks/T-QC-DRV/qc").json()
        assert qc_unauth["drive_status"]["connected"] is False
        assert qc_unauth["drive_status"]["status"] == "missing_client_secret"
        take_u = qc_unauth["shots"][0]["takes"][0]
        assert take_u["drive"]["asset_id"]
        assert take_u["drive"]["sync_status"] == "local_only"

        # 2. Add credentials and insert a duplicate media_assets row to verify dedupe & priority
        _write_drive_credentials(data_dir)
        dup_aid = f"ast_dup_{uuid.uuid4().hex[:8]}"
        db.create_media_asset(
            {
                "asset_id": dup_aid,
                "task_id": "T-QC-DRV",
                "category": "shot_raw",
                "role_key": "S01",
                "filename": raw_mp4.name,
                "local_path": str(raw_mp4.resolve()),
                "file_bytes": raw_mp4.stat().st_size,
                "local_sha256": hashlib.sha256(raw_mp4.read_bytes()).hexdigest(),
                "local_md5": hashlib.md5(raw_mp4.read_bytes()).hexdigest(),
                "sync_status": "local_only",
            }
        )
        qc_conn = client.get("/api/tasks/T-QC-DRV/qc").json()
        assert qc_conn["drive_status"]["connected"] is True
        shot_aid = qc_conn["shots"][0]["takes"][0]["drive"]["asset_id"]
        assert qc_conn["delivery"]["drive"]["total_files"] == 3
        assert qc_conn["delivery"]["drive"]["synced_files"] == 0

        # 3. Uploading single shot first triggers 409 folder confirm; confirming then uploads cleanly
        r_409 = client.post("/api/drive/upload", json={"asset_id": shot_aid, "task_id": "T-QC-DRV"})
        assert r_409.status_code == 409
        assert r_409.json()["reason"] == "project_folder_unconfirmed"

        r_conf = client.post(
            "/api/drive/project-folder/confirm",
            json={"task_id": "T-QC-DRV", "folder_name": "2026-11-17_Task_Direct_Upload", "year": "2026"},
        )
        assert r_conf.status_code == 200

        r_up_shot = client.post("/api/drive/upload", json={"asset_id": shot_aid, "task_id": "T-QC-DRV"})
        assert r_up_shot.status_code == 200
        assert len(r_up_shot.json()["uploaded"]) == 1

        qc_after_shot = client.get("/api/tasks/T-QC-DRV/qc").json()
        take_d = qc_after_shot["shots"][0]["takes"][0]["drive"]
        assert take_d["sync_status"] == "synced"
        assert take_d["can_open_drive"] is True
        assert take_d["drive_web_url"].startswith("https://drive.google.com/")

        # 4. Uploading deliveries marks all delivery artifacts verified and linkable
        r_up_deliv = client.post("/api/drive/upload", json={"task_id": "T-QC-DRV", "scope": "deliveries"})
        assert r_up_deliv.status_code == 200
        qc_after_deliv = client.get("/api/tasks/T-QC-DRV/qc").json()
        del_d = qc_after_deliv["delivery"]["drive"]
        assert del_d["total_files"] == 3
        assert del_d["synced_files"] == 3
        assert del_d["can_open_drive"] is True
        assert del_d["drive_web_url"].startswith("https://drive.google.com/")

        # 5. Marking a delivery artifact unverified blocks opening the external Drive link
        first_deliv_aid = del_d["files"][0]["asset_id"]
        db.update_media_asset(first_deliv_aid, sync_status="unverified", checksum_algo="unverified")
        qc_unverified = client.get("/api/tasks/T-QC-DRV/qc").json()
        assert qc_unverified["delivery"]["drive"]["can_open_drive"] is False
        assert qc_unverified["delivery"]["drive"]["drive_web_url"] == ""
    finally:
        db.close()
