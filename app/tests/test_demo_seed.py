"""Tests for out-of-the-box interactive mock demo seeding (0 CCU)."""

from __future__ import annotations

import os
from pathlib import Path
import sys

from fastapi.testclient import TestClient

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from panel.main import create_app  # noqa: E402
from tests.test_power import BASE_URL  # noqa: E402


def test_mock_auto_seed_demo_populates_showcase_and_is_idempotent(tmp_path: Path) -> None:
    """When auto_seed_demo=True on an empty data_dir in mock mode, rich English demo data is seeded once."""
    data_dir = tmp_path / "demo_data"
    static_dir = APP_DIR / "panel" / "static"

    app = create_app(
        mode="mock",
        mode_reason="Interactive demo test",
        data_dir=str(data_dir),
        static_dir=str(static_dir),
        startup_usage=True,
        auto_seed_demo=True,
    )
    with TestClient(app, base_url=BASE_URL) as c:
        # 1) Subjects include @Nova and @Atlas with valid image assets
        subjs = c.get("/api/studio/subjects").json()["subjects"]
        names = {s["short_name"] for s in subjs}
        assert {"Nova", "Atlas"} <= names
        for s in subjs:
            assert len(s["anchor_asset_ids"]) == 2
            first_url = s["anchor_assets"][0]["file_url"]
            assert c.get(first_url).status_code == 200

        # 2) Two demo tasks exist: one pending_approval, one completed with QC overview
        tasks = c.get("/api/tasks").json()["tasks"]
        by_id = {t["id"]: t for t in tasks}
        assert "task_demo_neon_skyline" in by_id
        assert by_id["task_demo_neon_skyline"]["status"] == "pending_approval"
        assert "task_demo_nova_lookbook" in by_id
        assert by_id["task_demo_nova_lookbook"]["status"] == "completed"

        qc_resp = c.get("/api/tasks/task_demo_nova_lookbook/qc")
        assert qc_resp.status_code == 200
        qc = qc_resp.json()
        assert qc["summary"]["total_shots"] == 3
        assert qc["summary"]["finalized_shots"] == 2
        assert qc["summary"]["pending_review_shots"] == 1
        s1_qc = next(s for s in qc["shots"] if s["shot_id"] == "S1")
        assert len(s1_qc["takes"]) == 2
        assert s1_qc["selected_shot_run_id"] == "S1_2026120502"

        # Verify all primary desktop and mobile UI routes render cleanly
        for page_path in ("/", "/canvas", "/tasks", "/review", "/assets", "/ledger", "/m", "/m/approve", "/m/review"):
            assert c.get(page_path).status_code == 200, f"GET {page_path} failed"

        # 3) Flagship 8-node 2D canvas exists and loads cleanly
        canvases = c.get("/api/canvases").json()["canvases"]
        assert any(cv["canvas_id"] == "canvas_demo_neon_skyline" for cv in canvases)
        det = c.get("/api/canvases/canvas_demo_neon_skyline").json()["canvas"]
        assert len(det["nodes"]) == 8
        assert len(det["edges"]) >= 10

        # 4) Seed ledger loaded cleanly with 2026-12 entries
        led = c.get("/api/ledger?month=2026-12").json()
        assert len(led["entries"]) == 12
        assert round(led["month_total_ccu"], 2) == 24.44

    # Restarting against the same data_dir is idempotent and does not duplicate records
    app2 = create_app(
        mode="mock",
        mode_reason="Interactive demo restart",
        data_dir=str(data_dir),
        static_dir=str(static_dir),
        startup_usage=False,
        auto_seed_demo=True,
    )
    with TestClient(app2, base_url=BASE_URL) as c2:
        assert len(c2.get("/api/studio/subjects").json()["subjects"]) == 2
        assert len(c2.get("/api/tasks").json()["tasks"]) == 2
        assert len(c2.get("/api/canvases").json()["canvases"]) == 1


def test_default_create_app_keeps_isolated_empty_db_for_tests(tmp_path: Path) -> None:
    """Default auto_seed_demo=False preserves empty database isolation for unit tests."""
    app = create_app(
        mode="mock",
        data_dir=str(tmp_path / "iso"),
        seed_path=str(tmp_path / "missing_seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app, base_url=BASE_URL) as c:
        assert c.get("/api/studio/subjects").json()["subjects"] == []
        assert c.get("/api/tasks").json()["tasks"] == []
        assert c.get("/api/canvases").json()["canvases"] == []
