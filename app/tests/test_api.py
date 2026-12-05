"""Core backend API tests (0 CCU: uses mock adapter or stub subprocesses only).

Run: python -m pytest tests -v
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP_DIR)

from panel.colab_adapter import ColabError, RealColab, parse_sessions, parse_usage, redact, strip_banner  # noqa: E402
from panel.db import TZ  # noqa: E402
from panel.main import create_app  # noqa: E402

BASE_URL = "http://127.0.0.1:8710"
PANEL_HEADERS = {"X-Colab-Panel": "1", "Origin": BASE_URL}


def _mock_app(tmp_path, **kw):
    return create_app(
        mode="mock",
        mode_reason="test",
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed_ledger.json"),
        static_dir=str(tmp_path / "static"),
        **kw,
    )


@pytest.fixture
def client(tmp_path):
    with TestClient(_mock_app(tmp_path), base_url=BASE_URL) as c:
        yield c


def _kinds(c):
    return [e["kind"] for e in c.get("/api/timeline?limit=100").json()["events"]]


# ---------------------------------------------------------------- Parsers


def test_parse_usage_contract_sample():
    # Sample colab usage output with CLI upgrade banner
    text = (
        "[colab] A new version of Colab CLI is available: 0.8.0 (current: 0.7.5)\n"
        "Current balance: 2469.44 compute units\nUsage rate: 0.00/hr\nActive assignments: 0\n"
    )
    u = parse_usage(text)
    assert u.balance_ccu == 2469.44 and u.reported_rate_ccu_per_hour == 0.0 and u.assignments == 0


def test_parse_sessions_with_orphan_and_banner():
    # Format matches colab_cli session output
    text = (
        "[colab] A new version of Colab CLI is available: 0.8.0 (current: 0.7.5)\n"
        "[gpu-run] gpu-g4-abc123 | Hardware: G4 | Shape: Standard | Variant: GPU\n"
        "[?] m-s-xyz | Hardware: CPU | Shape: Standard | Variant: DEFAULT\n"
    )
    s = parse_sessions(text)
    assert [(x.name, x.accelerator, x.endpoint, x.orphan) for x in s] == [
        ("gpu-run", "G4", "gpu-g4-abc123", False),
        (None, "CPU", "m-s-xyz", True),
    ]
    assert parse_sessions("[colab] No active sessions found on server.\n") == []
    with pytest.raises(ColabError):
        parse_sessions("completely unparseable output")


def test_parse_real_cpu_sample_lines():
    # Captured CLI sample lines with update banner
    banner = (
        "\n[colab] A new version of Colab CLI is available: 0.8.0 (current: 0.7.5)\n"
        "[colab] Run 'colab update' to update.\n"
        "[colab] To silence this check, set \"enable_update_check\": false in ~/.config/colab-cli/settings.json\n\n"
    )
    a = parse_sessions(strip_banner(banner + "[cpu-sample-fg-20261201] m-s-usc1c6-sample001 | Hardware: CPU | Shape: Standard | Variant: DEFAULT\n"))
    b = parse_sessions(strip_banner(banner + "[?] m-s-usc1c6-sample001 | Hardware: CPU | Shape: Standard | Variant: DEFAULT\n"))
    assert (a[0].name, a[0].orphan, a[0].endpoint) == ("cpu-sample-fg-20261201", False, "m-s-usc1c6-sample001")
    assert (b[0].name, b[0].orphan, b[0].accelerator) == (None, True, "CPU")
    assert strip_banner(banner) == ""
    u = parse_usage(banner + "Current balance: 2469.44 compute units\nUsage rate: 0.08/hr\nActive assignments: 1\n")
    assert (u.balance_ccu, u.reported_rate_ccu_per_hour, u.assignments) == (2469.44, 0.08, 1)


def test_redact():
    out = redact("ok line\nAuthorization: Bearer abc\nmy token=xyz\nfine")
    assert "abc" not in out and "xyz" not in out and out.count("[REDACTED]") == 2


# ---------------------------------------------------------------- API (mock)


def test_health_and_env_mock(client):
    from panel.config import DEFAULT_VERSION

    h = client.get("/api/health").json()
    assert h["ok"] is True and h["mode"] == "mock" and h["version"] == DEFAULT_VERSION
    e = client.get("/api/env").json()
    assert e["scripts_rev"] == "r2/r3/r4" and e["colab"]["available"] is False
    assert isinstance(e["ffmpeg"], bool)


def test_no_machine_running_false_rate_zero(client):
    p = client.get("/api/sessions").json()
    assert p["sessions"] == [] and p["running"] is False and p["rate_ccu_per_hour"] == 0


def test_usage_mock_source(client):
    u = client.post("/api/usage/refresh", headers=PANEL_HEADERS).json()
    assert u["source"] == "mock" and u["balance_ccu"] == 12345.67 and u["measured_at"]
    assert client.get("/api/usage").json()["source"] == "mock"


def test_add_cpu_then_delete_writes_events(client):
    r = client.post("/api/mock/session", json={"accelerator": "CPU", "name": "t-cpu"}, headers=PANEL_HEADERS)
    assert r.status_code == 200
    p = client.get("/api/sessions").json()
    # CPU default reference burn rate is 0.08/hr (marked as estimate)
    assert p["running"] is True and p["rate_ccu_per_hour"] == 0.08 and p["rate_is_estimate"] is True
    assert [(s["name"], s["accelerator"], s["orphan"]) for s in p["sessions"]] == [("t-cpu", "CPU", False)]
    assert p["sessions"][0]["first_seen"]

    assert client.delete("/api/mock/session/t-cpu", headers=PANEL_HEADERS).status_code == 200
    p = client.get("/api/sessions").json()
    assert p["sessions"] == [] and p["running"] is False and p["rate_ccu_per_hour"] == 0
    kinds = _kinds(client)
    assert "session_appeared" in kinds and "session_gone" in kinds
    hist = client.get("/api/sessions/history").json()["sessions"]
    assert hist[0]["ended_at"] and hist[0]["verified_gone"] is True


def test_orphan_flag_and_g4_rate(client):
    client.post("/api/mock/session", json={"accelerator": "G4", "name": "o1", "orphan": True}, headers=PANEL_HEADERS)
    p = client.get("/api/sessions").json()
    s = p["sessions"][0]
    assert s["orphan"] is True and s["name"] is None and s["accelerator"] == "G4"
    assert p["orphan_count"] == 1 and p["orphan_hint"]
    assert p["rate_ccu_per_hour"] == 10.05 and p["rate_is_estimate"] is True and "est" in p["rate_source"].lower()
    assert "orphan_detected" in _kinds(client)
    # Mock orphan can be removed by mock key name
    assert client.delete("/api/mock/session/o1", headers=PANEL_HEADERS).status_code == 200


def test_mock_validation(client):
    assert client.post("/api/mock/session", json={"accelerator": "TPU"}, headers=PANEL_HEADERS).status_code == 422
    client.post("/api/mock/session", json={"accelerator": "CPU", "name": "dup"}, headers=PANEL_HEADERS)
    assert client.post("/api/mock/session", json={"accelerator": "CPU", "name": "dup"}, headers=PANEL_HEADERS).status_code == 409
    assert client.delete("/api/mock/session/none", headers=PANEL_HEADERS).status_code == 404


def test_ledger_seed_missing_then_appears(tmp_path):
    with TestClient(_mock_app(tmp_path), base_url=BASE_URL) as c:
        led = c.get("/api/ledger").json()
        assert led["entries"] == [] and led["seed"]["exists"] is False and led["monthly_quota_ccu"] == 2500
        assert c.post("/api/ledger/reseed", headers=PANEL_HEADERS).status_code == 404
        month = datetime.now(TZ).strftime("%Y-%m")
        seed = {"entries": [
            {"id": "L1", "date": f"{month}-01", "project": "Demo Project", "machine": "G4", "session": "s1",
             "ccu": 12.5, "ccu_is_estimate": False, "usable_clips": 5, "reruns": 1, "unit_ccu_per_clip": 2.5,
             "note": "test note", "source": "test_data"},
            {"id": "L2", "date": "2000-01-01", "project": "Legacy", "ccu": 3},
            {"id": "L3", "date": f"{month}-02", "project": "Reconciliation", "ccu": 9, "ccu_is_estimate": False,
             "count_in_total": False},
            {"id": "L4", "date": f"{month}-03", "project": "Estimate", "ccu": 7, "ccu_is_estimate": True},
        ], "notes": "Test ledger notes", "balance_readings": [{"measured_at": f"{month}-01 (pre-boot)", "balance_ccu": 1.0}]}
        (tmp_path / "seed_ledger.json").write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
        led = c.get("/api/ledger").json()  # Auto-imports once file appears
        assert [e["id"] for e in led["entries"]] == ["L1", "L2", "L3", "L4"]
        assert led["entries"][0]["ccu_is_estimate"] is False
        assert led["entries"][1]["ccu_is_estimate"] is True  # Default to estimate when omitted
        assert led["entries"][2]["count_in_total"] is False
        assert led["month_total_ccu"] == 12.5  # Counts only count_in_total=True and ccu_is_estimate=False
        assert set(led["month_total_excluded_ids"]) == {"L3", "L4"}
        assert led["balance_readings"][0]["measured_at"].endswith("(pre-boot)") and led["notes"] == "Test ledger notes"
        assert c.post("/api/ledger/reseed", headers=PANEL_HEADERS).status_code == 200
        (tmp_path / "seed_ledger.json").write_text("{bad json", encoding="utf-8")
        led = c.get("/api/ledger").json()
        assert led["seed"]["error"] and len(led["entries"]) == 4  # Malformed file preserves existing rows


def test_ledger_real_seed_file(tmp_path):
    """Bundled demo seed_ledger.json (12 entries, 10 balance readings, 2026-12 total 24.44 CCU) and idempotent reseed."""
    import shutil

    src = os.path.join(APP_DIR, "panel", "seed_ledger.json")
    if not os.path.isfile(src):
        pytest.skip("seed_ledger.json not found")
    shutil.copy(src, tmp_path / "seed_ledger.json")
    with TestClient(_mock_app(tmp_path), base_url=BASE_URL) as c:
        led = c.get("/api/ledger?month=2026-12").json()
        assert led["seed"]["error"] is None
        assert len(led["entries"]) == 12 and len(led["balance_readings"]) == 10
        assert any(e.get("id") == "L012" for e in led["entries"])
        assert led["monthly_quota_ccu"] == 2500
        assert round(led["month_total_ccu"], 2) == 24.44
        reseed = c.post("/api/ledger/reseed", headers=PANEL_HEADERS)
        assert reseed.status_code == 200
        led2 = c.get("/api/ledger?month=2026-12").json()
        assert len(led2["entries"]) == 12
        assert round(led2["month_total_ccu"], 2) == 24.44


# ---------------------------------------------------------------- SSE (real uvicorn; TestClient buffers streams)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_sse_pushes_new_session_within_10s(tmp_path):
    import uvicorn

    app = _mock_app(tmp_path)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(base + "/api/health", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    try:
        events = []

        def reader(stop_at):
            with httpx.stream("GET", base + "/api/stream", timeout=20) as r:
                ev = None
                for line in r.iter_lines():
                    if line.startswith("event:"):
                        ev = line[6:].strip()
                    elif line.startswith("data:") and ev == "status":
                        events.append((time.monotonic(), json.loads(line[5:])))
                    if time.monotonic() > stop_at or any(
                        (d["sessions"].get("sessions") or []) and d["sessions"]["sessions"][0]["name"] == "sse-cpu"
                        for _, d in events
                    ):
                        return

        t = threading.Thread(target=reader, args=(time.monotonic() + 15,), daemon=True)
        t.start()
        for _ in range(50):
            if events:
                break
            time.sleep(0.1)
        assert events, "Initial SSE packet was not received"
        assert "tasks_summary" in events[0][1]
        assert "active_task_run" in events[0][1]
        t0 = time.monotonic()
        r_post = httpx.post(
            base + "/api/mock/session",
            json={"accelerator": "CPU", "name": "sse-cpu"},
            headers={"X-Colab-Panel": "1", "Origin": base},
        )
        assert r_post.status_code == 200
        t.join(timeout=12)
        hits = [ts for ts, d in events if any(s["name"] == "sse-cpu" for s in (d["sessions"].get("sessions") or []))]
        assert hits, "New session push not received within 10s"
        assert hits[0] - t0 < 10
        print(f"SSE push latency {hits[0] - t0:.3f}s")
    finally:
        server.should_exit = True
        th.join(timeout=10)


# ---------------------------------------------------------------- Real mode OS policy block (stubbed subprocess)


def test_real_mode_blocked_reports_error(tmp_path):
    fake_exe = tmp_path / "colab.exe"
    fake_exe.write_bytes(b"")
    calls = []
    reason_text = "An Application Control policy has blocked this file"

    def runner(cmd, **kw):
        calls.append(cmd)
        e = OSError(22, reason_text, None, 4551)
        raise e

    real = RealColab(str(fake_exe), str(tmp_path / "colab_sessions.json"), runner=runner)
    app = create_app(mode="real", mode_reason="test", adapter=real, data_dir=str(tmp_path),
                     seed_path=str(tmp_path / "none.json"), static_dir=str(tmp_path / "static"))
    with TestClient(app, base_url=BASE_URL) as c:
        env = c.get("/api/env").json()
        assert env["mode"] == "real"
        assert env["colab"]["available"] is False and env["colab"]["blocked"] is True
        err_str = env["colab"]["error"]
        assert reason_text in err_str and ("[WinError 4551]" in err_str or "[Errno 22]" in err_str)
        assert calls[0][1:3] == ["--config", str(tmp_path / "colab_sessions.json")]
        time.sleep(0.3)
        r = c.get("/api/sessions")
        assert r.status_code == 502 and r.json()["running"] is None
        sess_err = r.json()["error"]
        assert reason_text in sess_err and ("[WinError 4551]" in sess_err or "[Errno 22]" in sess_err)
        r = c.post("/api/usage/refresh", headers=PANEL_HEADERS)
        assert r.status_code == 502 and r.json()["blocked"] is True
        assert len(calls) == 1, f"Should not retry after policy block; called {len(calls)} times"


def test_real_mode_blocked_linux_oserror22(tmp_path):
    """Simulate Linux OSError(22, ...) without winerror to ensure cross-platform policy block detection."""
    fake_exe = tmp_path / "colab"
    fake_exe.write_bytes(b"")
    calls = []
    reason_text = "An Application Control policy has blocked this file"

    def runner(cmd, **kw):
        calls.append(cmd)
        raise OSError(22, reason_text)

    real = RealColab(str(fake_exe), str(tmp_path / "colab_sessions.json"), runner=runner)
    app = create_app(mode="real", mode_reason="test", adapter=real, data_dir=str(tmp_path),
                     seed_path=str(tmp_path / "none.json"), static_dir=str(tmp_path / "static"))
    with TestClient(app, base_url=BASE_URL) as c:
        env = c.get("/api/env").json()
        assert env["colab"]["available"] is False and env["colab"]["blocked"] is True
        assert "[Errno 22]" in env["colab"]["error"] and reason_text in env["colab"]["error"]
        time.sleep(0.3)
        r = c.get("/api/sessions")
        assert r.status_code == 502 and "[Errno 22]" in r.json()["error"] and reason_text in r.json()["error"]
        r = c.post("/api/usage/refresh", headers=PANEL_HEADERS)
        assert r.status_code == 502 and r.json()["blocked"] is True
        assert len(calls) == 1


def test_real_mode_parses_fake_output(tmp_path):
    """Stub colab CLI output to verify real adapter parsing, redaction, and orphan detection."""
    fake_exe = tmp_path / "colab.exe"
    fake_exe.write_bytes(b"")
    import subprocess

    def runner(cmd, **kw):
        sub = cmd[3]
        out = {
            "version": "Version: 0.7.5\n",
            "sessions": "[colab] A new version of Colab CLI is available: 0.8.0 (current: 0.7.5)\n"
                        "[?] gpu-ep-1 | Hardware: G4 | Shape: Standard | Variant: GPU\n"
                        "Authorization: Bearer SECRET\n",
            "usage": "Current balance: 100.50 compute units\nUsage rate: 9.87/hr\nActive assignments: 1\n",
        }[sub]
        return subprocess.CompletedProcess(cmd, 0, out, "")

    real = RealColab(str(fake_exe), str(tmp_path / "colab_sessions.json"), runner=runner)
    app = create_app(mode="real", mode_reason="test", adapter=real, data_dir=str(tmp_path),
                     seed_path=str(tmp_path / "none.json"), static_dir=str(tmp_path / "static"))
    with TestClient(app, base_url=BASE_URL) as c:
        assert c.get("/api/env").json()["colab"]["version"] == "0.7.5"
        for _ in range(30):
            p = c.get("/api/sessions").json()
            if p.get("sessions"):
                break
            time.sleep(0.1)
        assert p["sessions"][0]["orphan"] is True and p["sessions"][0]["endpoint"] == "gpu-ep-1"
        u = c.post("/api/usage/refresh", headers=PANEL_HEADERS).json()
        assert u["balance_ccu"] == 100.5 and u["source"] == "colab usage"
        # Usage reading is newer than session appearance -> use measured Usage rate
        p = c.get("/api/sessions").json()
        assert p["rate_ccu_per_hour"] == 9.87 and p["rate_is_estimate"] is False
        assert "SECRET" not in json.dumps(c.get("/api/timeline").json(), ensure_ascii=False)


# ---------------------------------------------------------------- Host allowlist & Tasks HTTP smoke


def test_get_host_whitelist_and_dns_rebinding_guard(tmp_path):
    """Enforce Host allowlist on GET/HEAD: permit loopback (with optional port) and configured allowed_hosts only."""
    app = _mock_app(tmp_path)
    for ok_base in (
        "http://127.0.0.1:8710",
        "http://localhost:8710",
        "http://[::1]:8710",
        "http://127.0.0.1",
        "http://localhost",
        "http://[::1]",
    ):
        with TestClient(app, base_url=ok_base) as c_ok:
            assert c_ok.get("/api/health").status_code == 200, f"{ok_base} GET should be allowed"
            assert c_ok.head("/api/health").status_code != 403, f"{ok_base} HEAD should not be blocked by Host guard"

    for bad_base in (
        "http://evil.example:8710",
        "http://testserver",
        "http://127.0.0.1.attacker.com:8710",
        "http://100.64.10.20:8710",
    ):
        with TestClient(app, base_url=bad_base) as c_bad:
            r_health = c_bad.get("/api/health")
            assert r_health.status_code == 403 and r_health.json().get("reason") == "invalid_host"
            r_sess = c_bad.get("/api/sessions")
            assert r_sess.status_code == 403 and r_sess.json().get("reason") == "invalid_host"
            r_tasks = c_bad.get("/api/tasks")
            assert r_tasks.status_code == 403 and r_tasks.json().get("reason") == "invalid_host"
            r_head = c_bad.head("/api/health")
            assert r_head.status_code == 403

    (tmp_path / "panel_config.json").write_text(
        json.dumps({"allowed_hosts": ["100.64.10.20:8710"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    with TestClient(app, base_url="http://100.64.10.20:8710") as c_wl:
        assert c_wl.get("/api/health").status_code == 200
    with TestClient(app, base_url="http://100.64.10.99:8710") as c_other:
        r_deny = c_other.get("/api/health")
        assert r_deny.status_code == 403 and r_deny.json().get("reason") == "invalid_host"


def test_tasks_http_api_and_pages_smoke(tmp_path):
    """Full tasks HTTP API & pages smoke test (0 CCU using isolated temp stub scripts)."""
    fake_h3 = tmp_path / "fake_h3"
    fake_h3.mkdir()
    (fake_h3 / "g4_bootstrap_and_comfy.py").write_text(
        "import sys\nprint('verify-config ok', sys.argv)\n",
        encoding="utf-8",
    )
    (fake_h3 / "run_video_pipeline.py").write_text(
        "import sys\nprint('dry-run ok', sys.argv)\n",
        encoding="utf-8",
    )
    asset_src = tmp_path / "asset_src"
    asset_src.mkdir()
    (asset_src / "hero.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (asset_src / "role_a.wav").write_bytes(b"RIFF0000WAVE")

    (tmp_path / "panel_config.json").write_text(
        json.dumps({"h3_dir": str(fake_h3)}, ensure_ascii=False),
        encoding="utf-8",
    )

    sample_cfg = {
        "project_id": "smoke-trailer-v1",
        "title": "Smoke Trailer Short",
        "pipeline_mode": "ref2va",
        "quality_profiles": {"speed": {"width": 832, "height": 480, "steps": 4}},
        "input_assets": {
            "images": {
                "hero": {"filename": "hero.png", "drive_file_id": "drive-img-1", "sha256": "abc123"}
            },
            "voice_seeds": {
                "A": {"filename": "role_a.wav", "drive_file_id": "drive-wav-1", "sha256": "def456"}
            },
        },
        "shots": [
            {
                "shot_id": "S1",
                "frames": 73,
                "speaker": "A",
                "seeds": [1001],
                "ref_images": ["hero.png"],
                "ref_audios": ["role_a.wav"],
                "prompt": "A calm river scene. <d>[English]Go now.</d>",
            },
            {
                "shot_id": "S2",
                "frames": 73,
                "speaker": "A",
                "seeds": [1002],
                "ref_images": ["hero.png"],
                "ref_audios": ["role_a.wav"],
                "prompt": "Close up smile. <d>[English]Hi all.</d>",
            },
        ],
    }

    real_static_dir = os.path.join(APP_DIR, "panel", "static")
    app = create_app(
        mode="mock",
        mode_reason="Tasks API smoke test",
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed_ledger.json"),
        static_dir=real_static_dir,
    )
    app.state.panel.tasks.mock_shot_delay_sec = 0.04

    with TestClient(app, base_url=BASE_URL) as c:
        # 1. Page routes
        assert c.get("/tasks").status_code == 200
        assert c.get("/tasks/demo-id").status_code == 200
        assert c.get("/tasks/demo-id/edit").status_code == 200

        # 2. Template listing
        tpl_res = c.get("/api/tasks/templates")
        assert tpl_res.status_code == 200 and "templates" in tpl_res.json()

        # 3. Create two tasks and verify reorder & filtering
        r1 = c.post(
            "/api/tasks",
            json={
                "source_type": "import",
                "config_json": sample_cfg,
                "assets_source_dir": str(asset_src),
                "title": "Task Alpha",
                "profile": "speed",
                "max_minutes": 60,
            },
            headers=PANEL_HEADERS,
        )
        assert r1.status_code == 200
        t1 = r1.json()["task"]["id"]
        cfg_bytes = (tmp_path / "tasks" / t1 / "project_config.json").read_bytes()
        assert not cfg_bytes.startswith(b"\xef\xbb\xbf")

        r2 = c.post(
            "/api/tasks",
            json={
                "source_type": "import",
                "config_json": sample_cfg,
                "assets_source_dir": str(asset_src),
                "title": "Task Beta",
            },
            headers=PANEL_HEADERS,
        )
        assert r2.status_code == 200
        t2 = r2.json()["task"]["id"]

        ro = c.post("/api/tasks/reorder", json={"ordered_ids": [t2, t1]}, headers=PANEL_HEADERS)
        assert ro.status_code == 200
        assert [t["id"] for t in ro.json()["tasks"][:2]] == [t2, t1]
        assert len(c.get("/api/tasks?status=draft").json()["tasks"]) == 2

        # 4. Detail + invalid edit rejections + valid edit
        detail = c.get(f"/api/tasks/{t1}").json()
        assert len(detail["shots"]) == 2

        bad_frames = c.put(
            f"/api/tasks/{t1}/config",
            json={"shots": [{"shot_id": "S1", "frames": 100, "ref_images": ["hero.png"]}]},
            headers=PANEL_HEADERS,
        )
        assert bad_frames.status_code == 422 and bad_frames.json()["reason"] == "invalid_frames_17k_plus_5"

        bad_imgs = c.put(
            f"/api/tasks/{t1}/config",
            json={"shots": [{"shot_id": "S1", "frames": 73, "ref_images": ["1.png", "2.png", "3.png", "4.png"]}]},
            headers=PANEL_HEADERS,
        )
        assert bad_imgs.status_code == 422 and bad_imgs.json()["reason"] == "too_many_ref_images"

        # 5. Self-check -> edit invalidates self-check -> re-run self-check
        sc1 = c.post(f"/api/tasks/{t1}/self-check", headers=PANEL_HEADERS)
        assert sc1.status_code == 200 and sc1.json()["self_check"]["passed"] is True
        assert "checks" in sc1.json()["self_check"] and "items" in sc1.json()["self_check"]

        upd = c.put(
            f"/api/tasks/{t1}/config",
            json={
                "title": "Task Alpha - Updated Dialogue",
                "shots": [
                    {**sample_cfg["shots"][0], "dialogue_text": "New run."},
                    sample_cfg["shots"][1],
                ],
            },
            headers=PANEL_HEADERS,
        )
        assert upd.status_code == 200
        assert upd.json()["task"]["status"] == "draft" and upd.json()["task"]["self_check_passed"] is False

        sc2 = c.post(f"/api/tasks/{t1}/self-check", headers=PANEL_HEADERS)
        assert sc2.status_code == 200 and sc2.json()["self_check"]["passed"] is True
        assert sc2.json()["task"]["status"] == "pending_approval"

        # 6. Budget approval guardrail + revoke + re-approve + mock run completion
        ap_bad = c.post(f"/api/tasks/{t1}/approve", json={}, headers=PANEL_HEADERS)
        assert ap_bad.status_code == 422 and ap_bad.json()["reason"] == "invalid_ccu_cap"

        ap_35_no = c.post(f"/api/tasks/{t1}/approve", json={"ccu_cap": 35}, headers=PANEL_HEADERS)
        assert ap_35_no.status_code == 422 and ap_35_no.json()["reason"] == "over_30_confirmation_required"

        ap_35_ok = c.post(
            f"/api/tasks/{t1}/approve",
            json={"ccu_cap": 35, "confirmed_over_30": True},
            headers=PANEL_HEADERS,
        )
        assert ap_35_ok.status_code == 200 and ap_35_ok.json()["task"]["status"] == "approved"

        rev = c.post(f"/api/tasks/{t1}/revoke-approval", json={}, headers=PANEL_HEADERS)
        assert rev.status_code == 200 and rev.json()["task"]["status"] == "pending_approval"

        ap_ok = c.post(f"/api/tasks/{t1}/approve", json={"ccu_cap": 15}, headers=PANEL_HEADERS)
        assert ap_ok.status_code == 200

        run_res = c.post(f"/api/tasks/{t1}/run", json={"wait": False}, headers=PANEL_HEADERS)
        assert run_res.status_code == 200
        for _ in range(50):
            det = c.get(f"/api/tasks/{t1}").json()
            if det["task"]["status"] == "completed":
                break
            time.sleep(0.05)
        assert det["task"]["status"] == "completed"
        assert det["last_run"]["logs"] and len(det["last_run"]["shots"]) == 2
        assert "tasks_summary" in app.state.panel.status_payload()

        # 7. pause-after-shot / abort endpoints
        assert c.post(f"/api/tasks/{t2}/self-check", headers=PANEL_HEADERS).status_code == 200
        assert c.post(f"/api/tasks/{t2}/approve", json={"ccu_cap": 12}, headers=PANEL_HEADERS).status_code == 200
        app.state.panel.tasks.mock_shot_delay_sec = 0.2
        assert c.post(f"/api/tasks/{t2}/run", json={"wait": False}, headers=PANEL_HEADERS).status_code == 200
        time.sleep(0.03)
        p_res = c.post(f"/api/tasks/{t2}/pause-after-shot", headers=PANEL_HEADERS)
        assert p_res.status_code == 200 and p_res.json()["pause_after_shot"] is True
        for _ in range(50):
            det2 = c.get(f"/api/tasks/{t2}").json()
            if det2["task"]["status"] == "paused":
                break
            time.sleep(0.05)
        assert det2["task"]["status"] == "paused"

        assert c.post(f"/api/tasks/{t2}/approve", json={"ccu_cap": 10}, headers=PANEL_HEADERS).status_code == 200
        assert c.post(f"/api/tasks/{t2}/run", json={"wait": False}, headers=PANEL_HEADERS).status_code == 200
        time.sleep(0.03)
        ab_res = c.post(f"/api/tasks/{t2}/abort", headers=PANEL_HEADERS)
        assert ab_res.status_code == 200 and ab_res.json()["abort_requested"] is True
        for _ in range(50):
            det2_ab = c.get(f"/api/tasks/{t2}").json()
            if det2_ab["task"]["status"] == "aborted":
                break
            time.sleep(0.05)
        assert det2_ab["task"]["status"] == "aborted"

        # 8. Delete & 404 check
        assert c.delete(f"/api/tasks/{t1}", headers=PANEL_HEADERS).status_code == 200
        assert c.get(f"/api/tasks/{t1}").status_code == 404

        # 8b. Legacy config compatibility (no quality_profiles + placeholder missing local image -> warn pass; undefined asset -> fail)
        legacy_cfg = json.loads(json.dumps(sample_cfg))
        legacy_cfg.pop("quality_profiles", None)
        legacy_cfg["input_assets"]["images"]["hero"]["sha256"] = "<SHA256_PLACEHOLDER>"
        legacy_cfg["input_assets"]["images"]["hero"]["drive_file_id"] = "<DRIVE_FILE_ID_PLACEHOLDER>"
        legacy_cfg["input_assets"]["voice_seeds"]["A"]["sha256"] = "<SHA256_PLACEHOLDER>"
        legacy_cfg["input_assets"]["voice_seeds"]["A"]["drive_file_id"] = "<DRIVE_FILE_ID_PLACEHOLDER>"
        r_leg = c.post(
            "/api/tasks",
            json={"source_type": "import", "config_json": legacy_cfg, "title": "Legacy Placeholder Task"},
            headers=PANEL_HEADERS,
        )
        assert r_leg.status_code == 200
        t_leg = r_leg.json()["task"]["id"]
        sc_leg_warn = c.post(f"/api/tasks/{t_leg}/self-check", headers=PANEL_HEADERS)
        assert sc_leg_warn.status_code == 200
        sc_leg_body = sc_leg_warn.json()
        assert sc_leg_body["self_check"]["items"]["assets"]["status"] == "warn"
        assert sc_leg_body["self_check"]["passed"] is True
        assert sc_leg_body["task"]["status"] == "pending_approval"

        upd_bad_ref = c.put(
            f"/api/tasks/{t_leg}/config",
            json={"shots": [{**legacy_cfg["shots"][0], "ref_images": ["undefined_img.png"]}]},
            headers=PANEL_HEADERS,
        )
        assert upd_bad_ref.status_code == 200 and upd_bad_ref.json()["task"]["status"] == "draft"
        sc_leg_fail = c.post(f"/api/tasks/{t_leg}/self-check", headers=PANEL_HEADERS)
        assert sc_leg_fail.status_code == 200
        assert sc_leg_fail.json()["self_check"]["items"]["assets"]["status"] == "fail"
        assert sc_leg_fail.json()["self_check"]["passed"] is False

        # 9. /api/env reflects panel_config.json ffmpeg_exe
        fake_ffmpeg = tmp_path / "ffmpeg_dummy.exe"
        fake_ffmpeg.write_bytes(b"MZ")
        (tmp_path / "panel_config.json").write_text(
            json.dumps({"h3_dir": str(fake_h3), "ffmpeg_exe": str(fake_ffmpeg)}, ensure_ascii=False),
            encoding="utf-8",
        )
        assert c.get("/api/env").json()["ffmpeg"] is True
