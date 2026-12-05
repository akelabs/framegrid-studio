"""FrameGrid Studio Engine tests: global subject shelf, dual-track @ prompt compiler,
GPU image generation batches, 0-CCU media utilities, and 2D node canvas (0 CCU).

Strictly isolated under tmp_path with mock transports; zero hardcoded personal paths or secrets.
"""

from __future__ import annotations

import ast
import copy
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

APP_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = APP_DIR.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from panel.config import (  # noqa: E402
    DEFAULT_VERSION,
    STUDIO_WORKSPACE_TASK_ID,
    resolve_h3_dir,
    resolve_media_bin,
    resolve_vertex_ai_config,
)
from panel.db import DB  # noqa: E402
from panel.drive import DRIVE_FOLDER_MIME, DRIVE_SANDBOX_ROOT_WORKSPACE, DRIVE_SANDBOX_ROOT_PROJECTS  # noqa: E402
from panel.main import create_app  # noqa: E402
from panel.studio import _render_pop_placeholder_png, sanitize_h3_image_prompt  # noqa: E402
from panel.tasks import TaskError, TaskManager, compute_sha256_bytes, estimate_task_resources, save_json_utf8_no_bom, write_dialogue_to_prompt  # noqa: E402
from tests.test_power import BASE_URL, FakeColabHarness, PANEL_HEADERS, _write_cfg  # noqa: E402
from tests.test_tasks import _prepare_valid_cfg  # noqa: E402
from tests.test_drive import FakeDriveServer, _FakeCredentials, _make_portrait_jpg, _write_drive_credentials  # noqa: E402


_STUB_PRECHECK_PY = '''"""Self-contained precheck_assets stub with feathered local paste-back for standalone tests."""
from pathlib import Path
import numpy as np
from PIL import Image


def paste_back_local_edit(orig_path, edited_path, output_path, bbox, feather_radius=12):
    orig = np.asarray(Image.open(orig_path).convert("RGB"), dtype=np.float32)
    edited = np.asarray(Image.open(edited_path).convert("RGB"), dtype=np.float32)
    h, w, _ = orig.shape
    x1, y1, x2, y2 = [int(v) for v in bbox]
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    out = orig.copy()
    mask = np.zeros((h, w), dtype=np.float32)
    mask[y1:y2, x1:x2] = 1.0
    if feather_radius and feather_radius > 0:
        fr = int(feather_radius)
        ys = np.arange(y1, y2)[:, None]
        xs = np.arange(x1, x2)[None, :]
        dist = np.minimum(np.minimum(ys - y1, (y2 - 1) - ys), np.minimum(xs - x1, (x2 - 1) - xs))
        alpha = np.clip((dist + 1.0) / float(max(1, fr)), 0.0, 1.0)
        mask[y1:y2, x1:x2] = alpha
    out = orig * (1.0 - mask[..., None]) + edited * mask[..., None]
    out_u8 = np.clip(np.rint(out), 0, 255).astype(np.uint8)
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(out_u8).save(output_path, format="PNG")
    outside = mask == 0.0
    max_diff = int(np.max(np.abs(out_u8[outside].astype(int) - orig.astype(int)[outside]))) if np.any(outside) else 0
    return {"outside_max_abs_diff": max_diff, "bbox": [x1, y1, x2, y2], "feather_radius": int(feather_radius)}
'''


def _ensure_stub_h3_dir(target_dir: Path) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    if not (target_dir / "g4_bootstrap_and_comfy.py").is_file():
        (target_dir / "g4_bootstrap_and_comfy.py").write_text(
            "import sys\nprint('verify-config ok', sys.argv)\n",
            encoding="utf-8",
        )
    if not (target_dir / "run_video_pipeline.py").is_file():
        (target_dir / "run_video_pipeline.py").write_text(
            "import sys\nprint('dry-run ok', sys.argv)\n",
            encoding="utf-8",
        )
    if not (target_dir / "precheck_assets.py").is_file():
        (target_dir / "precheck_assets.py").write_text(_STUB_PRECHECK_PY, encoding="utf-8")
    return target_dir


def _build_studio_app(
    tmp_path: Path,
    *,
    mode: str = "mock",
    harness: FakeColabHarness | None = None,
    extra_cfg: dict[str, Any] | None = None,
):
    data_dir = tmp_path / "data"
    static_dir = APP_DIR / "panel" / "static"
    eff_h3 = _ensure_stub_h3_dir(harness.h3_dir if harness is not None else (tmp_path / "stub_h3"))
    cfg: dict[str, Any] = {
        "h3_dir": str(eff_h3),
        "host_alias": "TestStudioHost",
        "dev_overrides": True,
        "post_stop_usage_wait_sec": 0.04,
        "stop_verify_interval_sec": 0.02,
    }
    if harness is not None:
        cfg["colab_exe"] = str(harness.colab_exe)
    if extra_cfg:
        cfg.update(extra_cfg)
    _write_cfg(data_dir, cfg)
    adapter = harness.make_adapter(tmp_path) if harness is not None else None
    app = create_app(
        mode=mode,
        adapter=adapter,
        data_dir=str(data_dir),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(static_dir),
        startup_usage=False,
    )
    return app, data_dir


def _png_bytes(width: int = 720, height: int = 1280, color: tuple[int, int, int] = (242, 242, 240)) -> bytes:
    im = Image.new("RGB", (width, height), color)
    for x in range(width // 4, 3 * width // 4):
        for y in range(height // 4, 3 * height // 4):
            im.putpixel((x, y), (68, 118, 168))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _create_approved_video_task(
    mgr: TaskManager,
    work_dir: Path,
    *,
    title: str = "Studio Linked Video Task",
    max_minutes: int = 90,
    ccu_cap: float = 6.0,
) -> tuple[dict[str, Any], Path]:
    cfg, asset_dir = _prepare_valid_cfg(work_dir)
    shots = copy.deepcopy((cfg.get("shots") or [])[:2])
    for idx, shot in enumerate(shots):
        shot["frames"] = 124
        shot["seeds"] = [2026120500 + idx + 1]
        shot["prompt"] = write_dialogue_to_prompt(shot.get("prompt", ""), f"Shot {idx + 1} ready.")
    cfg["shots"] = shots

    task = mgr.create_task(
        {
            "source_type": "import",
            "config_json": cfg,
            "assets_source_dir": str(asset_dir),
            "title": title,
            "profile": "speed",
            "shots_selection": "ALL",
            "max_minutes": max_minutes,
        }
    )["task"]
    cfg_path = Path(task["config_path"])
    orig_runner = mgr._run_subprocess_text
    try:
        mgr._run_subprocess_text = lambda *_a, **_kw: (0, "OK")  # type: ignore[method-assign]
        sc = mgr.run_self_check(task["id"])
        assert sc["self_check"]["passed"] is True
    finally:
        mgr._run_subprocess_text = orig_runner  # type: ignore[method-assign]
    mgr.approve_task(task["id"], {"ccu_cap": ccu_cap, "confirmed_over_30": False})
    return mgr.get_task_detail(task["id"])["task"], cfg_path


# ==============================================================================
# 0. Version, Static Security Guards, Vertex Endpoint Lock & 3-Layer Write Guards
# ==============================================================================


def test_studio_version_and_static_security_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert DEFAULT_VERSION == "0.7.0"

    # Vertex AI default endpoint is pinned to us-central1-aiplatform.googleapis.com; enabled=False without key
    monkeypatch.delenv("VERTEX_AI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_API_KEY", raising=False)
    monkeypatch.delenv("VERTEX_API_KEY", raising=False)
    v_empty = resolve_vertex_ai_config({})
    assert v_empty["host"] == "us-central1-aiplatform.googleapis.com"
    assert v_empty["enabled"] is False
    assert v_empty["api_key"] == ""

    v_custom = resolve_vertex_ai_config({"vertex_api_key": "dummy-test-key-not-real"})
    assert v_custom["enabled"] is True
    assert v_custom["host"] == "us-central1-aiplatform.googleapis.com"

    # Verify studio.py and this test file have zero UTF-8 BOM, zero hardcoded user paths, and zero Drive delete/move primitives
    studio_py = APP_DIR / "panel" / "studio.py"
    win_users_bs = "C:" + "\\Users\\"
    win_users_sl = "C:" + "/Users/"
    rem_parents = "remove" + "Parents"
    add_parents = "add" + "Parents"
    for target_file in (studio_py, Path(__file__)):
        raw = target_file.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"File must not contain UTF-8 BOM: {target_file}"
        src = raw.decode("utf-8")
        for forbidden_lit in (win_users_bs, win_users_sl, rem_parents, add_parents):
            assert forbidden_lit not in src, f"{target_file.name} contains forbidden literal: {forbidden_lit}"

    tree = ast.parse(studio_py.read_text(encoding="utf-8"), filename=str(studio_py))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr != "delete", f"studio.py:{node.lineno} must not call .delete()"

    # Verify Studio write routes enforce Host + Origin + X-Colab-Panel: 1 middleware
    app, _ = _build_studio_app(tmp_path)
    with TestClient(app, base_url=BASE_URL) as c:
        assert c.get("/api/health").json()["version"] == "0.7.0"
        r_no_hdr = c.post("/api/studio/subjects/seed-demo", json={})
        assert r_no_hdr.status_code == 403
        r_bad_origin = c.post(
            "/api/studio/subjects/seed-demo",
            json={},
            headers={"Origin": "https://evil.example", "X-Colab-Panel": "1"},
        )
        assert r_bad_origin.status_code == 403


# ==============================================================================
# 1. Warm Takeover Adaptive Remaining-Time Convergence vs Insufficient 422
# ==============================================================================


def test_studio_takeover_adaptive_remaining_time_and_insufficient_422(tmp_path: Path) -> None:
    harness = FakeColabHarness(tmp_path, balance=260.0)
    app, _ = _build_studio_app(tmp_path, mode="real", harness=harness)

    captured_cmds: list[list[str]] = []

    class _AdaptiveTakeoverProc:
        def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
            self.pid = 81001 + len(captured_cmds)
            captured_cmds.append(list(cmd))
            sess = cmd[cmd.index("--reuse-session") + 1]
            cfg_p = Path(cmd[cmd.index("--config") + 1])
            cfg_obj = json.loads(cfg_p.read_text(encoding="utf-8"))
            shots = cfg_obj.get("shots") or []
            lines = [f"[ORCH] Reusing session {sess}\n"]
            for s in shots:
                lines.append(f"[ORCH] QC [{s['shot_id']}_s1001]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n")
            lines.append(
                'TAKEOVER_USAGE {"pre_balance": 260.0, "post_balance": 259.4, "delta_est": 0.60, '
                f'"session_name": "{sess}", "batch_name": "{cfg_obj.get("project_id", "b")}"}}\n'
            )
            self.stdout = iter(lines)

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        panel.tasks._popen_factory = _AdaptiveTakeoverProc
        panel.tasks._runner_mode = "real"

        # Boot a watchdog-guarded G4 with 25 min remaining (smaller than task's 90 min default, well above 2-shot estimate)
        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-hot-25m",
                "watchdog": True,
                "max_minutes": 25,
                "bootstrap_mode": "none",
                "run_approved_tasks": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200

        # Approved task with max_minutes=90 runs cleanly: auto-clamps eff_max_min <= 25 min without invalidating approval
        t_default, _ = _create_approved_video_task(panel.tasks, tmp_path / "t_def90", title="Default 90m Warm Takeover", max_minutes=90)
        res_run = panel.tasks.start_run(t_default["id"], wait=True)
        assert res_run["task"]["status"] == "completed"
        run_row = panel.db.list_task_runs(t_default["id"])[0]
        assert run_row["is_takeover"] == 1
        assert float(run_row["max_minutes"]) <= 25.0

        # Reduce remaining deadline to 4 min (below min required threshold) -> 422 with required_minutes
        from datetime import datetime, timedelta
        from panel.db import TZ

        short_dl = (datetime.now(TZ) + timedelta(minutes=4.0)).isoformat(timespec="milliseconds")
        panel.db.conn.execute("UPDATE managed_sessions SET deadline_at=? WHERE session_name=?", (short_dl, "g4-hot-25m"))
        panel.db.conn.commit()

        t_short_fail, cfg_short_p = _create_approved_video_task(
            panel.tasks, tmp_path / "t_short_rem", title="4m Insufficient Margin Block", max_minutes=120
        )
        est_tk = estimate_task_resources(json.loads(cfg_short_p.read_text(encoding="utf-8")), "speed", "ALL", takeover=True)
        exp_req = max(8.0, round(float(est_tk["est_minutes"]) * 1.2 + 3.0, 1))

        r_fail = c.post(f"/api/tasks/{t_short_fail['id']}/run", json={"wait": True}, headers=PANEL_HEADERS)
        assert r_fail.status_code == 422
        err_body = r_fail.json()
        assert err_body["reason"] == "takeover_insufficient_remaining_time"
        assert err_body["detail"]["required_minutes"] == pytest.approx(exp_req, abs=0.2)
        # Approval token remains valid and unconsumed when blocked by remaining time
        still_det = panel.tasks.get_task_detail(t_short_fail["id"])
        assert still_det["task"]["approval"]["valid"] is True
        assert still_det["task"]["approval"]["consumed"] is False


# ==============================================================================
# 2. Idempotent SQLite Migrations & media_assets Empty task_id Filtering
# ==============================================================================


def test_studio_db_list_media_assets_empty_string_and_idempotent_migrations(tmp_path: Path) -> None:
    import sqlite3

    # 0) Simulate legacy v0.6.2 media_assets table missing Studio columns -> zero-error migration
    legacy_db_file = tmp_path / "legacy_v062.db"
    raw_conn = sqlite3.connect(str(legacy_db_file))
    raw_conn.execute(
        """CREATE TABLE media_assets (
            asset_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT '',
            filename TEXT NOT NULL DEFAULT '',
            sync_status TEXT NOT NULL DEFAULT 'local_only',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )"""
    )
    raw_conn.commit()
    raw_conn.close()
    upgraded_db = DB(str(legacy_db_file))
    try:
        up_cols = {r[1] for r in upgraded_db.conn.execute("PRAGMA table_info(media_assets)").fetchall()}
        assert "version_group_id" in up_cols and "short_alias" in up_cols
    finally:
        upgraded_db.close()

    db_file = tmp_path / "mig_test.db"
    db1 = DB(str(db_file))
    db1.create_media_asset(
        {
            "asset_id": "ast_task_a",
            "task_id": "T-A",
            "category": "portrait",
            "filename": "a.png",
            "short_alias": "CharacterA",
            "version_group_id": "vg_a",
            "version_num": 1,
        }
    )
    db1.create_media_asset(
        {
            "asset_id": "ast_global_empty",
            "task_id": "",
            "category": "portrait",
            "filename": "global.png",
            "short_alias": "EmptyTaskAsset",
            "version_group_id": "vg_g",
            "version_num": 1,
        }
    )

    # task_id="" must match only empty-string rows; task_id=None returns all
    only_empty = db1.list_media_assets(task_id="")
    assert [r["asset_id"] for r in only_empty] == ["ast_global_empty"]
    all_assets = db1.list_media_assets(task_id=None)
    assert {r["asset_id"] for r in all_assets} == {"ast_task_a", "ast_global_empty"}
    db1.close()

    # Re-opening DB verifies idempotent ALTER TABLE / CREATE TABLE IF NOT EXISTS
    db2 = DB(str(db_file))
    try:
        cols_ma = {r[1] for r in db2.conn.execute("PRAGMA table_info(media_assets)").fetchall()}
        assert {
            "short_alias",
            "asset_usage_role",
            "version_group_id",
            "version_num",
            "is_starred",
            "parent_asset_ids_json",
            "gen_meta_json",
        } <= cols_ma
        cols_ms = {r[1] for r in db2.conn.execute("PRAGMA table_info(managed_sessions)").fetchall()}
        assert "bootstrap_mode" in cols_ms
        tables = {r[0] for r in db2.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"subjects", "image_batches", "canvases"} <= tables
        assert db2.next_asset_version_num("vg_a") == 2
    finally:
        db2.close()


# ==============================================================================
# 3. studio_workspace Isolation & Cloud Drive Write Sandbox Reuse
# ==============================================================================


def test_studio_workspace_isolation_and_drive_sandbox(tmp_path: Path) -> None:
    app, data_dir = _build_studio_app(tmp_path)
    srv = FakeDriveServer()
    shared_png = _make_portrait_jpg(tmp_path / "shared_ref.jpg")
    shared_fid = srv.add_node(
        name="shared_ref.jpg",
        mime_type="image/jpeg",
        parents=["folder_shared_assets"],
        content=shared_png,
    )

    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        _write_drive_credentials(data_dir)
        panel.drive._http_transport = srv.transport()
        panel.drive._credentials_factory = lambda info, scopes: _FakeCredentials(info, scopes)
        panel.drive._sleep_fn = lambda _s: None
        panel.drive._checksum_retry_delays = (0.0, 0.0)

        # 1) studio_workspace is hidden from regular video task queue and cannot be deleted
        assert STUDIO_WORKSPACE_TASK_ID not in [t["id"] for t in panel.db.list_tasks()]
        r_tasks = c.get("/api/tasks").json()
        assert STUDIO_WORKSPACE_TASK_ID not in [t["id"] for t in r_tasks["tasks"]]
        r_del = c.delete(f"/api/tasks/{STUDIO_WORKSPACE_TASK_ID}", headers=PANEL_HEADERS)
        assert r_del.status_code == 422

        # 2) Upload local asset into studio_workspace
        r_up_local = c.post(
            "/api/studio/assets/upload",
            data={"task_id": STUDIO_WORKSPACE_TASK_ID, "category": "portrait", "short_alias": "StudioSample"},
            files={"file": ("ws_sample.png", _png_bytes(1440, 2560), "image/png")},
            headers=PANEL_HEADERS,
        )
        assert r_up_local.status_code == 200, r_up_local.text
        ws_asset = r_up_local.json()["asset"]
        assert ws_asset["task_id"] == STUDIO_WORKSPACE_TASK_ID

        # 3) Read-only import from Drive shared folder into studio_workspace
        r_imp = c.post(
            "/api/drive/import",
            json={
                "task_id": STUDIO_WORKSPACE_TASK_ID,
                "file_ids": [shared_fid],
                "target_category": "scene",
                "role_key": "shared_bg",
            },
            headers=PANEL_HEADERS,
        )
        assert r_imp.status_code == 200, r_imp.text
        assert r_imp.json()["imported"][0]["sync_status"] in ("synced", "verified")

        # 4) Write sandbox boundary check: binding studio_workspace outside projects root returns 403
        r_forbidden_bind = c.post(
            "/api/drive/project-folder/confirm",
            json={"task_id": STUDIO_WORKSPACE_TASK_ID, "drive_folder_id": "folder_shared_assets"},
            headers=PANEL_HEADERS,
        )
        assert r_forbidden_bind.status_code == 403
        r_outside_bind = c.post(
            "/api/drive/project-folder/confirm",
            json={"task_id": STUDIO_WORKSPACE_TASK_ID, "drive_folder_id": DRIVE_SANDBOX_ROOT_WORKSPACE},
            headers=PANEL_HEADERS,
        )
        assert r_outside_bind.status_code == 403

        # 5) Valid project folder binding & upload into 02-Production-Assets/
        r_bind_ok = c.post(
            "/api/drive/project-folder/confirm",
            json={"task_id": STUDIO_WORKSPACE_TASK_ID, "year": "2026", "folder_name": "2026-12-05_Studio_Samples"},
            headers=PANEL_HEADERS,
        )
        assert r_bind_ok.status_code == 200, r_bind_ok.text
        proj_folder_id = r_bind_ok.json()["drive_folder_id"]
        assert proj_folder_id

        r_drv_up = c.post(
            "/api/drive/upload",
            json={
                "task_id": STUDIO_WORKSPACE_TASK_ID,
                "asset_id": ws_asset["asset_id"],
            },
            headers=PANEL_HEADERS,
        )
        assert r_drv_up.status_code == 200, r_drv_up.text
        refreshed_ws_asset = panel.db.get_media_asset(ws_asset["asset_id"])
        assert refreshed_ws_asset is not None
        assert refreshed_ws_asset["sync_status"] in ("synced", "verified")
        assert "02-Production-Assets" in str(refreshed_ws_asset["drive_subfolder_path"])
        assert refreshed_ws_asset["remote_sha256"] == refreshed_ws_asset["local_sha256"]


# ==============================================================================
# 4. Approval Protection, Merged Candidate Pool, Pre-Save @ Compile & 4:7 Crop
# ==============================================================================


def test_studio_approval_protection_compile_shots_4x7_crop_and_dryrun(tmp_path: Path) -> None:
    app, _ = _build_studio_app(tmp_path)
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        task_approved, cfg_path = _create_approved_video_task(panel.tasks, tmp_path / "t_guard", title="Approval Protection Test")
        tid = task_approved["id"]
        sha_before = compute_sha256_bytes(cfg_path.read_bytes())

        # 1) Seed @Nova + upload square image + run image batch: none may mutate approved project_config.json
        r_seed = c.post("/api/studio/subjects/seed-demo", json={}, headers=PANEL_HEADERS)
        assert r_seed.status_code == 200

        sq_png = _png_bytes(1024, 1024, color=(235, 225, 210))
        r_up = c.post(
            "/api/studio/assets/upload",
            data={"task_id": tid, "category": "scene", "short_alias": "SquareMarketFrame"},
            files={"file": ("square_market.png", sq_png, "image/png")},
            headers=PANEL_HEADERS,
        )
        assert r_up.status_code == 200
        sq_asset = r_up.json()["asset"]

        r_batch = c.post(
            "/api/studio/batches",
            json={"task_id": tid, "raw_prompt": "@Nova wearing forest green apron smiling in bright market", "width": 1440, "height": 2560, "seeds": [101]},
            headers=PANEL_HEADERS,
        )
        assert r_batch.status_code == 200
        bid = r_batch.json()["batch"]["batch_id"]
        c.post(f"/api/studio/batches/{bid}/approve", json={"ccu_cap": 1.5}, headers=PANEL_HEADERS)
        c.post(f"/api/studio/batches/{bid}/run", json={"wait": True}, headers=PANEL_HEADERS)

        # Approved config bytes untouched and approval remains valid
        assert compute_sha256_bytes(cfg_path.read_bytes()) == sha_before
        det_still = c.get(f"/api/tasks/{tid}").json()
        assert det_still["task"]["approval"]["valid"] is True
        # Candidate pool includes task assets, studio_workspace, and @Nova subject
        pool = det_still["candidate_pool"]
        assert any(s["short_name"] == "Nova" for s in pool["subjects"])
        assert any(a["asset_id"] == sq_asset["asset_id"] for a in pool["media_assets"])

        # 2) Explicit pre-save @ compilation (4:7 first-frame crop + @Nova 6-part expansion + asset copy)
        r_comp_shots = c.post(
            f"/api/tasks/{tid}/compile-shots",
            json={
                "shots": [
                    {
                        "shot_id": "S1",
                        "speaker": "A",
                        "frames": 158,
                        "dialogue_text": "Studio showcase.",
                        "ui_raw_prompt": "@SquareMarketFrame @Nova holding fresh produce with a warm smile",
                        "ui_at_refs": [
                            {"asset_id": sq_asset["asset_id"], "role": "first_frame"},
                            {"short_name": "Nova", "role": "subject"},
                        ],
                        "use_first_frame_i2v": True,
                        "seeds": [2026120511],
                    }
                ],
                "shots_selection": "S1",
                "save": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_comp_shots.status_code == 200, r_comp_shots.text
        comp_data = r_comp_shots.json()
        assert comp_data["saved"] is True
        # Prior approval invalidated on explicit config edit
        assert comp_data["task"]["approval"]["valid"] is False
        # 1:1 image automatically center-cropped to 4:7 copy under task assets/
        assert len(comp_data["derived_crops"]) == 1
        crop_rec = comp_data["derived_crops"][0]
        assert crop_rec["cropped_filename"] == "square_market_4x7.png"
        assert crop_rec["aspect_ratio"] == pytest.approx(4.0 / 7.0, abs=0.01)

        s1_saved = comp_data["shots"][0]
        assert s1_saved["first_frame"] == "square_market_4x7.png"
        assert "01-nova-host-face.png" in s1_saved["ref_images"]
        assert "01-nova-host-full.png" in s1_saved["ref_images"]
        assert "nova_voice_seed.wav" in s1_saved["ref_audios"]
        assert s1_saved["ui_raw_prompt"] == "@SquareMarketFrame @Nova holding fresh produce with a warm smile"
        assert len(s1_saved["ui_at_refs"]) == 2
        assert "subject_definitions:" in s1_saved["prompt"]
        assert "<d>[English]Studio showcase.</d>" in s1_saved["prompt"]

        # 3) Run 0-CCU self-check (verify-config & --dry-run) against compiled config
        r_sc = c.post(f"/api/tasks/{tid}/self-check", headers=PANEL_HEADERS)
        assert r_sc.status_code == 200, r_sc.text
        sc_res = r_sc.json()["self_check"]
        assert sc_res["passed"] is True, f"verify-config/--dry-run failed: {sc_res}"


# ==============================================================================
# 5. Subject Shelf, v1->v2 Lineage Notification (No Auto-Rerun) & Starring
# ==============================================================================


def test_studio_subjects_seed_demo_version_lineage_and_no_auto_rerun(tmp_path: Path) -> None:
    app, _ = _build_studio_app(tmp_path)
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel

        # 1) Idempotent @Nova seed and custom scene subject creation
        s1 = c.post("/api/studio/subjects/seed-demo", json={}, headers=PANEL_HEADERS).json()
        s2 = c.post("/api/studio/subjects/seed-demo", json={}, headers=PANEL_HEADERS).json()
        assert s1["subject"]["subject_id"] == s2["subject"]["subject_id"] == "subj_nova"
        assert len(s1["subject"]["anchor_asset_ids"]) == 2
        assert s1["subject"]["default_voice_asset"]["filename"] == "nova_voice_seed.wav"
        assert "grey background are NOT copied" in s1["subject"]["retention_rule_en"]

        # Upload v1 scene asset and create custom scene subject
        up_v1 = c.post(
            "/api/studio/assets/upload",
            data={"category": "scene", "short_alias": "MarketAisle", "version_group_id": "vg_shelf_bg"},
            files={"file": ("shelf_v1.png", _png_bytes(1440, 2560, (200, 220, 200)), "image/png")},
            headers=PANEL_HEADERS,
        ).json()["asset"]
        assert up_v1["version_num"] == 1

        r_new_subj = c.post(
            "/api/studio/subjects",
            json={
                "short_name": "@ProduceAisle",
                "subject_type": "scene",
                "anchor_asset_ids": [up_v1["asset_id"]],
                "identity_desc_en": "bright fresh supermarket aisle",
            },
            headers=PANEL_HEADERS,
        )
        assert r_new_subj.status_code == 200
        assert r_new_subj.json()["subject"]["short_name"] == "ProduceAisle"

        # 2) Create task and canvas bound to v1, then approve task
        task_v, cfg_p = _create_approved_video_task(panel.tasks, tmp_path / "t_ver", title="Version Lineage Task")
        tid = task_v["id"]
        c.post(
            f"/api/tasks/{tid}/compile-shots",
            json={
                "shots": [
                    {
                        "shot_id": "S1",
                        "speaker": "A",
                        "frames": 124,
                        "dialogue_text": "Fresh display.",
                        "ui_raw_prompt": "@Nova presenting in front of the shelves",
                        "ui_at_refs": [{"asset_id": up_v1["asset_id"], "role": "scene"}, "@Nova"],
                    }
                ],
                "shots_selection": "S1",
                "save": True,
            },
            headers=PANEL_HEADERS,
        )
        # Re-run self-check and approve
        panel.tasks._run_subprocess_text = lambda *_a, **_kw: (0, "OK")  # type: ignore[method-assign]
        panel.tasks.run_self_check(tid)
        panel.tasks.approve_task(tid, {"ccu_cap": 4.0})
        approved_sha = compute_sha256_bytes(cfg_p.read_bytes())

        cvs = c.post(
            "/api/canvases",
            json={
                "task_id": tid,
                "title": "Version Tracking Canvas",
                "init_from_task": False,
                "nodes": [{"id": "n_bg", "type": "asset", "x": 100, "y": 100, "asset_id": up_v1["asset_id"]}],
                "edges": [],
            },
            headers=PANEL_HEADERS,
        ).json()["canvas"]

        # 3) Produce v2 in same version_group_id
        up_v2 = c.post(
            "/api/studio/assets/upload",
            data={"category": "scene", "short_alias": "MarketAisle", "version_group_id": "vg_shelf_bg"},
            files={"file": ("shelf_v2.png", _png_bytes(1440, 2560, (180, 230, 190)), "image/png")},
            headers=PANEL_HEADERS,
        ).json()["asset"]
        assert up_v2["version_num"] == 2

        # Downstream must NEVER auto-rerun and approved config must stay untouched
        assert panel.db.list_task_runs(tid) == []
        assert panel.db.active_image_batches() == []
        assert compute_sha256_bytes(cfg_p.read_bytes()) == approved_sha
        assert panel.tasks.get_task_detail(tid)["task"]["approval"]["valid"] is True

        # Task ref-updates and canvas node expose has_newer_version notification
        ru = c.get(f"/api/tasks/{tid}/ref-updates").json()
        assert ru["has_updates"] is True
        assert ru["updates"][0]["newer_asset_id"] == up_v2["asset_id"]

        cvs_det = c.get(f"/api/canvases/{cvs['canvas_id']}").json()
        assert cvs_det["canvas"]["nodes"][0]["has_newer_version"] is True
        assert cvs_det["canvas"]["nodes"][0]["newer_asset_id"] == up_v2["asset_id"]

        # 4) Exclusive starring + explicit user apply-ref-update to v2
        r_star = c.post(
            f"/api/studio/assets/{up_v2['asset_id']}/star",
            json={"starred": True, "exclusive": True},
            headers=PANEL_HEADERS,
        ).json()
        assert r_star["asset"]["is_starred"] is True

        r_apply = c.post(
            f"/api/tasks/{tid}/apply-ref-update",
            json={
                "shot_id": "S1",
                "old_asset_id": up_v1["asset_id"],
                "old_filename": up_v1["filename"],
                "new_asset_id": up_v2["asset_id"],
            },
            headers=PANEL_HEADERS,
        )
        assert r_apply.status_code == 200
        applied = r_apply.json()
        assert applied["switched_to_filename"] == "shelf_v2.png"
        assert "shelf_v2.png" in applied["shots"][0]["ref_images"]
        assert applied["task"]["approval"]["valid"] is False
        assert c.get(f"/api/tasks/{tid}/ref-updates").json()["has_updates"] is False


# ==============================================================================
# 6. Dual-Track @ Compiler Isolation, 16MP Term Sanitization & Vertex Fallback
# ==============================================================================


def test_studio_dual_track_compiler_isolation_sanitization_and_vertex_fallback(tmp_path: Path) -> None:
    app, _ = _build_studio_app(tmp_path, extra_cfg={"vertex_api_key": "mock-test-key-never-logged"})
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        c.post("/api/studio/subjects/seed-demo", json={}, headers=PANEL_HEADERS)

        # A) target="h3_image" local compile + forbidden term & multiline list sanitization
        panel.studio._vertex_requester = None
        panel.cfg["vertex_api_key"] = ""
        r_h3 = c.post(
            "/api/studio/compile-prompt",
            json={
                "target": "h3_image",
                "raw_prompt": (
                    "@Nova wearing forest green apron smiling in a sunlit market /grid2x2 /real_skin\n"
                    "- natural soft matte skin texture\n"
                    "- fine pores and peach fuzz\n"
                    "- Kodak Portra 400 cyberpunk 2088 holographic sign"
                ),
                "width": 1440,
                "height": 2560,
            },
            headers=PANEL_HEADERS,
        )
        assert r_h3.status_code == 200
        d_h3 = r_h3.json()
        p_h3 = d_h3["compiled_prompt"]
        assert d_h3["compiler_backend"] == "local_structured"
        assert "\n" not in p_h3
        assert "<Picture 1>" in p_h3 and "<Picture 2>" in p_h3 and "<Subject 1>" in p_h3
        assert "2x2 four-panel" in p_h3
        for term in ("matte skin", "fine pores", "peach fuzz", "Kodak", "cyber", "2088", "holographic"):
            assert term in d_h3["stripped_forbidden_terms"]
            assert term.lower() not in p_h3.lower()

        # B) Vertex AI mock success (us-central1 endpoint) + post-sanitization, plus graceful timeout fallback
        panel.cfg["vertex_api_key"] = "mock-vertex-key-for-unit-test"
        called_urls: list[str] = []

        def _fake_vertex_ok(url: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
            called_urls.append(url.split("?")[0])
            assert timeout > 0
            assert "contents" in body
            return {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": (
                                        "1. In reference to <Picture 1> and <Picture 2>, <Subject 1> stands in a cafe.\n"
                                        "2. Shot on Kodak Portra 400 with matte skin and fine pores."
                                    )
                                }
                            ]
                        }
                    }
                ]
            }

        panel.studio._vertex_requester = _fake_vertex_ok
        r_vtx_ok = c.post(
            "/api/studio/compile-prompt",
            json={"target": "h3_image", "raw_prompt": "@Nova smiling in a sunlit cafe"},
            headers=PANEL_HEADERS,
        ).json()
        assert r_vtx_ok["compiler_backend"] == "vertex_ai"
        assert called_urls and called_urls[0].startswith("https://us-central1-aiplatform.googleapis.com/v1/publishers/google/models/")
        assert "\n" not in r_vtx_ok["compiled_prompt"]
        assert "Kodak" in r_vtx_ok["stripped_forbidden_terms"]
        assert "matte skin" in r_vtx_ok["stripped_forbidden_terms"]

        def _fake_vertex_boom(_url: str, _body: dict[str, Any], _timeout: float) -> dict[str, Any]:
            raise TimeoutError("simulated vertex network timeout")

        panel.studio._vertex_requester = _fake_vertex_boom
        r_vtx_fb = c.post(
            "/api/studio/compile-prompt",
            json={"target": "h3_image", "raw_prompt": "@Nova walking along an outdoor trail"},
            headers=PANEL_HEADERS,
        )
        assert r_vtx_fb.status_code == 200
        assert r_vtx_fb.json()["compiler_backend"] == "local_structured"
        assert "mock-vertex-key-for-unit-test" not in r_vtx_fb.text

        # C) target="external_image" (isolated single-frame fallback template)
        r_ext = c.post(
            "/api/studio/compile-prompt",
            json={"target": "external_image", "raw_prompt": "@Nova medium portrait wearing white sweatshirt"},
            headers=PANEL_HEADERS,
        ).json()
        p_ext = r_ext["compiled_prompt"]
        assert "9:16" in p_ext
        assert "natural matte skin texture" in p_ext
        assert "NO collage" in p_ext and "NO text" in p_ext
        assert r_ext["stripped_forbidden_terms"] == []

        # D) target="h3_video_ref2va": @Nova expands to 2 images + 1 voice; >3 images returns 422
        r_vid_ok = c.post(
            "/api/studio/compile-prompt",
            json={
                "target": "h3_video_ref2va",
                "raw_prompt": "@Nova speaking warmly in a bright studio",
                "dialogue_text": "Hello everyone, I am Nova.",
            },
            headers=PANEL_HEADERS,
        )
        assert r_vid_ok.status_code == 200
        d_vid = r_vid_ok.json()
        assert len(d_vid["ref_images"]) == 2
        assert d_vid["ref_audios"] == ["nova_voice_seed.wav"]

        extra1 = c.post(
            "/api/studio/assets/upload",
            data={"category": "scene", "short_alias": "SceneOne"},
            files={"file": ("sc1.png", _png_bytes(720, 1280), "image/png")},
            headers=PANEL_HEADERS,
        ).json()["asset"]
        extra2 = c.post(
            "/api/studio/assets/upload",
            data={"category": "scene", "short_alias": "SceneTwo"},
            files={"file": ("sc2.png", _png_bytes(720, 1280), "image/png")},
            headers=PANEL_HEADERS,
        ).json()["asset"]

        r_vid_over = c.post(
            "/api/studio/compile-prompt",
            json={
                "target": "h3_video_ref2va",
                "raw_prompt": "@Nova @SceneOne @SceneTwo overflow test",
                "at_refs": ["@Nova", extra1["asset_id"], extra2["asset_id"]],
            },
            headers=PANEL_HEADERS,
        )
        assert r_vid_over.status_code == 422
        assert r_vid_over.json()["reason"] == "too_many_ref_images"
        assert r_vid_over.json()["detail"]["count"] == 4


# ==============================================================================
# 7. Image Generation Batch Approval Gate, Mock PNGs, Canvas Backfill & GPU Mutex
# ==============================================================================


def test_studio_image_batches_approval_gate_mock_png_and_gpu_mutex(tmp_path: Path) -> None:
    app, _ = _build_studio_app(tmp_path)
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        c.post("/api/studio/subjects/seed-demo", json={}, headers=PANEL_HEADERS)

        cvs = c.post(
            "/api/canvases",
            json={
                "title": "Image Backfill Canvas",
                "nodes": [{"id": "img_node_1", "type": "h3_image", "x": 200, "y": 150, "title": "Wardrobe Card"}],
                "edges": [],
            },
            headers=PANEL_HEADERS,
        ).json()["canvas"]

        r_create = c.post(
            "/api/studio/batches",
            json={
                "title": "Nova Wardrobe Test Batch",
                "canvas_id": cvs["canvas_id"],
                "canvas_node_id": "img_node_1",
                "encoder_profile": "shared_heretic_nvfp4",
                "items": [
                    {
                        "item_id": "outfit_a",
                        "raw_prompt": "@Nova wearing tailored blazer smiling in cozy cafe",
                        "width": 1445,  # Auto-aligned to multiple of 32 -> 1440
                        "height": 2558,  # Auto-aligned to multiple of 32 -> 2560
                        "seeds": [2026120501, 2026120502],
                    }
                ],
            },
            headers=PANEL_HEADERS,
        )
        assert r_create.status_code == 200
        batch = r_create.json()["batch"]
        bid = batch["batch_id"]
        assert batch["items"][0]["width"] == 1440
        assert batch["items"][0]["height"] == 2560

        # Guardrail checks: unapproved run -> 422; empty/0 ccu_cap -> 422; bulk approval -> 422; >30 without confirm -> 422
        assert c.post(f"/api/studio/batches/{bid}/run", json={}, headers=PANEL_HEADERS).status_code == 422
        assert c.post(f"/api/studio/batches/{bid}/approve", json={}, headers=PANEL_HEADERS).status_code == 422
        assert c.post(f"/api/studio/batches/{bid}/approve", json={"ccu_cap": 0}, headers=PANEL_HEADERS).status_code == 422
        assert (
            c.post(f"/api/studio/batches/{bid}/approve", json={"ccu_cap": 1.5, "batch_ids": [bid]}, headers=PANEL_HEADERS).status_code
            == 422
        )
        r_over30 = c.post(f"/api/studio/batches/{bid}/approve", json={"ccu_cap": 35.0}, headers=PANEL_HEADERS)
        assert r_over30.status_code == 422
        assert r_over30.json()["reason"] == "over_30_confirmation_required"

        # Valid approval and mock run: generates 2 real raster PNGs and appends to canvas node stack_asset_ids
        r_app = c.post(f"/api/studio/batches/{bid}/approve", json={"ccu_cap": 1.5}, headers=PANEL_HEADERS)
        assert r_app.status_code == 200

        r_run = c.post(f"/api/studio/batches/{bid}/run", json={"wait": True}, headers=PANEL_HEADERS)
        assert r_run.status_code == 200
        done_batch = r_run.json()["batch"]
        assert done_batch["status"] == "completed"
        assert len(done_batch["outputs"]) == 2
        for idx_o, out in enumerate(done_batch["outputs"], start=1):
            assert out["version_num"] == idx_o
            f_resp = c.get(out["file_url"])
            assert f_resp.status_code == 200
            with Image.open(io.BytesIO(f_resp.content)) as im:
                assert im.size == (1440, 2560)

        # Single-use approval consumed -> rerun blocked with 409
        r_re = c.post(f"/api/studio/batches/{bid}/run", json={"wait": True}, headers=PANEL_HEADERS)
        assert r_re.status_code == 409
        assert r_re.json()["reason"] == "approval_already_consumed"

        # Canvas node stack updated automatically with both outputs
        cvs_after = c.get(f"/api/canvases/{cvs['canvas_id']}").json()["canvas"]
        assert len(cvs_after["nodes"][0]["stack_asset_ids"]) == 2

        # Global GPU mutex check (running image batch blocks video task; running video task blocks image batch)
        vid_task, _ = _create_approved_video_task(panel.tasks, tmp_path / "t_mutex", title="Mutex Test Task")
        b2 = c.post(
            "/api/studio/batches",
            json={"raw_prompt": "@Nova single frame test", "seeds": [999]},
            headers=PANEL_HEADERS,
        ).json()["batch"]
        c.post(f"/api/studio/batches/{b2['batch_id']}/approve", json={"ccu_cap": 1.0}, headers=PANEL_HEADERS)

        # Simulate active image batch -> video task run blocked with 409
        panel.db.update_image_batch(b2["batch_id"], status="running", phase="generating")
        panel.studio._active_batch_id = b2["batch_id"]
        try:
            r_vid_blocked = c.post(f"/api/tasks/{vid_task['id']}/run", json={"wait": False}, headers=PANEL_HEADERS)
            assert r_vid_blocked.status_code == 409
            assert r_vid_blocked.json()["reason"] == "another_task_running"
        finally:
            panel.studio._active_batch_id = None
            panel.db.update_image_batch(b2["batch_id"], status="approved", phase="approved")

        # Simulate active video task -> image batch run blocked with 409
        panel.db.update_task(vid_task["id"], status="running")
        try:
            r_img_blocked = c.post(f"/api/studio/batches/{b2['batch_id']}/run", json={"wait": False}, headers=PANEL_HEADERS)
            assert r_img_blocked.status_code == 409
            assert r_img_blocked.json()["reason"] == "video_task_running"
        finally:
            panel.db.update_task(vid_task["id"], status="approved")


# ==============================================================================
# 8. Zero-CCU Media Tools (Grid Split / Paste-Back / Frame Extract) & Bootstrap Mode
# ==============================================================================


def test_studio_zero_ccu_media_tools_and_power_bootstrap_modes(tmp_path: Path) -> None:
    harness = FakeColabHarness(tmp_path, balance=500.0)
    app, data_dir = _build_studio_app(tmp_path, mode="real", harness=harness)

    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel

        # 1) Grid split: 2x2 -> 4 assets, 3x3 -> 9 assets with parent_asset_ids lineage
        grid_src_p = tmp_path / "grid_source.png"
        _render_pop_placeholder_png(grid_src_p, width=1200, height=1200, title="GRID MASTER", seed=42)
        up_grid = c.post(
            "/api/studio/assets/upload",
            data={"category": "portrait", "short_alias": "GridMaster"},
            files={"file": ("grid_source.png", grid_src_p.read_bytes(), "image/png")},
            headers=PANEL_HEADERS,
        ).json()["asset"]

        r_sp4 = c.post(
            "/api/studio/split-grid",
            json={"asset_id": up_grid["asset_id"], "grid": "2x2"},
            headers=PANEL_HEADERS,
        )
        assert r_sp4.status_code == 200
        ch4 = r_sp4.json()["children"]
        assert len(ch4) == 4
        assert all(up_grid["asset_id"] in ch["parent_asset_ids"] for ch in ch4)
        assert ch4[0]["width"] == 600 and ch4[0]["height"] == 600

        r_sp9 = c.post(
            "/api/studio/split-grid",
            json={"asset_id": up_grid["asset_id"], "grid": "3x3"},
            headers=PANEL_HEADERS,
        )
        assert r_sp9.status_code == 200
        assert len(r_sp9.json()["children"]) == 9

        # 2) Feathered local paste-back: exterior max pixel diff strictly == 0
        orig_arr = np.full((640, 480, 3), 210, dtype=np.uint8)
        edit_arr = orig_arr.copy()
        edit_arr[:, :] = 40  # Simulate full-frame drift outside center [160, 200, 320, 400]
        edit_arr[200:400, 160:320] = [20, 160, 90]

        orig_buf, edit_buf = io.BytesIO(), io.BytesIO()
        Image.fromarray(orig_arr).save(orig_buf, format="PNG")
        Image.fromarray(edit_arr).save(edit_buf, format="PNG")

        a_orig = c.post(
            "/api/studio/assets/upload",
            data={"category": "portrait", "short_alias": "PasteOrig", "version_group_id": "vg_pb"},
            files={"file": ("pb_orig.png", orig_buf.getvalue(), "image/png")},
            headers=PANEL_HEADERS,
        ).json()["asset"]
        a_edit = c.post(
            "/api/studio/assets/upload",
            data={"category": "portrait", "short_alias": "PasteEdit"},
            files={"file": ("pb_edit.png", edit_buf.getvalue(), "image/png")},
            headers=PANEL_HEADERS,
        ).json()["asset"]

        r_pb = c.post(
            "/api/studio/paste-back",
            json={
                "orig_asset_id": a_orig["asset_id"],
                "edited_asset_id": a_edit["asset_id"],
                "bbox": [160, 200, 320, 400],
                "feather_radius": 10,
                "version_group_id": "vg_pb",
            },
            headers=PANEL_HEADERS,
        )
        assert r_pb.status_code == 200, r_pb.text
        pb_res = r_pb.json()
        assert pb_res["paste_report"]["outside_max_abs_diff"] == 0
        assert pb_res["asset"]["version_num"] == 2
        pb_file = Path(panel.db.get_media_asset(pb_res["asset"]["asset_id"])["local_path"])
        out_arr = np.asarray(Image.open(pb_file).convert("RGB"))
        # Verify top-left exterior (0:120, 0:120) matches original pixel-for-pixel while center updated
        assert int(np.max(np.abs(out_arr[:120, :120].astype(int) - orig_arr[:120, :120].astype(int)))) == 0
        assert int(out_arr[300, 240, 1]) == 160

        # 3) Lossless video frame extraction (first / last / timestamp)
        ffmpeg_bin = resolve_media_bin("ffmpeg")
        assert ffmpeg_bin, "ffmpeg must be installed in the test environment"
        vid_task, _ = _create_approved_video_task(panel.tasks, tmp_path / "t_vid_ext", title="Frame Extract Task")
        shot_out_dir = data_dir / "tasks" / vid_task["id"] / "outputs" / "b1" / "S1_s1001"
        shot_out_dir.mkdir(parents=True, exist_ok=True)
        mp4_path = shot_out_dir / "S1_s1001_9x16.mp4"
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=navy:s=360x640:d=1.2:r=24",
                "-pix_fmt",
                "yuv420p",
                str(mp4_path),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )

        for pos_mode, extra_kw in (("first", {}), ("last", {}), ("timestamp", {"timestamp_sec": 0.5})):
            r_ef = c.post(
                "/api/studio/extract-frame",
                json={
                    "task_id": vid_task["id"],
                    "shot_run_id": "S1_s1001",
                    "position": pos_mode,
                    **extra_kw,
                },
                headers=PANEL_HEADERS,
            )
            assert r_ef.status_code == 200, r_ef.text
            ef_asset = r_ef.json()["asset"]
            assert ef_asset["width"] == 360 and ef_asset["height"] == 640
            assert ef_asset["asset_usage_role"] == "first_frame"

        # 4) power.py bootstrap_mode supports "image" | "video" | "none"
        r_pon_img = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-boot-img",
                "watchdog": True,
                "max_minutes": 30,
                "bootstrap_mode": "image",
                "encoder_profile": "shared_heretic_nvfp4",
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_pon_img.status_code == 200, r_pon_img.text
        pjob = r_pon_img.json()["power_on"]
        assert pjob["bootstrap_mode"] == "image"
        assert pjob["bootstrap_comfy"] is True
        ms_row = panel.db.get_managed_session("g4-boot-img")
        assert ms_row is not None and ms_row["bootstrap_mode"] == "image"
        # Remote bootstrap script carries --pipeline-mode h3_image
        exec_scripts = [script for _sname, script in harness.exec_scripts]
        assert any("--pipeline-mode" in s and "h3_image" in s for s in exec_scripts)


# ==============================================================================
# 9. 2D Node Canvas CRUD, Drag Without Rerun, Bidirectional Sync, Split & Sample Import
# ==============================================================================


def test_studio_canvas_crud_sync_split_sse_and_sample_import(tmp_path: Path) -> None:
    app, data_dir = _build_studio_app(tmp_path)
    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel

        # 1) /canvas page route & SSE studio summary
        r_page = c.get("/canvas")
        assert r_page.status_code == 200
        st_payload = panel.status_payload()
        assert "studio" in st_payload
        assert st_payload["studio"]["workspace_task_id"] == STUDIO_WORKSPACE_TASK_ID

        # 2) Create video task and initialize linked 2D canvas (task_to_canvas)
        vid_task, cfg_p = _create_approved_video_task(panel.tasks, tmp_path / "t_cvs", title="Canvas Sync Test")
        tid = vid_task["id"]
        sha_approved = compute_sha256_bytes(cfg_p.read_bytes())

        r_cvs = c.post(
            "/api/canvases",
            json={"task_id": tid, "title": "Main Production Canvas", "init_from_task": True},
            headers=PANEL_HEADERS,
        )
        assert r_cvs.status_code == 200
        cvs = r_cvs.json()["canvas"]
        cid = cvs["canvas_id"]
        node_types = [n["type"] for n in cvs["nodes"]]
        assert "asset" in node_types and "h3_video" in node_types and "delivery" in node_types
        assert len(c.get("/api/canvases").json()["canvases"]) == 1

        # 3) Dragging nodes via PUT /api/canvases/{cid}: zero reruns and never invalidates task approval
        moved_nodes = copy.deepcopy(cvs["nodes"])
        moved_nodes[0]["x"] = 222.0
        moved_nodes[0]["y"] = 333.0
        r_put = c.put(
            f"/api/canvases/{cid}",
            json={"viewport": {"x": 50, "y": 60, "zoom": 0.85}, "nodes": moved_nodes, "edges": cvs["edges"]},
            headers=PANEL_HEADERS,
        )
        assert r_put.status_code == 200
        assert r_put.json()["canvas"]["nodes"][0]["x"] == 222.0
        assert compute_sha256_bytes(cfg_p.read_bytes()) == sha_approved
        assert panel.tasks.get_task_detail(tid)["task"]["approval"]["valid"] is True

        # 4) Split grid image node on canvas -> 4 child nodes and 4 edges
        grid_p = tmp_path / "canvas_grid.png"
        _render_pop_placeholder_png(grid_p, width=800, height=800, title="CANVAS 2X2")
        g_asset = c.post(
            "/api/studio/assets/upload",
            data={"task_id": tid, "category": "portrait", "short_alias": "CanvasGrid2x2"},
            files={"file": ("canvas_grid.png", grid_p.read_bytes(), "image/png")},
            headers=PANEL_HEADERS,
        ).json()["asset"]

        nodes_with_grid = r_put.json()["canvas"]["nodes"] + [
            {"id": "grid_master", "type": "h3_image", "title": "2x2 Grid Master", "x": 120, "y": 600, "asset_id": g_asset["asset_id"]}
        ]
        c.put(f"/api/canvases/{cid}", json={"nodes": nodes_with_grid}, headers=PANEL_HEADERS)

        r_split_node = c.post(
            f"/api/canvases/{cid}/split-node",
            json={"node_id": "grid_master", "grid": "2x2"},
            headers=PANEL_HEADERS,
        )
        assert r_split_node.status_code == 200
        sp_data = r_split_node.json()
        assert len(sp_data["created_nodes"]) == 4
        assert len(sp_data["created_edges"]) == 4

        # 5) Bidirectional canvas_to_task sync (including >3 ref image 422 rejection)
        c.post("/api/studio/subjects/seed-demo", json={}, headers=PANEL_HEADERS)
        c2 = c.post(
            "/api/canvases",
            json={
                "task_id": tid,
                "init_from_task": False,
                "nodes": [
                    {"id": "u_nova", "type": "asset", "subject_id": "subj_nova", "x": 80, "y": 100},
                    {"id": "u_bg1", "type": "asset", "asset_id": sp_data["children_assets"][0]["asset_id"], "x": 80, "y": 320},
                    {"id": "u_bg2", "type": "asset", "asset_id": sp_data["children_assets"][1]["asset_id"], "x": 80, "y": 520},
                    {
                        "id": "v_shot1",
                        "type": "h3_video",
                        "shot_id": "S1",
                        "title": "Canvas Synced First Shot",
                        "dialogue_text": "Canvas edges synced cleanly back to shot config.",
                        "raw_prompt": "natural dialogue presentation in scene",
                        "frames": 124,
                        "x": 520,
                        "y": 200,
                    },
                ],
                "edges": [
                    {"id": "e1", "source": "u_nova", "target": "v_shot1", "role": "subject", "slot_index": 1},
                    {"id": "e2", "source": "u_bg1", "target": "v_shot1", "role": "scene", "slot_index": 2},
                    {"id": "e3", "source": "u_bg2", "target": "v_shot1", "role": "scene", "slot_index": 3},
                ],
            },
            headers=PANEL_HEADERS,
        ).json()["canvas"]

        # @Nova (2 images) + u_bg1 (1) + u_bg2 (1) = 4 > 3 limit -> 422
        r_sync_over = c.post(
            f"/api/canvases/{c2['canvas_id']}/sync-task",
            json={"direction": "canvas_to_task"},
            headers=PANEL_HEADERS,
        )
        assert r_sync_over.status_code == 422
        assert r_sync_over.json()["reason"] == "too_many_ref_images"

        # Keep @Nova (2) + u_bg1 (1) = 3 -> valid sync back to task config
        c.put(
            f"/api/canvases/{c2['canvas_id']}",
            json={
                "edges": [
                    {"id": "e1", "source": "u_nova", "target": "v_shot1", "role": "subject", "slot_index": 1},
                    {"id": "e2", "source": "u_bg1", "target": "v_shot1", "role": "scene", "slot_index": 2},
                ]
            },
            headers=PANEL_HEADERS,
        )
        r_sync_ok = c.post(
            f"/api/canvases/{c2['canvas_id']}/sync-task",
            json={"direction": "canvas_to_task"},
            headers=PANEL_HEADERS,
        )
        assert r_sync_ok.status_code == 200, r_sync_ok.text
        synced_shots = r_sync_ok.json()["shots"]
        assert len(synced_shots) == 1
        assert len(synced_shots[0]["ref_images"]) == 3

        # 6) Idempotent sample asset + measured ledger import helper
        fake_samples = tmp_path / "studio_samples"
        (fake_samples / "images").mkdir(parents=True, exist_ok=True)
        (fake_samples / "videos" / "exp4").mkdir(parents=True, exist_ok=True)
        _render_pop_placeholder_png(
            fake_samples / "images" / "exp2_nova_wardrobe_studio_2026120502.png",
            width=1440,
            height=2560,
            title="EXP2 SAMPLE",
        )
        (fake_samples / "images" / "exp2_nova_wardrobe_studio_2026120502_meta.json").write_text(
            json.dumps({"prompt": "sample prompt", "seed": 2026120502, "width": 1440, "height": 2560}),
            encoding="utf-8",
        )

        ledger_spec = {
            "entry_id": "L-STUDIO-G4-TEST",
            "date": "2026-12-05",
            "project": "FrameGrid Studio GPU Calibration",
            "machine": "G4",
            "session": "g4-studio-exp-sess",
            "ccu": 2.35,
            "ccu_is_estimate": False,
            "usable_clips": 2,
            "note": "Four-experiment single-session benchmark",
        }
        imp1 = panel.studio.sync_g4_samples_and_ledger(samples_dir=fake_samples, ledger_entry=ledger_spec)
        imp2 = panel.studio.sync_g4_samples_and_ledger(
            samples_dir=fake_samples,
            ledger_entry={**ledger_spec, "entry_id": "L-STUDIO-G4-DUP-ID"},
        )
        assert imp1["imported_count"] == 1
        assert imp2["imported_count"] == 1
        # Same session never inserts a duplicate ledger row
        matching_ledger = [e for e in panel.db.ledger_entries() if e.get("session") == "g4-studio-exp-sess"]
        assert len(matching_ledger) == 1
        assert panel.db.get_canvas("cvs_g4_live_showcase") is not None


# ==============================================================================
# 10. Real Mode Image Batch Warm Takeover (tar -> upload -> exec -> download PNG)
# ==============================================================================


def test_studio_real_mode_image_batch_takeover_and_download(tmp_path: Path) -> None:
    harness = FakeColabHarness(tmp_path, balance=320.0)
    (harness.h3_dir / "run_h3_image.py").write_text("# stub image runner\n", encoding="utf-8")
    orig_runner = harness.runner

    def _custom_runner(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess:
        cmd_list = [str(x) for x in cmd]
        if "download" in cmd_list:
            # colab --config <cfg> download -s <sess> <remote> <local>
            dest_png = Path(cmd_list[-1])
            _render_pop_placeholder_png(dest_png, width=1440, height=2560, title="REAL G4 DOWNLOADED", seed=777)
            return subprocess.CompletedProcess(cmd_list, 0, "Downloaded\n", "")
        if "exec" in cmd_list and "-f" in cmd_list:
            f_idx = cmd_list.index("-f") + 1
            script_txt = Path(cmd_list[f_idx]).read_text(encoding="utf-8")
            if "H3_IMAGE_STATUS:" in script_txt:
                harness.balance = 319.65
                st_obj = {
                    "ok": True,
                    "vram_peak_mib": 38429.0,
                    "outputs": [
                        {
                            "item_id": "item_01",
                            "seed": 777,
                            "width": 1440,
                            "height": 2560,
                            "elapsed_sec": 13.2,
                            "output_file": "/content/h3_image_work/out/item_01_777.png",
                        }
                    ],
                }
                return subprocess.CompletedProcess(cmd_list, 0, "H3_IMAGE_STATUS:" + json.dumps(st_obj) + "\n", "")
        return orig_runner(cmd, **kw)

    harness.runner = _custom_runner  # type: ignore[method-assign]
    app, _ = _build_studio_app(tmp_path, mode="real", harness=harness)

    with TestClient(app, base_url=BASE_URL) as c:
        # Boot managed G4 in image bootstrap mode
        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-real-img",
                "watchdog": True,
                "max_minutes": 40,
                "bootstrap_mode": "image",
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200
        assert harness.new_calls == 1

        c.post("/api/studio/subjects/seed-demo", json={}, headers=PANEL_HEADERS)
        b_real = c.post(
            "/api/studio/batches",
            json={
                "title": "Real Warm Takeover Image Batch",
                "items": [{"item_id": "item_01", "raw_prompt": "@Nova studio portrait", "width": 1440, "height": 2560, "seeds": [777]}],
            },
            headers=PANEL_HEADERS,
        ).json()["batch"]
        c.post(f"/api/studio/batches/{b_real['batch_id']}/approve", json={"ccu_cap": 2.0}, headers=PANEL_HEADERS)

        r_run = c.post(
            f"/api/studio/batches/{b_real['batch_id']}/run",
            json={"mode": "real", "reuse_session": True, "wait": True},
            headers=PANEL_HEADERS,
        )
        assert r_run.status_code == 200, r_run.text
        fin = r_run.json()["batch"]
        assert fin["status"] == "completed"
        assert fin["is_takeover"] is True
        assert fin["session_name"] == "g4-real-img"
        assert fin["actual_ccu"] == pytest.approx(0.35, abs=0.01)
        assert fin["vram_peak_mib"] == pytest.approx(38429.0)
        assert len(fin["outputs"]) == 1
        # Warm takeover spawns zero extra instances and skips auto-stop
        assert harness.new_calls == 1
        assert harness.stop_calls == []

