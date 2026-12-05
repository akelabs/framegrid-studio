"""Power management and runtime guardrails automated tests (fake/mock adapters only, 0 CCU, never invokes real colab.exe)."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from panel.colab_adapter import RealColab  # noqa: E402
from panel.main import create_app  # noqa: E402

BASE_URL = "http://127.0.0.1:8710"
PANEL_HEADERS = {"X-Colab-Panel": "1", "Origin": BASE_URL}


def _write_cfg(data_dir: Path, cfg: dict) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "panel_config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeColabHarness:
    """In-memory fake colab CLI and adjacent Python interpreter recording all calls and simulating sessions/balance/watchdog."""

    def __init__(self, tmp_path: Path, balance: float = 2469.44):
        self.tmp_path = tmp_path
        self.bin_dir = tmp_path / "fake_bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.colab_exe = self.bin_dir / ("colab.exe" if os.name == "nt" else "colab")
        self.python_exe = self.bin_dir / ("python.exe" if os.name == "nt" else "python")
        self.colab_exe.write_bytes(b"")
        self.python_exe.write_bytes(b"")

        # Isolated fake pipeline root and minimal stubs; never depends on host directories
        self.h3_dir = tmp_path / "fake_h3"
        self.h3_dir.mkdir(parents=True, exist_ok=True)
        for py_stub in ("g4_bootstrap_and_comfy.py", "run_video_pipeline.py", "orchestrate_g4.py"):
            (self.h3_dir / py_stub).write_text("# fake pipeline stub for testing\n", encoding="utf-8")
        (self.h3_dir / "template_project_config.json").write_text(
            json.dumps(
                {
                    "project": "fake_template",
                    "shots": [{"shot_id": "S01", "frames": 22, "prompt": "stub"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        self.lock = threading.RLock()
        self.balance = balance
        self.rate = 0.0
        # list of dict: {name: str|None, endpoint: str, accelerator: str, config_path: str|None}
        self.server_sessions: list[dict] = []
        self.calls: list[list[str]] = []
        self.uploaded_files: list[tuple[str, str, str]] = []
        self.exec_scripts: list[tuple[str, str]] = []
        self.sessions_Sequence: list[list[dict] | None] = []  # Optional per-call override for sessions output
        self.new_handler = None  # callable(cmd_list, session_name, gpu, config_path, attempt_idx) -> CompletedProcess | raise
        self.new_calls = 0
        self.stop_calls: list[str] = []
        self.unassign_calls: list[str] = []

    def add_server_session(self, name: str | None, endpoint: str, accelerator: str = "CPU", config_path: str | None = None):
        with self.lock:
            self.server_sessions = [s for s in self.server_sessions if s["endpoint"] != endpoint]
            self.server_sessions.append(
                {"name": name, "endpoint": endpoint, "accelerator": accelerator.upper(), "config_path": config_path}
            )
            if config_path and name:
                self._save_local_config(Path(config_path), name, endpoint, accelerator.upper())

    def _save_local_config(self, cfg_path: Path, name: str, endpoint: str, accelerator: str):
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        sessions_map = data.setdefault("sessions", {})
        sessions_map[name] = {"endpoint": endpoint, "accelerator": accelerator}
        cfg_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def _remove_local_config(self, cfg_path: Path, name: str):
        if not cfg_path.is_file():
            return
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data.get("sessions"), dict):
                data["sessions"].pop(name, None)
            data.pop(name, None)
            cfg_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _local_known_names(self, config_path: str | None) -> dict[str, str]:
        """Return {endpoint: name} from local sessions config."""
        if not config_path or not os.path.isfile(config_path):
            return {}
        try:
            data = json.loads(Path(config_path).read_text(encoding="utf-8"))
        except Exception:
            return {}
        res = {}
        src = data.get("sessions") if isinstance(data.get("sessions"), dict) else data
        if isinstance(src, dict):
            for k, v in src.items():
                if isinstance(v, dict) and v.get("endpoint"):
                    res[str(v["endpoint"])] = str(k)
        return res

    def _format_sessions_output(self, rows: list[dict], config_path: str | None) -> str:
        if not rows:
            return "[colab] No active sessions found on server.\n"
        ep_to_name = self._local_known_names(config_path)
        lines = []
        for s in rows:
            ep = s["endpoint"]
            acc = s["accelerator"]
            # Display saved name if present in the same config or bound to this config; otherwise [?]
            if ep in ep_to_name:
                nm = ep_to_name[ep]
            elif s.get("name") and (s.get("config_path") in (None, config_path)):
                nm = s["name"]
            else:
                nm = "?"
            variant = "GPU" if acc == "G4" else "DEFAULT"
            lines.append(f"[{nm}] {ep} | Hardware: {acc} | Shape: Standard | Variant: {variant}")
        return "\n".join(lines) + "\n"

    def runner(self, cmd: list[str], **kw) -> subprocess.CompletedProcess:
        cmd_list = [str(x) for x in cmd]
        with self.lock:
            self.calls.append(cmd_list)

        exe_name = os.path.basename(cmd_list[0]).lower()
        # Handle python -c "from colab_cli.common import state ..."
        if "python" in exe_name and "-c" in cmd_list:
            c_idx = cmd_list.index("-c")
            code = cmd_list[c_idx + 1]
            extra_args = cmd_list[c_idx + 2:]
            with self.lock:
                if "unassign(" in code:
                    # RealColab.unassign_endpoint: [python_exe, "-c", py_code, config_path, session_name, ep]
                    if len(extra_args) >= 3:
                        cfg_p, t_name, target_ep = extra_args[0], extra_args[1], extra_args[2]
                        target_eps = [target_ep] if target_ep else []
                        if t_name and cfg_p:
                            self._remove_local_config(Path(cfg_p), t_name)
                    else:
                        target_eps = [a for a in extra_args if not a.endswith(".json") and a]
                    unassigned = []
                    for ep in target_eps:
                        before = len(self.server_sessions)
                        self.server_sessions = [s for s in self.server_sessions if s["endpoint"] != ep]
                        if len(self.server_sessions) < before:
                            unassigned.append(ep)
                        self.unassign_calls.append(ep)
                    return subprocess.CompletedProcess(
                        cmd_list, 0, "UNASSIGNED_ENDPOINT:" + ",".join(unassigned) + "\n", ""
                    )
                if "list_assignments" in code:
                    eps = "|".join(s["endpoint"] for s in self.server_sessions)
                    return subprocess.CompletedProcess(cmd_list, 0, f"ASSIGNMENT_ENDPOINTS:{eps}\n", "")
            return subprocess.CompletedProcess(cmd_list, 0, "", "")

        # Handle colab --config <cfg> <subcmd> ...
        cfg_path = None
        args = cmd_list[1:]
        if len(args) >= 2 and args[0] == "--config":
            cfg_path = args[1]
            sub_args = args[2:]
        else:
            sub_args = args
        sub = sub_args[0] if sub_args else ""

        if sub == "version":
            return subprocess.CompletedProcess(cmd_list, 0, "Version: 0.7.5\n", "")

        if sub == "usage":
            with self.lock:
                cnt = len(self.server_sessions)
                rate = self.rate if cnt > 0 else 0.0
                out = (
                    f"Current balance: {self.balance:.2f} compute units\n"
                    f"Usage rate: {rate:.2f}/hr\n"
                    f"Active assignments: {cnt}\n"
                )
            return subprocess.CompletedProcess(cmd_list, 0, out, "")

        if sub == "sessions":
            with self.lock:
                if self.sessions_Sequence:
                    override = self.sessions_Sequence.pop(0)
                    rows = override if override is not None else list(self.server_sessions)
                else:
                    rows = list(self.server_sessions)
                out = self._format_sessions_output(rows, cfg_path)
            return subprocess.CompletedProcess(cmd_list, 0, out, "")

        if sub == "new":
            sname = "session"
            gpu = "CPU"
            for i, tok in enumerate(sub_args):
                if tok in ("-s", "--session", "--name") and i + 1 < len(sub_args):
                    sname = sub_args[i + 1]
                elif tok == "--gpu" and i + 1 < len(sub_args):
                    gpu = sub_args[i + 1].upper()
            with self.lock:
                self.new_calls += 1
                attempt_idx = self.new_calls
            if self.new_handler is not None:
                return self.new_handler(cmd_list, sname, gpu, cfg_path, attempt_idx)
            ep = f"ep-{gpu.lower()}-{attempt_idx}"
            self.add_server_session(sname, ep, gpu, cfg_path)
            if gpu == "G4":
                self.rate = 10.05
            else:
                self.rate = 0.08
            variant = "GPU" if gpu == "G4" else "DEFAULT"
            out = f"[{sname}] {ep} | Hardware: {gpu} | Shape: Standard | Variant: {variant}\n"
            return subprocess.CompletedProcess(cmd_list, 0, out, "")

        if sub in ("stop", "unassign", "rm", "delete"):
            target = None
            for i, tok in enumerate(sub_args[1:], start=1):
                if tok in ("-s", "--session", "--name", "--endpoint") and i + 1 < len(sub_args):
                    target = sub_args[i + 1]
                    break
            if target is None and len(sub_args) >= 2:
                target = sub_args[-1]
            with self.lock:
                if sub == "unassign":
                    self.unassign_calls.append(target or "")
                else:
                    self.stop_calls.append(target or "")
                self.server_sessions = [
                    s for s in self.server_sessions
                    if s["name"] != target and s["endpoint"] != target
                ]
                if cfg_path and target:
                    self._remove_local_config(Path(cfg_path), target)
            return subprocess.CompletedProcess(cmd_list, 0, f"Stopped {target}\n", "")

        if sub == "upload":
            # colab upload -s <sess> <src> <dst>
            sname = ""
            rest = []
            i = 1
            while i < len(sub_args):
                if sub_args[i] in ("-s", "--session") and i + 1 < len(sub_args):
                    sname = sub_args[i + 1]
                    i += 2
                else:
                    rest.append(sub_args[i])
                    i += 1
            src = rest[0] if len(rest) >= 1 else ""
            dst = rest[1] if len(rest) >= 2 else ""
            with self.lock:
                self.uploaded_files.append((sname, src, dst))
            return subprocess.CompletedProcess(cmd_list, 0, "Uploaded\n", "")

        if sub == "exec":
            sname = ""
            script_content = ""
            for i, tok in enumerate(sub_args):
                if tok in ("-s", "--session") and i + 1 < len(sub_args):
                    sname = sub_args[i + 1]
                elif tok == "-f" and i + 1 < len(sub_args) and os.path.isfile(sub_args[i + 1]):
                    script_content = Path(sub_args[i + 1]).read_text(encoding="utf-8", errors="replace")
                elif tok == "-c" and i + 1 < len(sub_args):
                    script_content = sub_args[i + 1]
            with self.lock:
                self.exec_scripts.append((sname, script_content))
            if "BOOT_STATUS_JSON:" in script_content:
                status_json = json.dumps(
                    {
                        "status": "ready",
                        "phase": "completed",
                        "elapsed_sec": 1.2,
                        "gpu_info": "NVIDIA L4/G4 Fake",
                        "comfyui": {"pid": 1234, "port": 8188},
                        "reused_comfyui_env": False,
                        "error": None,
                        "tail": ["ComfyUI ready"],
                    }
                )
                return subprocess.CompletedProcess(cmd_list, 0, f"BOOT_STATUS_JSON:{status_json}\n", "")
            return subprocess.CompletedProcess(cmd_list, 0, "WATCHDOG_OK\n", "")

        return subprocess.CompletedProcess(cmd_list, 0, "", "")

    def make_adapter(self, data_dir: Path | None = None) -> RealColab:
        d = data_dir or self.tmp_path
        return RealColab(str(self.colab_exe), str(d / "colab_sessions.json"), runner=self.runner)


# ==============================================================================
# Write-request security guards (Host / Origin / X-Colab-Panel: 1 + allowlist)
# ==============================================================================


def test_write_guard_rejects_missing_header_wrong_origin_wrong_host(tmp_path):
    app = create_app(
        mode="mock",
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
    )
    with TestClient(app, base_url=BASE_URL) as c:
        # GET / HEAD do not require the X-Colab-Panel header
        assert c.get("/api/health").status_code == 200
        assert c.head("/api/health").status_code in (200, 405)
        assert c.get("/api/sessions").status_code == 200

        # 1) Missing X-Colab-Panel: 1 across POST / DELETE / PUT / PATCH
        for method, path in [
            ("POST", "/api/usage/refresh"),
            ("POST", "/api/power/on"),
            ("DELETE", "/api/mock/session/test-s"),
            ("PUT", "/api/usage/refresh"),
            ("PATCH", "/api/usage/refresh"),
        ]:
            r_no_hdr = c.request(method, path, headers={"Origin": BASE_URL})
            assert r_no_hdr.status_code == 403, f"{method} {path} without header expected 403, got {r_no_hdr.status_code}"
            assert r_no_hdr.json().get("reason") == "missing_panel_header"

            r_bad_val = c.request(method, path, headers={"Origin": BASE_URL, "X-Colab-Panel": "0"})
            assert r_bad_val.status_code == 403

        # 2) Invalid Origin across POST / DELETE
        for bad_origin in ("http://evil.example.com", "http://127.0.0.1:9999", "null"):
            r_post = c.post("/api/usage/refresh", headers={"X-Colab-Panel": "1", "Origin": bad_origin})
            assert r_post.status_code == 403
            assert r_post.json().get("reason") == "invalid_origin"

            r_del = c.delete("/api/mock/session/test-s", headers={"X-Colab-Panel": "1", "Origin": bad_origin})
            assert r_del.status_code == 403
            assert r_del.json().get("reason") == "invalid_origin"

    # 3) Invalid Host across POST / DELETE
    with TestClient(app, base_url="http://evil.host.local:8710") as c_bad_host:
        r_post = c_bad_host.post("/api/usage/refresh", headers={"X-Colab-Panel": "1"})
        assert r_post.status_code == 403
        assert r_post.json().get("reason") == "invalid_host"

        r_del = c_bad_host.delete("/api/mock/session/test-s", headers={"X-Colab-Panel": "1"})
        assert r_del.status_code == 403
        assert r_del.json().get("reason") == "invalid_host"


def test_write_guard_allows_default_loopback_and_config_whitelist(tmp_path):
    _write_cfg(
        tmp_path,
        {
            "allowed_hosts": ["100.64.10.20:8710"],
            "allowed_origins": ["http://100.64.10.20:8710"],
        },
    )
    app = create_app(
        mode="mock",
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
    )
    # Allow 127.0.0.1:<port>
    with TestClient(app, base_url="http://127.0.0.1:8710") as c1:
        assert c1.post("/api/mock/session", json={"accelerator": "CPU", "name": "s-127"}, headers=PANEL_HEADERS).status_code == 200
        assert c1.delete("/api/mock/session/s-127", headers={"X-Colab-Panel": "1"}).status_code == 200

    # Allow localhost:<port>
    with TestClient(app, base_url="http://localhost:8710") as c2:
        hdr = {"X-Colab-Panel": "1", "Origin": "http://localhost:8710"}
        assert c2.post("/api/mock/session", json={"accelerator": "CPU", "name": "s-loc"}, headers=hdr).status_code == 200
        assert c2.delete("/api/mock/session/s-loc", headers=hdr).status_code == 200

    # Allow entries configured in panel_config.json allowlist
    with TestClient(app, base_url="http://100.64.10.20:8710") as c_wl:
        hdr_wl = {"X-Colab-Panel": "1", "Origin": "http://100.64.10.20:8710"}
        assert c_wl.post("/api/mock/session", json={"accelerator": "CPU", "name": "s-wl"}, headers=hdr_wl).status_code == 200
        assert c_wl.delete("/api/mock/session/s-wl", headers=hdr_wl).status_code == 200

    # Reject non-allowlisted address
    with TestClient(app, base_url="http://100.64.10.99:8710") as c_unauth:
        hdr_unauth = {"X-Colab-Panel": "1", "Origin": "http://100.64.10.99:8710"}
        assert c_unauth.post("/api/usage/refresh", headers=hdr_unauth).status_code == 403


# ==============================================================================
# Delayed post-stop balance check independence
# ==============================================================================


def test_post_stop_usage_check_not_cancelled_by_new_session_appearing(tmp_path):
    harness = FakeColabHarness(tmp_path, balance=1000.00)
    _write_cfg(
        tmp_path,
        {
            "h3_dir": str(harness.h3_dir),
            "dev_overrides": True,
            "post_stop_usage_wait_sec": 0.8,
            "post_start_usage_wait_sec": 0.15,
            "poll_interval_active_sec": 0.15,
            "poll_interval_idle_sec": 0.5,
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
        # 1. Start a G4 session (pre-start balance is 1000.00 CCU)
        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-bill-keep",
                "max_minutes": 60,
                "watchdog": False,
                "bootstrap_comfy": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200
        assert r_on.json()["power_on"]["status"] == "ready"
        assert r_on.json()["power_on"]["pre_balance_ccu"] == 1000.00

        # 2. Initiate stop with 0.8s delayed usage check (non-blocking step3 simulating 180s window)
        r_stop = c.post(
            "/api/sessions/g4-bill-keep/stop",
            json={"wait": False, "usage_wait_sec": 0.8, "verify_interval_sec": 0.03},
            headers=PANEL_HEADERS,
        )
        assert r_stop.status_code == 200

        # Wait until step3 enters waiting state
        s3 = {}
        for _ in range(40):
            st = c.get("/api/power/state").json()
            sh = st.get("recent_shutdown") or {}
            s3 = (sh.get("steps") or {}).get("step3_usage_ledger") or {}
            if s3.get("status") in ("waiting", "running", "done"):
                break
            time.sleep(0.05)
        assert s3.get("status") == "waiting", f"Expected step3 waiting, got: {s3}"

        # 3. Inside the 0.8s window, a new session appears and triggers its 0.15s post-start usage check.
        # Set settled post-stop balance to 997.50 (2.50 CCU consumed).
        harness.balance = 997.50
        harness.add_server_session("cpu-new-other", "ep-cpu-other", "CPU", str(tmp_path / "colab_sessions.json"))

        # Wait for both the new session check and the original 0.8s post-stop check to finish
        completed_s3 = None
        for _ in range(60):
            st = c.get("/api/power/state").json()
            sh = st.get("recent_shutdown") or {}
            s3 = (sh.get("steps") or {}).get("step3_usage_ledger") or {}
            if s3.get("status") == "done":
                completed_s3 = s3
                break
            time.sleep(0.05)

        assert completed_s3 is not None, "Post-stop delayed usage check was cancelled or never finished"
        assert completed_s3["before_balance_ccu"] == 1000.00
        assert completed_s3["after_balance_ccu"] == 997.50
        assert round(completed_s3["delta_ccu"], 2) == 2.50
        # In real mode, post-stop wait < 180s is strictly flagged as estimated
        assert completed_s3["ccu_is_estimate"] is True

        # Verify delta is recorded in the ledger and flagged as estimated
        led = c.get("/api/ledger").json()
        matched = [e for e in led["entries"] if e.get("session") == "g4-bill-keep"]
        assert len(matched) == 1
        assert round(matched[0]["ccu"], 2) == 2.50
        assert matched[0]["ccu_is_estimate"] is True


# ==============================================================================
# panel_config.json loading and read-only isolation for external sessions
# ==============================================================================


def test_panel_config_colab_exe_host_alias_and_external_sessions_readonly(tmp_path):
    ext_dir = tmp_path / "other_project"
    ext_dir.mkdir(parents=True)
    ext_sessions_file = ext_dir / "colab_sessions.json"
    secret_tok = "TOP_SECRET_TOK_VALUE_999"
    secret_ref = "TOP_SECRET_REFRESH_888"
    ext_payload = {
        "sessions": {
            "muse-external-job": {
                "endpoint": "gpu-g4-ext-777",
                "accelerator": "G4",
                "access" + "_token": secret_tok,
                "refresh" + "_token": secret_ref,
                "internal_note": "PRIVATE_DO_NOT_EXPOSE",
            }
        }
    }
    raw_ext_bytes = json.dumps(ext_payload, ensure_ascii=False, indent=2).encode("utf-8")
    ext_sessions_file.write_bytes(raw_ext_bytes)

    missing_custom_exe = tmp_path / "custom_dir" / "my_colab_cli.exe"
    _write_cfg(
        tmp_path,
        {
            "colab_exe": str(missing_custom_exe),
            "host_alias": "workstation-alpha",
            "external_session_configs": [str(ext_dir)],
        },
    )

    # 1) Without custom adapter, verify colab_exe and host_alias load from panel_config.json
    app_cfg_probe = create_app(
        mode="real",
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app_cfg_probe, base_url=BASE_URL) as c_probe:
        env = c_probe.get("/api/env").json()
        assert env["host"] == "workstation-alpha"
        assert env["colab"]["exe"] == str(missing_custom_exe)

    # 2) Verify external session detection, zero secret leakage, and stop/unassign protection
    harness = FakeColabHarness(tmp_path)
    _write_cfg(
        tmp_path,
        {
            "colab_exe": str(missing_custom_exe),
            "host_alias": "workstation-alpha",
            "external_session_configs": [str(ext_dir)],
            "h3_dir": str(harness.h3_dir),
            "dev_overrides": True,
        },
    )
    # Server has an unnamed [?] instance whose endpoint matches external project config
    harness.add_server_session(None, "gpu-g4-ext-777", "G4", config_path=None)

    app = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app, base_url=BASE_URL) as c:
        sess_resp = None
        for _ in range(30):
            sess_resp = c.get("/api/sessions").json()
            if sess_resp.get("sessions"):
                break
            time.sleep(0.05)
        assert sess_resp and len(sess_resp["sessions"]) == 1
        s = sess_resp["sessions"][0]
        assert s["endpoint"] == "gpu-g4-ext-777"
        assert s["owner"] == "external"
        assert s["external"] is True
        assert s["external_name"] == "muse-external-job"
        assert s["can_stop"] is False
        assert s["can_unassign_orphan"] is False
        assert s["panel_orphan"] is False

        # Ensure no API endpoint leaks sensitive fields from external config
        dump_all = json.dumps(
            {
                "sessions": sess_resp,
                "env": c.get("/api/env").json(),
                "power": c.get("/api/power/state").json(),
                "timeline": c.get("/api/timeline").json(),
            },
            ensure_ascii=False,
        )
        assert secret_tok not in dump_all
        assert secret_ref not in dump_all
        assert "PRIVATE_DO_NOT_EXPOSE" not in dump_all

        # Stopping or unassigning the external session is rejected (403)
        r_stop1 = c.post("/api/sessions/muse-external-job/stop", headers=PANEL_HEADERS)
        assert r_stop1.status_code == 403
        r_stop2 = c.post("/api/power/stop", json={"session_name": "muse-external-job"}, headers=PANEL_HEADERS)
        assert r_stop2.status_code == 403
        r_unassign = c.post(
            "/api/sessions/orphan/unassign",
            json={"endpoint": "gpu-g4-ext-777"},
            headers=PANEL_HEADERS,
        )
        assert r_unassign.status_code == 403
        assert len(harness.stop_calls) == 0 and len(harness.unassign_calls) == 0

    # External config file remains completely untouched
    assert ext_sessions_file.read_bytes() == raw_ext_bytes


# ==============================================================================
# Polling tiers (60s idle / 5s active), SSE 0->1 instant wakeup, auto-stop timer
# ==============================================================================


def test_poll_interval_tiers_and_sse_wakeup(tmp_path):
    import uvicorn

    harness = FakeColabHarness(tmp_path)
    _write_cfg(tmp_path, {"h3_dir": str(harness.h3_dir), "dev_overrides": True})
    # Default tiers: idle 60s, active 5s
    app = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(base + "/api/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)

        # After initial poll with no sessions and no SSE subscribers -> idle 60s tier
        for _ in range(40):
            if any("sessions" in cmd for cmd in harness.calls):
                break
            time.sleep(0.05)
        env_idle = httpx.get(base + "/api/env", timeout=2).json()
        assert env_idle["poll_interval_sec"] == 60.0

        # Inject a new session; during 60s idle sleep, it is not polled within 0.25s
        calls_before = sum(1 for cmd in harness.calls if "sessions" in cmd)
        harness.add_server_session("wake-cpu", "ep-wake-1", "CPU", str(tmp_path / "colab_sessions.json"))
        time.sleep(0.25)
        assert sum(1 for cmd in harness.calls if "sessions" in cmd) == calls_before

        # First SSE connection (0 -> 1 subscribers) must immediately wake polling and switch to 5s tier
        got_wake = threading.Event()
        active_interval_seen = []

        def sse_reader():
            with httpx.stream("GET", base + "/api/stream", timeout=10) as r:
                ev = None
                for line in r.iter_lines():
                    if line.startswith("event:"):
                        ev = line[6:].strip()
                    elif line.startswith("data:") and ev == "status":
                        payload = json.loads(line[5:])
                        p_int = (payload.get("power") or {}).get("poll_interval_sec")
                        if p_int is not None:
                            active_interval_seen.append(p_int)
                        sess_list = (payload.get("sessions") or {}).get("sessions") or []
                        if any(x.get("name") == "wake-cpu" for x in sess_list):
                            got_wake.set()
                            return

        t0 = time.monotonic()
        t_sse = threading.Thread(target=sse_reader, daemon=True)
        t_sse.start()
        assert got_wake.wait(timeout=3.0), "SSE subscriber 0->1 failed to wake poll loop immediately"
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0
        # Active session keeps poll tier at 5.0s
        assert httpx.get(base + "/api/env", timeout=2).json()["poll_interval_sec"] == 5.0
        t_sse.join(timeout=2)
    finally:
        server.should_exit = True
        th.join(timeout=10)


def test_auto_stop_timer_independent_of_polling(tmp_path):
    harness = FakeColabHarness(tmp_path)
    # Set both active and idle polling to 60s to prove auto-stop uses an independent timer
    _write_cfg(
        tmp_path,
        {
            "h3_dir": str(harness.h3_dir),
            "dev_overrides": True,
            "poll_interval_active_sec": 60.0,
            "poll_interval_idle_sec": 60.0,
            "post_stop_usage_wait_sec": 0.05,
            "stop_verify_interval_sec": 0.05,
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
        # max_minutes=0.01 (0.6s) triggers automatic stop on expiry
        r = c.post(
            "/api/power/on",
            json={
                "accelerator": "CPU",
                "session_name": "cpu-autostop",
                "max_minutes": 0.01,
                "watchdog": False,
                "bootstrap_comfy": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r.status_code == 200 and r.json()["power_on"]["status"] == "ready"

        # Well under the 60s poll interval (wait <= 3s), auto-stop timer completes shutdown and zero verification
        stopped_sh = None
        for _ in range(60):
            st = c.get("/api/power/state").json()
            sh = st.get("recent_shutdown")
            if sh and sh.get("session_name") == "cpu-autostop" and sh.get("trigger") == "auto_timeout":
                if sh["steps"]["step2_verify_zero"]["status"] == "done":
                    stopped_sh = sh
                    break
            time.sleep(0.05)
        assert stopped_sh is not None, f"Independent auto-stop timer did not fire: {c.get('/api/power/state').json()}"
        assert "cpu-autostop" in harness.stop_calls
        # Clean first-try stop should not trigger retry or unassign fallback
        assert stopped_sh["steps"]["step2_verify_zero"]["retried_stop"] is False
        assert stopped_sh["steps"]["step2_verify_zero"]["used_unassign_fallback"] is False


# ==============================================================================
# Verified-zero requires two consecutive misses from colab sessions
# ==============================================================================


def test_two_consecutive_misses_required_for_verified_zero(tmp_path):
    harness = FakeColabHarness(tmp_path)
    cfg_file = str(tmp_path / "colab_sessions.json")
    harness.add_server_session("cpu-flap", "ep-flap-1", "CPU", cfg_file)

    _write_cfg(
        tmp_path,
        {
            "h3_dir": str(harness.h3_dir),
            "dev_overrides": True,
            "poll_interval_active_sec": 60.0,
            "poll_interval_idle_sec": 60.0,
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

        def run_poll():
            c.portal.call(panel.poll_once)

        # Initial online state has missing_streak == 0
        run_poll()
        s0 = c.get("/api/sessions").json()["sessions"][0]
        assert s0["name"] == "cpu-flap" and s0["missing_streak"] == 0

        # Simulate a single missed poll (empty server list) -> must NOT mark gone/zero
        with harness.lock:
            harness.server_sessions.clear()
        run_poll()
        sess_after_one_miss = c.get("/api/sessions").json()["sessions"]
        assert len(sess_after_one_miss) == 1, "Single missed poll must not mark session gone"
        assert sess_after_one_miss[0]["missing_streak"] == 1
        hist1 = c.get("/api/sessions/history").json()["sessions"]
        assert hist1[0]["ended_at"] is None and hist1[0]["verified_zero"] is False

        # Reappears on next poll -> missing_streak resets to 0
        harness.add_server_session("cpu-flap", "ep-flap-1", "CPU", cfg_file)
        run_poll()
        sess_recovered = c.get("/api/sessions").json()["sessions"]
        assert len(sess_recovered) == 1 and sess_recovered[0]["missing_streak"] == 0

        # Truly gone: 1st miss -> still kept
        with harness.lock:
            harness.server_sessions.clear()
        run_poll()
        assert len(c.get("/api/sessions").json()["sessions"]) == 1

        # 2nd consecutive miss -> formally marked gone with verified_zero=True
        run_poll()
        assert c.get("/api/sessions").json()["sessions"] == []
        hist_final = c.get("/api/sessions/history").json()["sessions"]
        assert hist_final[0]["ended_at"] is not None
        assert hist_final[0]["verified_gone"] is True
        assert hist_final[0]["verified_zero"] is True


# ==============================================================================
# Core power lifecycle: defaults & watchdog timeout, retry reap, orphans, crash recovery
# ==============================================================================


def test_power_on_defaults_and_watchdog_idle_timeout(tmp_path):
    harness = FakeColabHarness(tmp_path)
    _write_cfg(tmp_path, {"h3_dir": str(harness.h3_dir), "dev_overrides": True})
    app = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app, base_url=BASE_URL) as c:
        # 1) Verify state and preflight defaults
        st = c.get("/api/power/state").json()
        assert st["defaults"]["run_approved_tasks"] is False
        assert st["defaults"]["max_minutes"] == 90
        assert st["defaults"]["watchdog"] is True

        pre = c.post("/api/power/preflight", headers=PANEL_HEADERS).json()
        assert pre["defaults"]["run_approved_tasks"] is False
        assert pre["defaults"]["max_minutes"] == 90

        # 2) Passing run_approved_tasks=True with no approved tasks -> 422 rejected
        r_bad = c.post(
            "/api/power/on",
            json={"accelerator": "CPU", "run_approved_tasks": True, "wait": True},
            headers=PANEL_HEADERS,
        )
        assert r_bad.status_code == 422

        # 3) Default power-on (watchdog_queue_idle_timeout_sec == 90 * 60 == 5400)
        r_def = c.post(
            "/api/power/on",
            json={"accelerator": "CPU", "session_name": "cpu-wd-90", "wait": True},
            headers=PANEL_HEADERS,
        )
        assert r_def.status_code == 200
        po = r_def.json()["power_on"]
        assert po["status"] == "ready"
        assert po["run_approved_tasks"] is False
        assert po["max_minutes"] == 90
        assert po["watchdog"] is True
        assert po["watchdog_queue_idle_timeout_sec"] == 5400
        assert po["watchdog_heartbeat_timeout_sec"] == 900
        assert po["watchdog_max_uptime_sec"] == (90 + 15) * 60

        # Verify isolated --config <data_dir>/colab_sessions.json and remote watchdog timeout 5400
        new_cmds = [cmd for cmd in harness.calls if "new" in cmd]
        assert new_cmds and new_cmds[0][1:3] == ["--config", str(tmp_path / "colab_sessions.json")]
        if harness.exec_scripts:
            joined_scripts = "\n".join(sc for _, sc in harness.exec_scripts)
            assert "5400" in joined_scripts

        # Stop first session and test custom max_minutes=45 -> watchdog_queue_idle_timeout_sec == 2700
        c.post(
            "/api/sessions/cpu-wd-90/stop",
            json={"wait": True, "usage_wait_sec": 0.02, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        r_45 = c.post(
            "/api/power/on",
            json={"accelerator": "CPU", "session_name": "cpu-wd-45", "max_minutes": 45, "wait": True},
            headers=PANEL_HEADERS,
        )
        assert r_45.status_code == 200
        po45 = r_45.json()["power_on"]
        assert po45["watchdog_queue_idle_timeout_sec"] == 2700
        assert po45["watchdog_max_uptime_sec"] == (45 + 15) * 60


def test_power_on_failure_reaps_orphan_before_retry_max_3(tmp_path):
    harness = FakeColabHarness(tmp_path)
    # Pre-existing external unnamed orphan ep-preexisting must never be reaped on retry
    harness.add_server_session(None, "ep-preexisting", "CPU", config_path=None)

    events_order: list[str] = []

    def flaky_new(cmd_list, sname, gpu, cfg_path, attempt_idx):
        events_order.append(f"new:{attempt_idx}")
        if attempt_idx <= 2:
            # Simulate colab new failing while server silently allocates a leaked orphan
            leak_ep = f"ep-leak-{attempt_idx}"
            harness.add_server_session(None, leak_ep, gpu, config_path=None)
            return subprocess.CompletedProcess(cmd_list, 1, "", "503 Service Unavailable")
        # Before attempt 3, both previous leaked orphans must already be reaped
        active_eps = {s["endpoint"] for s in harness.server_sessions}
        assert "ep-leak-1" not in active_eps and "ep-leak-2" not in active_eps, "Leaked orphans not reaped before retry"
        assert "ep-preexisting" in active_eps, "Pre-existing external session was wrongly reaped"
        harness.add_server_session(sname, "ep-ok-3", gpu, cfg_path)
        return subprocess.CompletedProcess(
            cmd_list, 0, f"[{sname}] ep-ok-3 | Hardware: {gpu} | Shape: Standard | Variant: GPU\n", ""
        )

    harness.new_handler = flaky_new
    _write_cfg(tmp_path, {"h3_dir": str(harness.h3_dir), "dev_overrides": True})
    app = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app, base_url=BASE_URL) as c:
        r = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-retry-ok",
                "watchdog": False,
                "max_retries": 3,
                "retry_wait_sec": 0.02,
                "orphan_recheck_count": 1,
                "orphan_recheck_wait_sec": 0.02,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r.status_code == 200
        po = r.json()["power_on"]
        assert po["status"] == "ready"
        assert po["attempt"] == 3
        assert set(po["reaped_endpoints"]) >= {"ep-leak-1", "ep-leak-2"}
        assert "ep-preexisting" not in po["reaped_endpoints"]

        # Test 3 consecutive failures: stop after max 3 attempts without attempting a 4th
        c.post(
            "/api/sessions/g4-retry-ok/stop",
            json={"wait": True, "usage_wait_sec": 0.02, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        harness.new_calls = 0

        def always_fail_new(cmd_list, sname, gpu, cfg_path, attempt_idx):
            harness.add_server_session(None, f"ep-fail-{attempt_idx}", gpu, config_path=None)
            return subprocess.CompletedProcess(cmd_list, 1, "", "Timeout allocating")

        harness.new_handler = always_fail_new
        r_fail = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-always-fail",
                "watchdog": False,
                "max_retries": 3,
                "retry_wait_sec": 0.02,
                "orphan_recheck_count": 2,
                "orphan_recheck_wait_sec": 0.02,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        po_fail = r_fail.json()["power_on"]
        assert po_fail["status"] == "failed"
        assert harness.new_calls == 3, f"Expected max 3 attempts, got {harness.new_calls}"
        remaining_eps = {s["endpoint"] for s in harness.server_sessions}
        assert remaining_eps == {"ep-preexisting"}


def test_orphan_unassign_only_allows_panel_created_orphan(tmp_path):
    harness = FakeColabHarness(tmp_path)
    # 1. Pre-existing external unnamed [?] orphan
    harness.add_server_session(None, "ep-external-pre", "G4", config_path=None)

    # 2. Simulate colab new timing out while server allocates unnamed orphan ep-panel-late
    def timeout_new(cmd_list, sname, gpu, cfg_path, attempt_idx):
        harness.add_server_session(None, "ep-panel-late", gpu, config_path=None)
        raise subprocess.TimeoutExpired(cmd_list, timeout=1)

    harness.new_handler = timeout_new
    _write_cfg(tmp_path, {"h3_dir": str(harness.h3_dir), "dev_overrides": True})
    app = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app, base_url=BASE_URL) as c:
        # Pass orphan_recheck_count=0 so panel-created orphan remains for explicit single-endpoint unassign
        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-timeout-orphan",
                "watchdog": False,
                "max_retries": 1,
                "retry_wait_sec": 0.01,
                "orphan_recheck_count": 0,
                "orphan_recheck_wait_sec": 0.01,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.json()["power_on"]["status"] == "failed"

        sess_map = {s["endpoint"]: s for s in c.get("/api/sessions").json()["sessions"]}
        assert "ep-external-pre" in sess_map and "ep-panel-late" in sess_map

        # Pre-existing external orphan: unassign forbidden (403)
        s_pre = sess_map["ep-external-pre"]
        assert s_pre["panel_orphan"] is False and s_pre["can_unassign_orphan"] is False
        r_reject = c.post(
            "/api/sessions/orphan/unassign",
            json={"endpoint": "ep-external-pre"},
            headers=PANEL_HEADERS,
        )
        assert r_reject.status_code == 403

        # Panel-created orphan from this boot: allowed for single-endpoint unassign
        s_late = sess_map["ep-panel-late"]
        assert s_late["panel_orphan"] is True and s_late["can_unassign_orphan"] is True
        r_ok = c.post(
            "/api/sessions/orphan/unassign",
            json={"endpoint": "ep-panel-late", "wait": True, "usage_wait_sec": 0.02, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["unassigned_endpoint"] == "ep-panel-late"

        # Verify only ep-panel-late was unassigned while ep-external-pre remains intact
        remaining = [s["endpoint"] for s in c.get("/api/sessions").json()["sessions"]]
        assert remaining == ["ep-external-pre"]


def test_crash_restart_recovers_running_session_and_pending_shutdown(tmp_path):
    harness = FakeColabHarness(tmp_path, balance=500.00)
    _write_cfg(
        tmp_path,
        {
            "h3_dir": str(harness.h3_dir),
            "dev_overrides": True,
            "poll_interval_active_sec": 60.0,
            "poll_interval_idle_sec": 60.0,
        },
    )
    # --- Stage 1: old process starts two sessions; one enters step3 waiting, the other stays running ---
    app1 = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app1, base_url=BASE_URL) as c1:
        r1 = c1.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "g4-half-stop",
                "max_minutes": 60,
                "watchdog": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r1.status_code == 200

        # Stop with 0.9s usage wait; once step3 enters waiting, exit app1 to simulate restart
        c1.post(
            "/api/sessions/g4-half-stop/stop",
            json={"wait": False, "usage_wait_sec": 0.9, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        for _ in range(40):
            sh = c1.get("/api/power/state").json().get("recent_shutdown") or {}
            if (sh.get("steps") or {}).get("step3_usage_ledger", {}).get("status") == "waiting":
                break
            time.sleep(0.03)

        # Start another running session cpu-keep-alive (30 minutes max)
        r2 = c1.post(
            "/api/power/on",
            json={
                "accelerator": "CPU",
                "session_name": "cpu-keep-alive",
                "max_minutes": 30,
                "watchdog": False,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r2.status_code == 200

    # Simulate 1.25 CCU billed on settled stop
    harness.balance = 498.75

    # --- Stage 2: new process boots on same data_dir, recovers running session and unfinished ledger check ---
    app2 = create_app(
        mode="real",
        adapter=harness.make_adapter(tmp_path),
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
        startup_usage=False,
    )
    with TestClient(app2, base_url=BASE_URL) as c2:
        recovered_sess = None
        for _ in range(40):
            sessions = c2.get("/api/sessions").json().get("sessions") or []
            for s in sessions:
                if s["name"] == "cpu-keep-alive":
                    recovered_sess = s
                    break
            if recovered_sess and recovered_sess.get("recovered"):
                break
            time.sleep(0.05)

        assert recovered_sess is not None, "Failed to recover running session cpu-keep-alive after restart"
        assert recovered_sess["owner"] == "panel"
        assert recovered_sess["panel_managed"] is True
        assert recovered_sess["recovered"] is True
        assert recovered_sess["can_stop"] is True
        assert recovered_sess["remaining_seconds"] is not None and 0 < recovered_sess["remaining_seconds"] <= 1800

        # Wait for unfinished g4-half-stop post-stop ledger check to resume and write entry
        ledger_hit = None
        for _ in range(50):
            entries = c2.get("/api/ledger").json()["entries"]
            matches = [e for e in entries if e.get("session") == "g4-half-stop"]
            if matches:
                ledger_hit = matches[0]
                break
            time.sleep(0.05)
        assert ledger_hit is not None, "Unfinished post-stop ledger reconciliation did not resume after restart"
        assert round(ledger_hit["ccu"], 2) == 1.25
        # In real mode, wait < 180s is strictly marked as estimated
        assert ledger_hit["ccu_is_estimate"] is True


# ==============================================================================
# Three-step shutdown state machine and mock fault injection
# ==============================================================================


def test_shutdown_three_steps_state_machine_and_mock_behavior(tmp_path):
    harness = FakeColabHarness(tmp_path)
    _write_cfg(tmp_path, {"h3_dir": str(harness.h3_dir)})
    app = create_app(
        mode="mock",
        data_dir=str(tmp_path),
        seed_path=str(tmp_path / "seed.json"),
        static_dir=str(tmp_path / "static"),
    )
    with TestClient(app, base_url=BASE_URL) as c:
        # 1) Normal boot + full 3-step shutdown flow (ccu_burn=1.50)
        r_beh = c.post(
            "/api/mock/behavior",
            json={"new_behavior": "ok", "ccu_burn": 1.50, "bootstrap_polls": 1},
            headers=PANEL_HEADERS,
        )
        assert r_beh.status_code == 200

        r_on = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "mock-g4-3step",
                "max_minutes": 45,
                "watchdog": True,
                "bootstrap_comfy": True,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        assert r_on.status_code == 200
        po = r_on.json()["power_on"]
        assert po["status"] == "ready"

        # Execute 3-step shutdown synchronously
        r_stop = c.post(
            "/api/sessions/mock-g4-3step/stop",
            json={"wait": True, "usage_wait_sec": 0.05, "verify_interval_sec": 0.02},
            headers=PANEL_HEADERS,
        )
        assert r_stop.status_code == 200
        sh = r_stop.json()["shutdown"]
        assert sh["overall_status"] == "completed"
        assert sh["trigger"] == "manual"

        s1 = sh["steps"]["step1_stop"]
        s2 = sh["steps"]["step2_verify_zero"]
        s3 = sh["steps"]["step3_usage_ledger"]
        assert s1["status"] == "done" and s1["started_at"] and s1["finished_at"]
        assert s2["status"] == "done" and s2["consecutive_absent"] >= 2
        assert s2["retried_stop"] is False and s2["used_unassign_fallback"] is False
        assert s3["status"] == "done"
        assert round(s3["delta_ccu"], 2) == 1.50
        assert s3["ledger_id"]

        # Verify entry exists in ledger
        led = c.get("/api/ledger").json()
        hit = [e for e in led["entries"] if e["id"] == s3["ledger_id"]]
        assert len(hit) == 1 and round(hit[0]["ccu"], 2) == 1.50

        # 2) Mock fail_once retries and automatically reaps leaked orphan
        c.post("/api/mock/behavior", json={"new_behavior": "fail_once", "ccu_burn": 0.50}, headers=PANEL_HEADERS)
        r_on2 = c.post(
            "/api/power/on",
            json={
                "accelerator": "G4",
                "session_name": "mock-g4-retry",
                "watchdog": False,
                "retry_wait_sec": 0.02,
                "orphan_recheck_count": 1,
                "orphan_recheck_wait_sec": 0.02,
                "wait": True,
            },
            headers=PANEL_HEADERS,
        )
        po2 = r_on2.json()["power_on"]
        assert po2["status"] == "ready" and po2["attempt"] == 2 and len(po2["reaped_endpoints"]) == 1


# ==============================================================================
# Static asset contracts and open-source code hygiene checks
# ==============================================================================


class _CheckboxInspector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inputs: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        if tag.lower() == "input":
            self.inputs.append({k.lower(): v for k, v in attrs})


def test_static_assets_header_and_power_modal_defaults():
    static_dir = Path(APP_DIR) / "panel" / "static"
    common_js = (static_dir / "js" / "common.js").read_text(encoding="utf-8")

    # 1. common.js must inject X-Colab-Panel header on non-GET/HEAD requests
    assert "X-Colab-Panel" in common_js, "common.js is missing X-Colab-Panel header injection"

    # 2. Power-on modal must include 'Run approved tasks after boot' and never default checked
    all_front_files = list(static_dir.glob("*.html")) + list((static_dir / "js").glob("*.js"))
    combined_front = "\n".join(p.read_text(encoding="utf-8") for p in all_front_files)
    assert "Run approved tasks after boot" in combined_front, (
        "Frontend static assets are missing 'Run approved tasks after boot' label"
    )

    found_po_run_inputs = 0
    for html_file in static_dir.glob("*.html"):
        text = html_file.read_text(encoding="utf-8")
        parser = _CheckboxInspector()
        parser.feed(text)
        for inp in parser.inputs:
            ident = " ".join(str(v or "") for v in inp.values()).lower()
            if inp.get("id") == "po-run" or "approved" in ident or "run_approved" in ident or "run-approved" in ident:
                found_po_run_inputs += 1
                assert "checked" not in inp, f"{html_file.name} hardcodes default checked on #po-run checkbox: {inp}"
    assert found_po_run_inputs >= 2, (
        "Both overview.html and ledger.html must include an unchecked 'Run approved tasks after boot' checkbox (#po-run)"
    )

    # Check any dynamically built <input> fragments in JS templates do not hardcode checked
    for m in re.finditer(r"<input[^>]*>", combined_front, flags=re.IGNORECASE):
        tag_str = m.group(0)
        if re.search(r"approved|run_approved", tag_str, flags=re.IGNORECASE):
            assert not re.search(r"\bchecked\b", tag_str, flags=re.IGNORECASE), (
                f"Frontend template hardcodes default checked on approved-tasks input: {tag_str}"
            )

    # 3. Open-source code hygiene: no legacy undocumented file refs, no UTF-8 BOM, no hardcoded user paths
    forbidden_contract = "CONTRACT" + ".md"
    forbidden_win_users = "C:" + chr(92) + "Users" + chr(92)
    for py_or_fe in Path(APP_DIR).rglob("*"):
        if not py_or_fe.is_file() or "__pycache__" in py_or_fe.parts:
            continue
        if py_or_fe.suffix.lower() not in (".py", ".js", ".html", ".css"):
            continue
        raw_bytes = py_or_fe.read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {py_or_fe}"
        content = raw_bytes.decode("utf-8", errors="ignore")
        assert forbidden_contract not in content, f"{py_or_fe} still references {forbidden_contract}"
        assert forbidden_win_users not in content, f"{py_or_fe} contains hardcoded user path literal"
