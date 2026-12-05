"""Task engine unit and integration tests (0-CCU only)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

APP_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = APP_DIR.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from panel import db as db_mod
from panel.colab_adapter import SessionInfo, UsageInfo
from panel.config import resolve_h3_dir, resolve_sample_demo_config
from panel.main import create_app
from tests.test_power import BASE_URL, FakeColabHarness, _write_cfg
from panel.tasks import (
    DEMO_TRAILER_PROJECT_ID,
    TaskError,
    TaskManager,
    compute_shot_metrics,
    count_spoken_chars,
    extract_shot_dialogue,
    is_valid_frames,
    parse_orchestrator_log_line,
    recommended_frames_for_chars,
    valid_frames,
    write_dialogue_to_prompt,
)

_EXPECTED_DEMO_TRAILER_FRAMES = [158, 226, 124, 158, 90, 73, 243, 294, 73, 260, 192, 311]


def _build_default_template_cfg() -> dict[str, Any]:
    """Return a clean self-contained 2-shot project config template when no external workflow folder is present."""
    return {
        "project_id": "template-solo-2shots-v1",
        "title": "Solo Host 2-Shot Standard Template",
        "pipeline_mode": "dialogue_1p_photorealistic_ref2va",
        "runtime_limits": {
            "ccu_budget_cap_first_round": 15.0,
            "estimated_g4_burn_rate_ccu_per_hour_unverified": 10.05,
        },
        "generation_defaults": {
            "width": 768,
            "height": 1344,
            "fps": 24,
            "steps": 12,
        },
        "quality_profiles": {
            "speed": {
                "description": "Fast baseline profile (1 seed per shot)",
                "is_default": True,
                "default_seeds_count": 1,
                "key_shot_seeds_count": 1,
                "max_rework_per_shot": 1,
                "generation_overrides": {"steps": 12, "lora_turbo_strength": 0.75},
            },
            "standard": {
                "description": "Standard profile (2 seeds on key shots)",
                "is_default": False,
                "default_seeds_count": 1,
                "key_shot_seeds_count": 2,
                "max_rework_per_shot": 2,
                "generation_overrides": {"steps": 12, "lora_turbo_strength": 0.75},
            },
            "quality": {
                "status": "uncalibrated",
                "uncalibrated": True,
                "description": "Uncalibrated quality profile falling back to speed defaults",
                "default_seeds_count": 1,
                "key_shot_seeds_count": 2,
                "max_rework_per_shot": 2,
                "generation_overrides": {},
            },
        },
        "input_assets": {
            "comfy_input_dir": "/content/ComfyUI/input",
            "images": {
                "A": {
                    "filename": "01-host-portrait.jpg",
                    "expected_resolution": "1440x2560",
                    "role": "Host portrait reference",
                    "sha256": "<SHA256_PLACEHOLDER>",
                    "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                },
                "SCENE": {
                    "filename": "02-studio-counter-scene.jpg",
                    "expected_resolution": "1440x2560",
                    "role": "Warm studio counter environment reference",
                    "sha256": "<SHA256_PLACEHOLDER>",
                    "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                },
            },
            "voice_seeds": {
                "A": {
                    "filename": "role_a_seed.wav",
                    "speaker": "A",
                    "role": "Host self-anchored voice seed",
                    "sha256": "<SHA256_PLACEHOLDER>",
                    "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                }
            },
        },
        "shots": [
            {
                "shot_id": "S1",
                "stage": "step1_anchor",
                "is_key_shot": True,
                "description": "Opening host medium close-up",
                "speaker": "A",
                "frames": 124,
                "seeds": [2026010101, 2026010102],
                "ref_images": ["01-host-portrait.jpg", "02-studio-counter-scene.jpg"],
                "ref_audios": [],
                "prompt": (
                    "Shot framing: MCU.\n\n"
                    "detailed_description: Host faces camera warmly. <d>[English]Shot 1 ok.</d>\n\n"
                    "overall_soundscape: Quiet indoor room tone."
                ),
            },
            {
                "shot_id": "S2",
                "stage": "step2_anchored",
                "is_key_shot": False,
                "description": "Closing host call-to-action shot",
                "speaker": "A",
                "frames": 124,
                "seeds": [2026010103],
                "ref_images": ["01-host-portrait.jpg", "02-studio-counter-scene.jpg"],
                "ref_audios": ["role_a_seed.wav"],
                "prompt": (
                    "Shot framing: MCU.\n\n"
                    "detailed_description: Host smiles toward lens. <d>[English]Shot 2 ok.</d>\n\n"
                    "overall_soundscape: Quiet indoor room tone."
                ),
            },
        ],
    }


def _build_synthetic_h3_dir(base_dir: Path) -> Path:
    """Create a self-contained temp pipeline directory with runnable 0-CCU stubs and sample configs."""
    h3_dir = base_dir / "_synth_h3"
    h3_dir.mkdir(parents=True, exist_ok=True)

    # Runnable verify-config stub
    (h3_dir / "g4_bootstrap_and_comfy.py").write_text(
        """import json, sys
from pathlib import Path

args = sys.argv[1:]
cfg_path = None
for i, tok in enumerate(args):
    if tok == "--config" and i + 1 < len(args):
        cfg_path = args[i + 1]
if not cfg_path or not Path(cfg_path).is_file():
    print("missing --config", file=sys.stderr)
    sys.exit(1)
data = json.loads(Path(cfg_path).read_text(encoding="utf-8-sig"))
shots = data.get("shots")
if not isinstance(shots, list) or not shots:
    print("invalid shots", file=sys.stderr)
    sys.exit(1)
pid = str(data.get("project_id") or "")
if pid in ("sample-01-neon-skyline", "neon-skyline-v2"):
    expected = [158, 226, 124, 158, 90, 73, 243, 294, 73, 260, 192, 311]
    actual = [int(s.get("frames") or 0) for s in shots]
    if actual != expected:
        print(f"frame mismatch for locked demo project_id {pid}: {actual} != {expected}", file=sys.stderr)
        sys.exit(1)
print("VERIFY_CONFIG_OK")
""",
        encoding="utf-8",
    )

    # Runnable --dry-run workflow compiler stub
    (h3_dir / "run_video_pipeline.py").write_text(
        """import json, sys
from pathlib import Path

args = sys.argv[1:]
cfg_path = None
out_root = None
for i, tok in enumerate(args):
    if tok == "--config" and i + 1 < len(args):
        cfg_path = args[i + 1]
    elif tok == "--output-root" and i + 1 < len(args):
        out_root = args[i + 1]
if not cfg_path or not Path(cfg_path).is_file():
    print("missing --config", file=sys.stderr)
    sys.exit(1)
data = json.loads(Path(cfg_path).read_text(encoding="utf-8-sig"))
shots = data.get("shots") or []
if not shots:
    print("empty shots", file=sys.stderr)
    sys.exit(1)
if out_root:
    out_dir = Path(out_root) / "dry_run"
    out_dir.mkdir(parents=True, exist_ok=True)
    for s in shots:
        sid = str(s.get("shot_id") or "S1")
        sdir = out_dir / sid
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / f"{sid}_workflow.json").write_text(
            json.dumps({"shot_id": sid, "frames": s.get("frames", 0)}, sort_keys=True),
            encoding="utf-8",
        )
print("DRY_RUN_OK")
""",
        encoding="utf-8",
    )

    (h3_dir / "orchestrate_g4.py").write_text("# synthetic orchestrator stub\n", encoding="utf-8")

    # 1) template_project_config.json
    tpl_cfg = _build_default_template_cfg()
    (h3_dir / "template_project_config.json").write_text(
        json.dumps(tpl_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 2) template_flash_config.json
    flash_cfg = copy.deepcopy(tpl_cfg)
    flash_cfg["project_id"] = "template-flash-2shots-v1"
    flash_cfg["title"] = "Flash 2-Shot Standard Template"
    flash_cfg["pipeline_mode"] = "flash"
    (h3_dir / "template_flash_config.json").write_text(
        json.dumps(flash_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 3) demo_config.json (placeholder assets for warn-pass / real-mode gate test)
    demo_cfg = copy.deepcopy(tpl_cfg)
    demo_cfg["project_id"] = "sample-02-studio-demo"
    demo_cfg["title"] = "Sample Studio Demo Project"
    (h3_dir / "demo_config.json").write_text(
        json.dumps(demo_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 4) neon_skyline_config.json (legacy config without quality_profiles, 12 shots matching locked frame sequence)
    skyline_shots: list[dict[str, Any]] = []
    for idx, f_cnt in enumerate(_EXPECTED_DEMO_TRAILER_FRAMES, start=1):
        sid = f"S{idx}"
        # S3 has 15 spoken chars so 124 frames is over-speed while upgrading to 141 frames passes
        line = "Walk Neon City now." if sid == "S3" else "Go now."
        skyline_shots.append(
            {
                "shot_id": sid,
                "is_key_shot": idx == 1,
                "description": f"Neon Skyline shot {sid}",
                "speaker": "A" if idx % 2 == 1 else "B",
                "frames": f_cnt,
                "seeds": [20260100 + idx],
                "ref_images": [
                    "01-traveler-portrait.jpg",
                    "02-host-portrait.jpg",
                    "03-skyline-walkway.jpg",
                ],
                "ref_audios": ["role_a_seed.wav" if idx % 2 == 1 else "role_b_seed.wav"],
                "prompt": (
                    f"Shot framing: MS {sid}.\n\n"
                    f"detailed_description: Subject walks along neon bridge. <d>[English]{line}</d>\n\n"
                    "overall_soundscape: Soft city night ambience."
                ),
            }
        )
    skyline_cfg = {
        "project_id": DEMO_TRAILER_PROJECT_ID,
        "title": "Neon Skyline 12-Shot Demo Trailer",
        "pipeline_mode": "dialogue_2p_photorealistic_ref2va",
        "generation_defaults": {"width": 768, "height": 1344, "fps": 24, "steps": 12},
        "input_assets": {
            "images": {
                "A": {
                    "filename": "01-traveler-portrait.jpg",
                    "sha256": "<SHA256_PLACEHOLDER>",
                    "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                },
                "B": {
                    "filename": "02-host-portrait.jpg",
                    "sha256": "<SHA256_PLACEHOLDER>",
                    "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                },
                "SCENE": {
                    "filename": "03-skyline-walkway.jpg",
                    "sha256": "<SHA256_PLACEHOLDER>",
                    "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                },
            },
            "voice_seeds": {
                "A": {
                    "filename": "role_a_seed.wav",
                    "speaker": "A",
                    "sha256": "<SHA256_PLACEHOLDER>",
                    "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                },
                "B": {
                    "filename": "role_b_seed.wav",
                    "speaker": "B",
                    "sha256": "<SHA256_PLACEHOLDER>",
                    "drive_file_id": "<DRIVE_FILE_ID_PLACEHOLDER>",
                },
            },
        },
        "shots": skyline_shots,
    }
    (h3_dir / "neon_skyline_config.json").write_text(
        json.dumps(skyline_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return h3_dir


def _resolve_or_synth_h3_dir(tmp_path: Path) -> Path:
    real_h3 = Path(resolve_h3_dir())
    if (real_h3 / "run_video_pipeline.py").is_file() and (real_h3 / "g4_bootstrap_and_comfy.py").is_file():
        return real_h3
    return _build_synthetic_h3_dir(tmp_path)


class _MemoryDB:
    """Fallback in-memory DB used only if db.DB lacks task CRUD methods."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._runs: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []

    def create_task(self, fields: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            row = copy.deepcopy(fields)
            self._tasks[row["id"]] = row
            return copy.deepcopy(row)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._tasks.get(task_id)
            return copy.deepcopy(row) if row else None

    def list_tasks(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = [copy.deepcopy(r) for r in self._tasks.values()]
            if status:
                rows = [r for r in rows if r.get("status") == status]
            rows.sort(key=lambda r: (int(r.get("queue_order") or 0), str(r.get("created_at") or "")))
            return rows

    def update_task(self, task_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            row = self._tasks.get(task_id)
            if not row:
                return None
            row.update(copy.deepcopy(fields))
            return copy.deepcopy(row)

    def delete_task(self, task_id: str) -> None:
        with self._lock:
            self._tasks.pop(task_id, None)

    def reorder_tasks(self, ordered_ids: list[str]) -> None:
        with self._lock:
            for idx, tid in enumerate(ordered_ids, start=1):
                if tid in self._tasks:
                    self._tasks[tid]["queue_order"] = idx

    def create_task_run(self, fields: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            row = copy.deepcopy(fields)
            self._runs[row["id"]] = row
            return copy.deepcopy(row)

    def get_task_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._runs.get(run_id)
            return copy.deepcopy(row) if row else None

    def update_task_run(self, run_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            row = self._runs.get(run_id)
            if not row:
                return None
            row.update(copy.deepcopy(fields))
            return copy.deepcopy(row)

    def get_latest_task_run(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            matched = [r for r in self._runs.values() if r.get("task_id") == task_id]
            if not matched:
                return None
            matched.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
            return copy.deepcopy(matched[0])

    def log_event(self, event_type: str, message: str, detail: Any = None) -> None:
        with self._lock:
            self.events.append({"event_type": event_type, "message": message, "detail": detail})


class _FakePower:
    def __init__(self, *, active: bool = False) -> None:
        self.active = active
        self.registered: list[dict[str, Any]] = []
        self.post_stop_calls: list[dict[str, Any]] = []
        self.approved_provider = None
        self.run_callback = None

    def has_active_sessions(self) -> bool:
        return self.active

    def register_task_session(
        self,
        session_name: str,
        accelerator: str = "G4",
        max_minutes: float = 90.0,
        sessions_config_path: str | None = None,
        pre_balance_ccu: float | None = None,
        project_title: str | None = None,
        *,
        endpoint: str | None = None,
        started_at: str | None = None,
    ) -> dict[str, Any]:
        rec = {
            "session_name": session_name,
            "accelerator": accelerator,
            "max_minutes": max_minutes,
            "sessions_config_path": sessions_config_path,
            "pre_balance_ccu": pre_balance_ccu,
            "project_title": project_title,
            "endpoint": endpoint,
            "started_at": started_at,
        }
        self.registered.append(rec)
        return rec

    def schedule_task_post_stop_ledger(
        self,
        session_name: str,
        pre_balance_ccu: float | None = None,
        project_title: str | None = None,
        accelerator: str = "G4",
        reason: str = "task_finished",
        *,
        endpoint: str | None = None,
        started_at: str | None = None,
        wait_sec: float | None = None,
    ) -> dict[str, Any]:
        rec = {
            "check_id": len(self.post_stop_calls) + 1,
            "session_name": session_name,
            "pre_balance_ccu": pre_balance_ccu,
            "project_title": project_title,
            "accelerator": accelerator,
            "reason": reason,
            "endpoint": endpoint,
            "started_at": started_at,
            "wait_sec": wait_sec,
        }
        self.post_stop_calls.append(rec)
        return rec

    def set_approved_tasks_provider(self, fn: Any) -> None:
        self.approved_provider = fn

    def set_run_approved_tasks_callback(self, fn: Any) -> None:
        self.run_callback = fn


class _FakeColab:
    def __init__(self, balance_ccu: float = 88.5) -> None:
        self.balance_ccu = balance_ccu
        self.exec_calls: list[dict[str, Any]] = []
        self.sessions_list: list[SessionInfo] = []

    def usage(self) -> UsageInfo:
        return UsageInfo(
            balance_ccu=self.balance_ccu,
            reported_rate_ccu_per_hour=10.05,
            assignments=0,
            source="fake",
            raw="",
        )

    def sessions(self) -> list[SessionInfo]:
        return list(self.sessions_list)

    def exec_file(
        self,
        session_name: str,
        script_path: str,
        remote_timeout_sec: int = 120,
        env_vars: dict[str, str] | None = None,
        timeout_sec: float = 150,
    ) -> str:
        self.exec_calls.append(
            {
                "session_name": session_name,
                "script_path": script_path,
                "remote_timeout_sec": remote_timeout_sec,
            }
        )
        return "REMOTE_ACTIVE_TASKS_INTERRUPTED"


def _make_db(tmp_path: Path) -> Any:
    db_path = tmp_path / "panel_test.sqlite"
    if hasattr(db_mod.DB, "create_task") and hasattr(db_mod.DB, "create_task_run"):
        return db_mod.DB(str(db_path))
    return _MemoryDB()


def _make_manager(
    tmp_path: Path,
    *,
    power: Any = None,
    colab_adapter: Any = None,
    runner_mode: str = "mock",
    mock_shot_delay_sec: float = 0.05,
    subprocess_runner: Any = None,
    popen_factory: Any = None,
) -> tuple[TaskManager, Any, _FakePower]:
    db = _make_db(tmp_path)
    pwr = power if power is not None else _FakePower()
    data_dir = tmp_path / "data"
    h3_dir = _resolve_or_synth_h3_dir(tmp_path)
    panel_cfg: dict[str, Any] = {
        "repo_root": str(REPO_ROOT),
        "h3_dir": str(h3_dir),
    }
    demo_candidate = h3_dir / "demo_config.json"
    if demo_candidate.is_file():
        panel_cfg["sample_demo_config"] = str(demo_candidate)

    mgr = TaskManager(
        db,
        pwr,
        panel_config=panel_cfg,
        data_dir=data_dir,
        repo_root=REPO_ROOT,
        h3_dir=h3_dir,
        colab_adapter=colab_adapter,
        runner_mode=runner_mode,
        mock_shot_delay_sec=mock_shot_delay_sec,
        subprocess_runner=subprocess_runner,
        popen_factory=popen_factory,
    )
    return mgr, db, pwr


def _prepare_valid_cfg(tmp_path: Path, *, placeholder: bool = False) -> tuple[dict[str, Any], Path]:
    tpl_path = Path(resolve_h3_dir()) / "template_project_config.json"
    if tpl_path.is_file():
        base_cfg = json.loads(tpl_path.read_text(encoding="utf-8-sig"))
    else:
        base_cfg = _build_default_template_cfg()
    cfg = copy.deepcopy(base_cfg)
    cfg["project_id"] = "unit-test-proj"
    cfg["title"] = "Unit Test Short Film"

    # Ensure template shots comply with speed formula (<=3.6 chars/sec after 1.05s margin)
    for idx, s in enumerate(cfg.get("shots") or []):
        s["frames"] = 124
        s["prompt"] = write_dialogue_to_prompt(s.get("prompt", ""), f"Shot {idx + 1} ok.", "[English]")

    asset_dir = tmp_path / "sample_assets"
    asset_dir.mkdir(parents=True, exist_ok=True)
    voice_dir = asset_dir / "voice"
    voice_dir.mkdir(parents=True, exist_ok=True)

    for key, info in (cfg.get("input_assets", {}).get("images") or {}).items():
        if not isinstance(info, dict):
            continue
        fn = info["filename"]
        (asset_dir / fn).write_bytes(b"fake-png-bytes")
        if not placeholder:
            info["sha256"] = "a" * 64
            info["drive_file_id"] = f"drive_img_{key}"

    for key, info in (cfg.get("input_assets", {}).get("voice_seeds") or {}).items():
        if not isinstance(info, dict):
            continue
        fn = info["filename"]
        (voice_dir / fn).write_bytes(b"RIFF0000WAVEfmt ")
        if not placeholder:
            info["sha256"] = "b" * 64
            info["drive_file_id"] = f"drive_aud_{key}"

    return cfg, asset_dir


# ----------------------------------------------------------------------
# 1. Storyboard calculator & <d>[English]...</d> extraction/write-back
# ----------------------------------------------------------------------
def test_storyboard_valid_frames_and_char_counting() -> None:
    assert valid_frames(0) == 5
    assert valid_frames(1) == 22
    assert valid_frames(2) == 39
    assert valid_frames(4) == 73

    for v in (5, 22, 39, 56, 73, 90, 107):
        assert is_valid_frames(v) is True
    for bad in (-5, 0, 4, 6, 21, 23, 72, 73.0, True, False, "73", None):
        assert is_valid_frames(bad) is False

    with pytest.raises(TaskError) as exc_info:
        valid_frames(-1)
    assert exc_info.value.status_code == 422

    # Strips [English] / [Mandarin] tags, whitespace, and punctuation
    assert count_spoken_chars("[English]Hello, world! ") == 10
    assert count_spoken_chars("[English]Hello, world! 123") == 13
    assert count_spoken_chars("") == 0


def test_storyboard_speed_formula_and_recommended_frames() -> None:
    # 39 frames = 1.625s; effective_speak_sec = 0.575s -> 0.58s
    # 3 chars needs 3/3.6 + 1.05 = 1.8833s > 1.625s -> over_speed=True, rec=56
    m_over = compute_shot_metrics(39, "[English]Run!")
    assert m_over["char_count"] == 3
    assert m_over["effective_speak_sec"] == pytest.approx(0.575, abs=0.01)
    assert m_over["over_speed"] is True
    assert is_valid_frames(m_over["recommended_frames"])
    assert m_over["recommended_frames"] == 56

    # 73 frames = 3.0417s -> max chars <= (3.0417 - 1.05) * 3.6 = 7.17 -> 7 ok, 8 over
    m_ok = compute_shot_metrics(73, "Run away.")
    assert m_ok["char_count"] == 7
    assert m_ok["over_speed"] is False
    assert m_ok["recommended_frames"] <= 73

    m_8 = compute_shot_metrics(73, "Stop here.")
    assert m_8["char_count"] == 8
    assert m_8["over_speed"] is True
    assert m_8["recommended_frames"] == 90

    # Silent shot: N=0 never over_speed
    m_silent = compute_shot_metrics(5, "")
    assert m_silent["char_count"] == 0
    assert m_silent["over_speed"] is False
    assert m_silent["effective_speak_sec"] == 0.1


def test_dialogue_extract_and_write_back_roundtrip() -> None:
    prompt = (
        "Shot framing: MS. Style: live-action.\n\n"
        "detailed_description: Woman turns slowly. <d>[English]Are you sure?</d> Keep framing steady.\n\n"
        "overall_soundscape: Wind."
    )
    dlg, tag = extract_shot_dialogue({"prompt": prompt})
    assert dlg == "Are you sure?"
    assert tag == "[English]"

    updated = write_dialogue_to_prompt(prompt, "Follow me now!", "[English]")
    assert "<d>[English]Follow me now!</d>" in updated
    assert "overall_soundscape: Wind." in updated
    assert "Are you sure" not in updated

    # Clearing dialogue removes <d> block cleanly
    cleared = write_dialogue_to_prompt(updated, "", "[English]")
    assert "<d>" not in cleared
    dlg2, _ = extract_shot_dialogue({"prompt": cleared})
    assert dlg2 == ""

    # Adding dialogue back into prompt without <d> puts it before overall_soundscape
    readded = write_dialogue_to_prompt(cleared, "Watch out.", "[English]")
    assert "<d>[English]Watch out.</d>" in readded
    assert readded.index("<d>[English]Watch out.</d>") < readded.index("overall_soundscape:")


# ----------------------------------------------------------------------
# 2. Templates, CRUD, UTF-8 without BOM, Filter & Reorder
# ----------------------------------------------------------------------
def test_list_templates_and_create_task_sources_and_utf8_no_bom(tmp_path: Path) -> None:
    mgr, _db, _pwr = _make_manager(tmp_path)
    tpl_res = mgr.list_templates()
    names = {t["filename"] for t in tpl_res["templates"]}
    assert "template_project_config.json" in names
    assert "template_flash_config.json" in names
    assert "neon_skyline_config.json" in names
    assert "demo_config.json" in names

    # 1) Create from template
    t1 = mgr.create_task({"source_type": "template", "title": "Template Task A"})["task"]
    assert t1["status"] == "draft"
    cfg_bytes = Path(t1["config_path"]).read_bytes()
    assert not cfg_bytes.startswith(b"\xef\xbb\xbf")  # strictly UTF-8 without BOM
    assert "Template Task A" in cfg_bytes.decode("utf-8")

    # 2) Create from existing with explicit small local assets directory
    cfg, asset_dir = _prepare_valid_cfg(tmp_path)
    src_cfg_file = tmp_path / "custom_existing_config.json"
    src_cfg_file.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8-sig")
    t2_res = mgr.create_task(
        {
            "source_type": "existing",
            "config_path": str(src_cfg_file),
            "assets_source_dir": str(asset_dir),
            "title": "Local Copy Task B",
            "profile": "standard",
        }
    )
    t2 = t2_res["task"]
    assert t2["profile"] == "standard"
    assert len(t2_res["copied_assets"]) >= 1
    assert (Path(t2["assets_dir"]) / Path(t2_res["copied_assets"][0])).is_file()

    # 3) Create from import (valid & invalid)
    with pytest.raises(TaskError) as bad_json:
        mgr.create_task({"source_type": "import", "config_json": "{broken"})
    assert bad_json.value.status_code == 422

    with pytest.raises(TaskError) as missing_shots:
        mgr.create_task({"source_type": "import", "config_json": {"input_assets": {}, "quality_profiles": {}}})
    assert missing_shots.value.status_code == 422

    t3 = mgr.create_task({"source_type": "import", "config_json": cfg, "title": "Imported Task C"})["task"]
    assert not Path(t3["config_path"]).read_bytes().startswith(b"\xef\xbb\xbf")

    # Filter & reorder
    listed = mgr.list_tasks("draft")
    assert listed["summary"]["total"] == 3
    assert listed["summary"]["draft"] == 3
    assert [t["id"] for t in listed["tasks"]] == [t1["id"], t2["id"], t3["id"]]

    reordered = mgr.reorder_tasks([t3["id"], t1["id"], t2["id"]])
    assert [t["id"] for t in reordered["tasks"]] == [t3["id"], t1["id"], t2["id"]]


# ----------------------------------------------------------------------
# 3. Storyboard Edit Validation & Config Modification Invalidation
# ----------------------------------------------------------------------
def test_update_task_config_validates_and_invalidates_self_check_and_approval(tmp_path: Path) -> None:
    mgr, _db, _pwr = _make_manager(tmp_path)
    cfg, asset_dir = _prepare_valid_cfg(tmp_path)
    t_res = mgr.create_task(
        {
            "source_type": "import",
            "config_json": cfg,
            "assets_source_dir": str(asset_dir),
            "title": "Edit Invalidation Check",
        }
    )
    task_id = t_res["task"]["id"]

    # Pass self check & approve first
    sc = mgr.run_self_check(task_id)
    assert sc["self_check"]["passed"] is True
    app = mgr.approve_task(task_id, {"ccu_cap": 15.0})
    assert app["task"]["status"] == "approved"

    detail = mgr.get_task_detail(task_id)
    assert len(detail["shots"]) >= 1
    first_shot = copy.deepcopy(detail["shots"][0])

    # Reject non-17k+5 frames
    bad_shot_frames = {**first_shot, "frames": 72}
    with pytest.raises(TaskError) as exc_frames:
        mgr.update_task_config(task_id, {"shots": [bad_shot_frames]})
    assert exc_frames.value.status_code == 422

    # Reject >3 ref_images
    bad_shot_imgs = {**first_shot, "ref_images": ["a.png", "b.png", "c.png", "d.png"]}
    with pytest.raises(TaskError) as exc_imgs:
        mgr.update_task_config(task_id, {"shots": [bad_shot_imgs]})
    assert exc_imgs.value.status_code == 422

    # Valid edit syncs <d>[English]...</d>, recomputes sha256, clears self_check & approval
    old_sha = detail["task"]["config_sha256"]
    edited_shot = {**first_shot, "frames": 90, "dialogue_text": "Let us go!"}
    new_detail = mgr.update_task_config(task_id, {"title": "Updated Title", "shots": [edited_shot]})

    assert new_detail["task"]["status"] == "draft"
    assert new_detail["task"]["self_check_passed"] is False
    assert new_detail["task"]["config_sha256"] != old_sha
    assert new_detail["approval"]["valid"] is False
    assert new_detail["approval"]["invalid_reason"] == "config_modified"
    assert "<d>[English]Let us go!</d>" in new_detail["shots"][0]["prompt"]


# ----------------------------------------------------------------------
# 4. Pre-Run 0-CCU Self-Check (Pass / Warn / Fail Cases)
# ----------------------------------------------------------------------
def test_self_check_real_subprocesses_pass_warn_and_fail(tmp_path: Path) -> None:
    mgr, _db, _pwr = _make_manager(tmp_path)

    # Case A: broken/undefined asset ref -> assets fail -> self_check_failed
    broken_cfg, broken_assets = _prepare_valid_cfg(tmp_path)
    broken_cfg["shots"][0]["ref_images"] = ["not_in_input_assets.png"]
    t_broken = mgr.create_task(
        {
            "source_type": "import",
            "config_json": broken_cfg,
            "assets_source_dir": str(broken_assets),
            "title": "Broken Asset Ref Test",
        }
    )["task"]
    sc_fail = mgr.run_self_check(t_broken["id"])
    assert sc_fail["self_check"]["items"]["assets"]["status"] == "fail"
    assert sc_fail["self_check"]["items"]["assets"]["broken_asset_refs"]
    assert "not_in_input_assets.png" in sc_fail["self_check"]["items"]["assets"]["detail"]
    assert sc_fail["self_check"]["passed"] is False
    assert sc_fail["task"]["status"] == "self_check_failed"

    # Case B: demo_config.json from resolve_sample_demo_config()
    # with missing local assets -> assets warn -> pass! (and real start_run still blocks 422)
    demo_cfg_path = Path(resolve_sample_demo_config(mgr.panel_config))
    if not demo_cfg_path.is_file():
        demo_cfg_path = mgr.h3_dir / "demo_config.json"
    demo_cfg = json.loads(demo_cfg_path.read_text(encoding="utf-8-sig"))
    for s in demo_cfg.get("shots") or []:
        # Ensure storyboard shots obey <=3.6 chars/sec after 1.05s margin while keeping placeholder metadata
        s["frames"] = max(int(s.get("frames") or 0), 328)
    t_demo = mgr.create_task(
        {"source_type": "import", "config_json": demo_cfg, "title": "Demo Missing Local Assets Self-Check"}
    )["task"]
    sc_warn = mgr.run_self_check(t_demo["id"])
    assert sc_warn["self_check"]["items"]["verify_config"]["status"] == "pass"
    assert sc_warn["self_check"]["items"]["dry_run"]["status"] == "pass"
    assert sc_warn["self_check"]["items"]["storyboard"]["status"] == "pass"
    assert sc_warn["self_check"]["items"]["assets"]["status"] == "warn"
    assert "Place required files in local assets/ before real GPU run" in sc_warn["self_check"]["items"]["assets"]["detail"]
    assert sc_warn["self_check"]["passed"] is True
    assert sc_warn["task"]["status"] == "pending_approval"

    # Also verify real-mode start_run rejects missing local assets even after self_check passed with warn
    mgr_real, _db_r, _pwr_r = _make_manager(tmp_path / "real_gate", runner_mode="real")
    t_demo_real = mgr_real.create_task(
        {"source_type": "import", "config_json": demo_cfg, "title": "Demo Real GPU Asset Gate"}
    )["task"]["id"]
    sc_real_warn = mgr_real.run_self_check(t_demo_real)
    assert sc_real_warn["self_check"]["passed"] is True
    assert sc_real_warn["self_check"]["items"]["assets"]["status"] == "warn"
    mgr_real.approve_task(t_demo_real, {"ccu_cap": 15.0})
    with pytest.raises(TaskError) as exc_demo_real:
        mgr_real.start_run(t_demo_real, wait=True)
    assert exc_demo_real.value.code == "missing_local_assets"
    assert exc_demo_real.value.status_code == 422

    # Case C: Over-speed shot -> storyboard fail -> self_check_failed
    cfg, asset_dir = _prepare_valid_cfg(tmp_path)
    cfg["shots"][0]["frames"] = 39  # 1.625s
    cfg["shots"][0]["prompt"] = write_dialogue_to_prompt(
        cfg["shots"][0]["prompt"], "This dialogue clearly exceeds the spoken rate limit.", "[English]"
    )
    t_fast = mgr.create_task(
        {"source_type": "import", "config_json": cfg, "assets_source_dir": str(asset_dir), "title": "Overspeed Test"}
    )["task"]
    sc_fast = mgr.run_self_check(t_fast["id"])
    assert sc_fast["self_check"]["items"]["storyboard"]["status"] == "fail"
    assert sc_fast["self_check"]["passed"] is False
    assert sc_fast["task"]["status"] == "self_check_failed"

    # Case D: Legacy config without quality_profiles (neon_skyline_config.json) works end-to-end
    t_sky = mgr.create_task(
        {
            "source_type": "existing",
            "config_path": "neon_skyline_config.json",
            "shots_selection": "S6,S7,S8",
            "title": "Neon Skyline Legacy Profile Compat",
        }
    )["task"]
    sky_detail = mgr.get_task_detail(t_sky["id"])
    sky_saved_cfg = json.loads(Path(sky_detail["task"]["config_path"]).read_text(encoding="utf-8"))
    assert "quality_profiles" not in sky_saved_cfg
    # Update task metadata without modifying locked frame sequence
    upd_sky = mgr.update_task_config(
        t_sky["id"],
        {"title": "Neon Skyline S6-S10", "shots_selection": "S6,S7,S8,S10"},
    )
    assert upd_sky["task"]["status"] == "draft"
    sc_sky_warn = mgr.run_self_check(t_sky["id"])
    assert sc_sky_warn["self_check"]["items"]["verify_config"]["status"] == "pass"
    assert sc_sky_warn["self_check"]["items"]["dry_run"]["status"] == "pass"
    assert sc_sky_warn["self_check"]["items"]["storyboard"]["status"] == "pass"
    assert sc_sky_warn["self_check"]["items"]["assets"]["status"] == "warn"
    assert sc_sky_warn["self_check"]["passed"] is True
    assert sc_sky_warn["task"]["status"] == "pending_approval"

    # Copy required local assets into task assets_dir -> assets turns pass!
    sky_assets_dir = Path(sky_detail["task"]["assets_dir"])
    sky_assets_dir.mkdir(parents=True, exist_ok=True)
    (sky_assets_dir / "voice").mkdir(parents=True, exist_ok=True)
    for info in (sky_saved_cfg.get("input_assets", {}).get("images") or {}).values():
        if isinstance(info, dict) and info.get("filename"):
            (sky_assets_dir / info["filename"]).write_bytes(b"fake-jpg")
    for info in (sky_saved_cfg.get("input_assets", {}).get("voice_seeds") or {}).values():
        if isinstance(info, dict) and info.get("filename"):
            (sky_assets_dir / "voice" / info["filename"]).write_bytes(b"RIFF0000WAVE")
    sc_sky_pass = mgr.run_self_check(t_sky["id"])
    assert sc_sky_pass["self_check"]["items"]["assets"]["status"] == "pass"
    assert sc_sky_pass["self_check"]["passed"] is True

    # Also verify editing frames on sample-01-neon-skyline auto-derives project_id
    # (so S3 upgraded 124 -> 141 frames passes verify-config & dry-run without locked frame error)
    t_custom = mgr.create_task(
        {
            "source_type": "existing",
            "config_path": "neon_skyline_config.json",
            "shots_selection": "S3,S6",
            "title": "Neon Skyline S3 Upgrade Auto-Derive",
        }
    )["task"]
    # Saving shots without changing frames keeps original project_id
    keep_shots = mgr.get_task_detail(t_custom["id"])["shots"]
    mgr.update_task_config(t_custom["id"], {"shots": keep_shots})
    kept_cfg = json.loads(Path(t_custom["config_path"]).read_text(encoding="utf-8"))
    assert kept_cfg["project_id"] == DEMO_TRAILER_PROJECT_ID

    # Modifying S3 frames auto-renames project_id and passes 0-CCU self-check
    keep_shots[2]["frames"] = 141  # S3: 15 chars -> <=3.6 chars/sec at 141 frames
    mgr.update_task_config(t_custom["id"], {"shots": keep_shots})
    derived_cfg = json.loads(Path(t_custom["config_path"]).read_text(encoding="utf-8"))
    assert derived_cfg["project_id"] == f"{DEMO_TRAILER_PROJECT_ID}-{t_custom['id'][-6:]}"
    sc_custom = mgr.run_self_check(t_custom["id"])
    assert sc_custom["self_check"]["items"]["verify_config"]["status"] == "pass"
    assert sc_custom["self_check"]["items"]["dry_run"]["status"] == "pass"
    assert sc_custom["self_check"]["items"]["storyboard"]["status"] == "pass"
    assert sc_custom["self_check"]["items"]["assets"]["status"] == "warn"
    assert sc_custom["self_check"]["passed"] is True

    # Legacy alias neon-skyline-v2 is also recognized for auto-derivation
    legacy_alias_cfg = copy.deepcopy(sky_saved_cfg)
    legacy_alias_cfg["project_id"] = "neon-skyline-v2"
    t_alias = mgr.create_task(
        {"source_type": "import", "config_json": legacy_alias_cfg, "shots_selection": "S6", "title": "Legacy Alias Derive Test"}
    )["task"]
    alias_shots = mgr.get_task_detail(t_alias["id"])["shots"]
    alias_shots[5]["frames"] = 90
    mgr.update_task_config(t_alias["id"], {"shots": alias_shots})
    alias_saved = json.loads(Path(t_alias["config_path"]).read_text(encoding="utf-8"))
    assert alias_saved["project_id"] == f"neon-skyline-v2-{t_alias['id'][-6:]}"


# ----------------------------------------------------------------------
# 5. Single-Task Approval Guardrails
# ----------------------------------------------------------------------
def test_single_task_approval_guardrails(tmp_path: Path) -> None:
    mgr, _db, _pwr = _make_manager(tmp_path)
    cfg, asset_dir = _prepare_valid_cfg(tmp_path)
    task_id = mgr.create_task(
        {"source_type": "import", "config_json": cfg, "assets_source_dir": str(asset_dir), "title": "Approval Guardrails"}
    )["task"]["id"]

    # Reject before self check
    with pytest.raises(TaskError) as exc_sc:
        mgr.approve_task(task_id, {"ccu_cap": 10.0})
    assert exc_sc.value.status_code == 422
    assert exc_sc.value.code == "self_check_required"

    # Reject batch task_ids
    with pytest.raises(TaskError) as exc_batch:
        mgr.approve_task(task_id, {"task_ids": [task_id], "ccu_cap": 10.0})
    assert exc_batch.value.status_code == 422

    # Pass self check
    assert mgr.run_self_check(task_id)["self_check"]["passed"] is True

    # Reject invalid ccu_cap values
    for bad_cap in (None, 0, -5, True, False, "10", float("nan"), float("inf")):
        with pytest.raises(TaskError) as exc_cap:
            mgr.approve_task(task_id, {"ccu_cap": bad_cap})
        assert exc_cap.value.status_code == 422
        assert exc_cap.value.code == "invalid_ccu_cap"

    # Over 30 CCU requires explicit confirmed_over_30=True
    with pytest.raises(TaskError) as exc_over30:
        mgr.approve_task(task_id, {"ccu_cap": 35.0})
    assert exc_over30.value.status_code == 422
    assert exc_over30.value.code == "over_30_confirmation_required"

    with pytest.raises(TaskError) as exc_over30_str:
        mgr.approve_task(task_id, {"ccu_cap": 35.0, "confirmed_over_30": "yes"})
    assert exc_over30_str.value.code == "over_30_confirmation_required"

    ok_res = mgr.approve_task(task_id, {"ccu_cap": 35.0, "confirmed_over_30": True})
    assert ok_res["task"]["status"] == "approved"
    assert ok_res["approval"]["ccu_cap"] == 35.0
    assert ok_res["approval"]["confirmed_over_30"] is True


# ----------------------------------------------------------------------
# 6. Run Execution (Mock & Fake-Real), Pause-After-Shot, Abort, Conflict
# ----------------------------------------------------------------------
def test_mock_run_complete_pause_after_shot_abort_and_single_consume(tmp_path: Path) -> None:
    mgr, _db, _pwr = _make_manager(tmp_path, runner_mode="mock", mock_shot_delay_sec=0.06)
    cfg, asset_dir = _prepare_valid_cfg(tmp_path)
    # Ensure at least 2 shots
    if len(cfg["shots"]) < 2:
        s2 = copy.deepcopy(cfg["shots"][0])
        s2["shot_id"] = "S02"
        cfg["shots"].append(s2)

    # 6A. Complete full mock run and verify approval is single-use
    t1 = mgr.create_task(
        {"source_type": "import", "config_json": cfg, "assets_source_dir": str(asset_dir), "title": "Mock Complete"}
    )["task"]["id"]
    assert mgr.run_self_check(t1)["self_check"]["passed"] is True
    mgr.approve_task(t1, {"ccu_cap": 15.0})

    done_detail = mgr.start_run(t1, wait=True)
    assert done_detail["task"]["status"] == "completed"
    assert done_detail["last_run"]["status"] == "completed"
    completed = json.loads(done_detail["last_run"]["completed_shots_json"])
    assert completed == [s["shot_id"] for s in cfg["shots"]]

    # Re-running without re-approval is rejected (approval consumed)
    with pytest.raises(TaskError) as exc_consumed:
        mgr.start_run(t1, wait=True)
    assert exc_consumed.value.status_code == 409
    assert exc_consumed.value.code == "approval_already_consumed"

    # 6B. Pause after first shot
    mgr_slow, _db2, _pwr2 = _make_manager(tmp_path / "slow", runner_mode="mock", mock_shot_delay_sec=0.15)
    t2 = mgr_slow.create_task(
        {"source_type": "import", "config_json": cfg, "assets_source_dir": str(asset_dir), "title": "Mock Pause"}
    )["task"]["id"]
    mgr_slow.run_self_check(t2)
    mgr_slow.approve_task(t2, {"ccu_cap": 15.0})

    mgr_slow.start_run(t2, wait=False)
    time.sleep(0.03)
    mgr_slow.pause_after_shot(t2)
    mgr_slow._run_threads[t2].join(timeout=5.0)
    paused_detail = mgr_slow.get_task_detail(t2)
    assert paused_detail["task"]["status"] == "paused"
    paused_shots = json.loads(paused_detail["last_run"]["completed_shots_json"])
    assert paused_shots == [cfg["shots"][0]["shot_id"]]

    # 6C. Immediate abort
    t3 = mgr_slow.create_task(
        {"source_type": "import", "config_json": cfg, "assets_source_dir": str(asset_dir), "title": "Mock Abort"}
    )["task"]["id"]
    mgr_slow.run_self_check(t3)
    mgr_slow.approve_task(t3, {"ccu_cap": 15.0})
    mgr_slow.start_run(t3, wait=False)
    time.sleep(0.03)
    mgr_slow.abort_run(t3)
    mgr_slow._run_threads[t3].join(timeout=5.0)
    aborted_detail = mgr_slow.get_task_detail(t3)
    assert aborted_detail["task"]["status"] == "aborted"


def test_real_mode_guards_popen_log_parsing_pause_and_power_handoff(tmp_path: Path) -> None:
    fake_colab = _FakeColab(balance_ccu=120.5)
    fake_power = _FakePower(active=False)
    captured_cmds: list[list[str]] = []

    class _FakeProc:
        def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
            captured_cmds.append(list(cmd))
            self.pid = 43210
            self.terminated = False
            self._lines = [
                "Creating G4 Colab session [fg-test] ...\n",
                "Bootstrap READY in 12.3s\n",
                "--- Running shots S01,S02\n",
                "[ORCH] QC [S01_s1001]: passed=True, frames=73/73, res=832x480, dur=3.04s\n",
                "[ORCH] QC [S02_s1002]: passed=True, frames=56/56, res=832x480, dur=2.33s\n",
            ]
            self.stdout = self._iter_lines()

        def _iter_lines(self):
            for idx, ln in enumerate(self._lines):
                if idx == 3:
                    time.sleep(0.08)
                yield ln

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            return -15 if self.terminated else 0

    mgr, _db, pwr = _make_manager(
        tmp_path,
        power=fake_power,
        colab_adapter=fake_colab,
        runner_mode="real",
        popen_factory=_FakeProc,
    )

    cfg, asset_dir = _prepare_valid_cfg(tmp_path)
    if len(cfg["shots"]) < 2:
        s2 = copy.deepcopy(cfg["shots"][0])
        s2["shot_id"] = "S02"
        cfg["shots"].append(s2)

    # Guard 1: real mode refuses to start when required local assets are missing
    t_no_asset = mgr.create_task(
        {"source_type": "import", "config_json": cfg, "assets_source_dir": str(asset_dir), "title": "Missing Assets Guard"}
    )["task"]["id"]
    assert mgr.run_self_check(t_no_asset)["self_check"]["passed"] is True
    mgr.approve_task(t_no_asset, {"ccu_cap": 10.0})
    for f in Path(mgr.get_task_detail(t_no_asset)["task"]["assets_dir"]).rglob("*"):
        if f.is_file():
            f.unlink()
    with pytest.raises(TaskError) as exc_missing:
        mgr.start_run(t_no_asset, wait=True)
    assert exc_missing.value.code == "missing_local_assets"

    # Guard 2: refuses when PowerManager reports active session
    t_ok = mgr.create_task(
        {"source_type": "import", "config_json": cfg, "assets_source_dir": str(asset_dir), "title": "Simulated Real Batch"}
    )["task"]["id"]
    assert mgr.run_self_check(t_ok)["self_check"]["passed"] is True
    mgr.approve_task(t_ok, {"ccu_cap": 20.0})
    fake_power.active = True
    with pytest.raises(TaskError) as exc_conflict:
        mgr.start_run(t_ok, wait=True)
    assert exc_conflict.value.code == "active_colab_session_conflict"

    # Run fake-real orchestrator and request pause_after_shot before S01 QC arrives
    fake_power.active = False
    mgr.start_run(t_ok, wait=False)
    time.sleep(0.02)
    mgr.pause_after_shot(t_ok)
    mgr._run_threads[t_ok].join(timeout=5.0)

    detail = mgr.get_task_detail(t_ok)
    assert detail["task"]["status"] == "paused"
    assert json.loads(detail["last_run"]["completed_shots_json"]) == ["S01"]
    assert detail["last_run"]["pre_balance_ccu"] == 120.5

    # Verify CLI flags passed to orchestrate_g4.py
    assert len(captured_cmds) == 1
    cmd_str = " ".join(captured_cmds[0])
    assert "orchestrate_g4.py" in cmd_str
    assert "--post-stop-usage-wait-sec 0" in cmd_str
    assert "--ccu-cap 20.0" in cmd_str

    # Verify remote interrupt, session registration, and post-stop 180s ledger handoff
    assert len(fake_colab.exec_calls) == 1
    assert len(pwr.registered) == 1
    assert len(pwr.post_stop_calls) == 1
    assert pwr.post_stop_calls[0]["pre_balance_ccu"] == 120.5


def test_orchestrator_log_parser_and_app_hygiene() -> None:
    state: dict[str, Any] = {}
    parse_orchestrator_log_line("Running: colab new -s fg-demo-01 --gpu G4", state)
    assert state["session_name"] == "fg-demo-01"
    parse_orchestrator_log_line("Bootstrap READY in 45.2s", state)
    assert state["phase"] == "bootstrap_ready"
    up = parse_orchestrator_log_line(
        "[ORCH] QC [S03_s3001]: passed=True, frames=73/73, res=832x480, dur=3.04s",
        state,
    )
    assert up["qc_completed"]["shot_id"] == "S03"
    assert state["completed_shots"] == ["S03"]

    forbidden = ("CONTRACT" + ".md", "C:" + chr(92) + "Users" + chr(92))
    for rel in ("app/panel/tasks.py", "app/tests/test_tasks.py"):
        raw_bytes = (REPO_ROOT / rel).read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf")
        content = raw_bytes.decode("utf-8")
        for bad in forbidden:
            assert bad not in content


def test_real_sqlite_db_concurrent_run_block_tamper_and_delete(tmp_path: Path) -> None:
    mgr, db, _pwr = _make_manager(tmp_path, runner_mode="mock", mock_shot_delay_sec=0.15)
    assert isinstance(db, db_mod.DB)

    cfg, asset_dir = _prepare_valid_cfg(tmp_path)
    t1 = mgr.create_task(
        {"source_type": "import", "config_json": cfg, "assets_source_dir": str(asset_dir), "title": "Concurrency Test 1"}
    )["task"]["id"]
    t2 = mgr.create_task(
        {"source_type": "import", "config_json": cfg, "assets_source_dir": str(asset_dir), "title": "Concurrency Test 2"}
    )["task"]["id"]

    mgr.run_self_check(t1)
    mgr.approve_task(t1, {"ccu_cap": 10.0})
    mgr.run_self_check(t2)
    mgr.approve_task(t2, {"ccu_cap": 10.0})

    # External disk tamper after approval invalidates start_run
    t2_cfg_path = Path(mgr.get_task_detail(t2)["task"]["config_path"])
    raw_txt = t2_cfg_path.read_text(encoding="utf-8")
    t2_cfg_path.write_text(raw_txt.replace("Concurrency Test 2", "Tampered Disk Title"), encoding="utf-8")
    with pytest.raises(TaskError) as exc_mismatch:
        mgr.start_run(t2, wait=True)
    assert exc_mismatch.value.code == "approval_config_mismatch"
    mgr.run_self_check(t2)
    mgr.approve_task(t2, {"ccu_cap": 10.0})

    # Start t1 and verify concurrent t2 start and running t1 delete are blocked
    mgr.start_run(t1, wait=False)
    try:
        with pytest.raises(TaskError) as exc_double:
            mgr.start_run(t2, wait=False)
        assert exc_double.value.status_code == 409
        assert exc_double.value.code == "another_task_running"

        with pytest.raises(TaskError) as exc_del:
            mgr.delete_task(t1)
        assert exc_del.value.status_code == 409
    finally:
        mgr._run_threads[t1].join(timeout=5.0)

    # Delete finished task removes DB row and task folder
    task_dir = Path(mgr.get_task_detail(t1)["task"]["config_path"]).parent
    assert task_dir.is_dir()
    mgr.delete_task(t1)
    assert not task_dir.exists()
    with pytest.raises(TaskError) as exc_gone:
        mgr.get_task_detail(t1)
    assert exc_gone.value.status_code == 404
    db.conn.close()


def test_integration_with_real_power_manager_and_fake_colab_harness(tmp_path: Path) -> None:
    harness = FakeColabHarness(tmp_path, balance=500.00)
    h3_dir = _resolve_or_synth_h3_dir(tmp_path)
    _write_cfg(
        tmp_path,
        {
            "h3_dir": str(h3_dir),
            "dev_overrides": True,
            "post_stop_usage_wait_sec": 0.04,
            "stop_verify_interval_sec": 0.02,
        },
    )
    app = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )

    with TestClient(app, base_url=BASE_URL) as c:
        panel = app.state.panel
        real_power = panel.power
        adapter = panel.adapter

        class _HarnessProc:
            def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
                self.pid = 54321
                self.terminated = False
                sess_idx = cmd.index("--session-name") + 1
                cfg_idx = cmd.index("--config") + 1
                self.session_name = cmd[sess_idx]
                self.task_sess_cfg = Path(cmd[cfg_idx]).parent / "colab_sessions.json"
                harness.add_server_session(self.session_name, "ep-task-real-1", "G4", str(self.task_sess_cfg))
                harness.balance = 497.50
                self._lines = [
                    f"Creating G4 Colab session [{self.session_name}] ...\n",
                    "Bootstrap READY in 5.0s\n",
                    "--- Running shots S01,S02\n",
                    "[ORCH] QC [S01_s1001]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n",
                    "[ORCH] QC [S02_s1002]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n",
                ]
                self.stdout = self._iter_lines()

            def _iter_lines(self):
                for idx, ln in enumerate(self._lines):
                    if idx == 3:
                        time.sleep(0.08)
                    yield ln

            def terminate(self) -> None:
                self.terminated = True

            def kill(self) -> None:
                self.terminated = True

            def wait(self, timeout: float | None = None) -> int:
                return -15 if self.terminated else 0

        mgr = TaskManager(
            panel.db,
            real_power,
            panel_config=panel.cfg,
            data_dir=tmp_path,
            repo_root=REPO_ROOT,
            h3_dir=h3_dir,
            colab_adapter=adapter,
            runner_mode="real",
            post_stop_wait_sec=0.04,
            verify_interval_sec=0.02,
            popen_factory=_HarnessProc,
        )

        cfg, asset_dir = _prepare_valid_cfg(tmp_path)
        t_res = mgr.create_task(
            {
                "source_type": "import",
                "config_json": cfg,
                "assets_source_dir": str(asset_dir),
                "title": "Real Power Integration Clip",
            }
        )
        tid = t_res["task"]["id"]
        assert mgr.run_self_check(tid)["self_check"]["passed"] is True
        mgr.approve_task(tid, {"ccu_cap": 15.0})

        # Verify PowerManager sees approved task via provider hook
        approved_view = real_power.approved_tasks_list()
        assert any(item["id"] == tid for item in approved_view)

        # Start run and trigger pause_after_shot -> PowerManager 3-step stop + ledger
        mgr.start_run(tid, wait=False)
        time.sleep(0.02)
        mgr.pause_after_shot(tid)
        mgr._run_threads[tid].join(timeout=8.0)

        detail = mgr.get_task_detail(tid)
        assert detail["task"]["status"] == "paused"
        assert json.loads(detail["last_run"]["completed_shots_json"]) == ["S01"]
        assert detail["last_run"]["post_stop_check_id"] is not None

        # Verify server session stopped and ledger entry written by real PowerManager
        assert harness.server_sessions == []
        ledger_entry = None
        for _ in range(50):
            entries = c.get("/api/ledger").json()["entries"]
            matches = [e for e in entries if e.get("session") == detail["last_run"]["session_name"]]
            if matches:
                ledger_entry = matches[0]
                break
            time.sleep(0.05)
        assert ledger_entry is not None
        assert ledger_entry["project"] == "Real Power Integration Clip"
        assert round(ledger_entry["ccu"], 2) == 2.50
        paused_sess = detail["last_run"]["session_name"]
        assert paused_sess in harness.stop_calls or "ep-task-real-1" in harness.unassign_calls
        assert any(s == paused_sess for s, _ in harness.exec_scripts)

        # Also verify normal real-mode completion schedules 180s post-stop ledger cleanly
        t_finish = mgr.create_task(
            {
                "source_type": "import",
                "config_json": cfg,
                "assets_source_dir": str(asset_dir),
                "title": "Real Power Normal Completion",
            }
        )["task"]["id"]
        assert mgr.run_self_check(t_finish)["self_check"]["passed"] is True
        mgr.approve_task(t_finish, {"ccu_cap": 15.0})

        class _HarnessFinishProc:
            def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
                sess_idx = cmd.index("--session-name") + 1
                self.session_name = cmd[sess_idx]
                harness.balance = 496.25
                self.stdout = iter(
                    [
                        f"Creating G4 Colab session [{self.session_name}] ...\n",
                        "Bootstrap READY in 3.0s\n",
                        "[ORCH] QC [S01_s1001]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n",
                        "[ORCH] QC [S02_s1002]: passed=True, frames=124/124, res=768x1344, dur=5.17s\n",
                    ]
                )

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            def wait(self, timeout: float | None = None) -> int:
                return 0

        mgr._popen_factory = _HarnessFinishProc
        done_detail = mgr.start_run(t_finish, wait=True)
        assert done_detail["task"]["status"] == "completed"
        assert done_detail["last_run"]["post_stop_check_id"] is not None
        done_sess = done_detail["last_run"]["session_name"]
        ledger_entry_2 = None
        for _ in range(50):
            entries = c.get("/api/ledger").json()["entries"]
            matches = [e for e in entries if e.get("session") == done_sess]
            if matches:
                ledger_entry_2 = matches[0]
                break
            time.sleep(0.05)
        assert ledger_entry_2 is not None
        assert ledger_entry_2["project"] == "Real Power Normal Completion"
        assert round(ledger_entry_2["ccu"], 2) == 1.25

        # Verify clean mock trigger callback compatibility with session_name arg
        t2 = mgr.create_task(
            {
                "source_type": "import",
                "config_json": cfg,
                "assets_source_dir": str(asset_dir),
                "title": "Callback Signature Check",
            }
        )["task"]["id"]
        assert mgr.run_self_check(t2)["self_check"]["passed"] is True
        mgr.approve_task(t2, {"ccu_cap": 12.0})
        mgr.runner_mode = "mock"
        mgr.mock_shot_delay_sec = 0.04
        triggered = mgr.run_next_approved_tasks("boot-sess-1")
        assert triggered == [t2]
        mgr._run_threads[t2].join(timeout=5.0)
        assert mgr.get_task_detail(t2)["task"]["status"] == "completed"
