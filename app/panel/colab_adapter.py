"""Remote Colab runtime adapter layer: ColabAdapter interface + RealColab
(subprocess wrapper around google-colab-cli) + MockColab (local simulator).

Safety & operational boundaries:
- All CLI invocations pass an isolated `--config <data_dir>/colab_sessions.json`.
- If the CLI executable is blocked by OS application-control policies, the adapter
  fails immediately, caches the blocked state, and never retries or attempts bypasses.
- Subprocess output lines containing Authorization / Bearer / token markers are
  entirely replaced with `[REDACTED]` before logging or returning.
- Credential files are never read or printed.
- Orphan reclamation strictly unassigns a single specified endpoint and never
  performs bulk teardown across unrelated sessions.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable

from .config import resolve_colab_exe, resolve_python_for_colab

_SECRET_MARKERS_EXACT = (
    "Authorization:",
    "colab-runtime-proxy-token",
    "Bearer ",
    "access_token",
    "refresh_token",
)
_SECRET_RE = re.compile(r"authorization|bearer|token", re.IGNORECASE)

# Windows Smart App Control / Code Integrity block indicators (WinError 4551 / 4556)
_BLOCK_WINERRORS = {4551, 4556}
_BLOCK_TEXT_RE = re.compile(r"Application Control|Smart App Control|CodeIntegrity", re.IGNORECASE)


def redact(text: str | None) -> str:
    """Line-level redaction: replace any line containing credential markers with [REDACTED]."""
    if not text:
        return ""
    out = []
    for line in str(text).splitlines():
        if any(m in line for m in _SECRET_MARKERS_EXACT) or _SECRET_RE.search(line):
            out.append("[REDACTED]")
        else:
            out.append(line)
    return "\n".join(out).strip()


class ColabError(Exception):
    """Colab CLI invocation failure. message is redacted; blocked=True indicates OS policy block."""

    def __init__(self, message: str, blocked: bool = False, raw: str = "", timed_out: bool = False):
        super().__init__(message)
        self.message = message
        self.blocked = blocked
        self.raw = raw
        self.timed_out = timed_out


@dataclass
class SessionInfo:
    # name=None corresponds to CLI `[?]`: an assignment not tracked in this workbench's
    # isolated colab_sessions.json (either external or a late-arriving orphan).
    name: str | None
    accelerator: str          # "G4" / "CPU" / raw accelerator label
    endpoint: str | None
    orphan: bool              # True when CLI prints [?]
    shape: str | None = None
    variant: str | None = None


@dataclass
class UsageInfo:
    balance_ccu: float | None
    reported_rate_ccu_per_hour: float | None
    assignments: int | None
    source: str               # "colab usage" | "mock"
    raw: str = ""


# ---------------------------------------------------------------- CLI Parsers

_USAGE_BALANCE_RE = re.compile(r"Current balance:\s*(-?[\d.,]+)\s*compute units", re.IGNORECASE)
_USAGE_RATE_RE = re.compile(r"Usage rate:\s*(-?[\d.,]+)\s*/\s*hr", re.IGNORECASE)
_USAGE_ASSIGN_RE = re.compile(r"Active assignments:\s*(\d+)", re.IGNORECASE)
_SESSION_LINE_RE = re.compile(r"^\s*\[([^\]]+)\]\s+([^\s|]+)\s*(.*)$")
_NO_SESSIONS_TEXT = "No active sessions found on server"
_VERSION_RE = re.compile(r"Version:\s*(\S+)")


def _to_float(s: str) -> float:
    return float(s.replace(",", ""))


# Strip google-colab-cli 0.7.5 upgrade reminder banner lines before parsing
_BANNER_PREFIXES = ("[colab] A new version", "[colab] Run '", "[colab] To silence")


def strip_banner(text: str | None) -> str:
    lines = [
        ln
        for ln in (text or "").splitlines()
        if ln.strip() and not ln.strip().startswith(_BANNER_PREFIXES)
    ]
    return "\n".join(lines)


def parse_usage(text: str) -> UsageInfo:
    m = _USAGE_BALANCE_RE.search(text or "")
    if not m:
        raise ColabError(f"Failed to parse colab usage output: {redact(text)[:500]}")
    rate = _USAGE_RATE_RE.search(text)
    cnt = _USAGE_ASSIGN_RE.search(text)
    return UsageInfo(
        balance_ccu=_to_float(m.group(1)),
        reported_rate_ccu_per_hour=_to_float(rate.group(1)) if rate else None,
        assignments=int(cnt.group(1)) if cnt else None,
        source="colab usage",
        raw=redact(text),
    )


def parse_sessions(text: str) -> list[SessionInfo]:
    result: list[SessionInfo] = []
    saw_empty = _NO_SESSIONS_TEXT in (text or "")
    for line in (text or "").splitlines():
        m = _SESSION_LINE_RE.match(line)
        if not m:
            continue
        name, endpoint, rest = m.group(1).strip(), m.group(2).strip(), m.group(3)
        if name == "colab":  # "[colab] ..." is an informational banner, not a session
            continue
        fields = {}
        for part in rest.split("|"):
            if ":" in part:
                k, v = part.split(":", 1)
                fields[k.strip().lower()] = v.strip()
        hw = fields.get("hardware", "?")
        if hw == "NONE":
            hw = "CPU"
        orphan = name == "?"
        result.append(
            SessionInfo(
                name=None if orphan else name,
                accelerator=hw,
                endpoint=endpoint,
                orphan=orphan,
                shape=fields.get("shape"),
                variant=fields.get("variant"),
            )
        )
    if not result and not saw_empty and (text or "").strip():
        raise ColabError(f"Failed to parse colab sessions output: {redact(text)[:500]}")
    return result


def parse_version(text: str) -> str | None:
    m = _VERSION_RE.search(text or "")
    return m.group(1) if m else None


# ---------------------------------------------------------------- Abstract Interface


class ColabAdapter(ABC):
    kind = "abstract"

    @abstractmethod
    def usage(self) -> UsageInfo: ...

    @abstractmethod
    def sessions(self) -> list[SessionInfo]: ...

    @abstractmethod
    def version(self) -> str: ...

    @abstractmethod
    def new_session(
        self,
        session_name: str,
        accelerator: str = "G4",
        timeout_sec: float = 420,
    ) -> str: ...

    @abstractmethod
    def stop_session(self, session_name: str, timeout_sec: float = 120) -> str: ...

    @abstractmethod
    def upload_file(
        self,
        session_name: str,
        local_path: str,
        remote_path: str,
        timeout_sec: float = 240,
    ) -> str: ...

    @abstractmethod
    def download_file(
        self,
        session_name: str,
        remote_path: str,
        local_path: str,
        timeout_sec: float = 300,
    ) -> str: ...

    @abstractmethod
    def exec_file(
        self,
        session_name: str,
        script_path: str,
        remote_timeout_sec: int = 120,
        env_vars: dict[str, str] | None = None,
        timeout_sec: float = 150,
    ) -> str: ...

    @abstractmethod
    def unassign_endpoint(
        self,
        endpoint: str,
        session_name: str | None = None,
        timeout_sec: float = 60,
    ) -> str: ...


Runner = Callable[..., subprocess.CompletedProcess]


class RealColab(ColabAdapter):
    """Subprocess adapter for google-colab-cli using an isolated --config session store."""

    kind = "real"

    def __init__(
        self,
        exe: str | None,
        config_path: str,
        timeout_sec: int = 60,
        runner: Runner | None = None,
        cfg: dict | None = None,
    ):
        self.exe = resolve_colab_exe(exe, cfg=cfg)
        self.python_exe = resolve_python_for_colab(self.exe)
        self.config_path = config_path
        self.timeout_sec = timeout_sec
        self._runner = runner or subprocess.run
        self._state_lock = threading.Lock()
        # Remember OS application-control blocks to avoid repeated spawns
        self.blocked_error: str | None = None

    def _check_executable(self) -> None:
        with self._state_lock:
            if self.blocked_error:
                raise ColabError(self.blocked_error, blocked=True)
        has_sep = os.path.sep in self.exe or (os.path.altsep and os.path.altsep in self.exe)
        if has_sep and not os.path.isfile(self.exe):
            raise ColabError(f"Colab CLI executable not found: {self.exe}")

    def _invoke(self, cmd: list[str], label: str, timeout_sec: float | None = None) -> str:
        self._check_executable()
        cfg_dir = os.path.dirname(os.path.abspath(self.config_path))
        if cfg_dir:
            os.makedirs(cfg_dir, exist_ok=True)
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        t = timeout_sec if timeout_sec is not None else self.timeout_sec
        try:
            res = self._runner(
                cmd,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=t,
                env=env,
                stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            raise ColabError(f"{label} timed out ({t}s)", timed_out=True)
        except OSError as exc:
            text = redact(str(exc))
            winerr = getattr(exc, "winerror", None)
            if winerr in _BLOCK_WINERRORS or _BLOCK_TEXT_RE.search(text):
                msg = f"Colab CLI blocked by OS application control policy (no retry/bypass): {text}"
                with self._state_lock:
                    self.blocked_error = msg
                raise ColabError(msg, blocked=True, raw=text)
            raise ColabError(f"Unable to run Colab CLI executable: {text}", raw=text)

        out = strip_banner(redact((res.stdout or "") + "\n" + (res.stderr or "")))
        if _BLOCK_TEXT_RE.search(out):
            msg = f"Colab CLI blocked by OS application control policy (no retry/bypass): {out[:800]}"
            with self._state_lock:
                self.blocked_error = msg
            raise ColabError(msg, blocked=True, raw=out)
        if res.returncode != 0:
            raise ColabError(f"{label} failed (exit code {res.returncode}): {out[:800]}", raw=out)
        return out

    def _run(self, sub_args: list[str], timeout_sec: float | None = None) -> str:
        cmd = [self.exe, "--config", self.config_path] + sub_args
        return self._invoke(cmd, f"colab {' '.join(sub_args)}", timeout_sec=timeout_sec)

    def usage(self) -> UsageInfo:
        return parse_usage(self._run(["usage"]))

    def sessions(self) -> list[SessionInfo]:
        return parse_sessions(self._run(["sessions"]))

    def version(self) -> str:
        out = self._run(["version"], timeout_sec=30)
        v = parse_version(out)
        if not v:
            raise ColabError(f"Failed to parse colab version output: {out[:300]}")
        return v

    def new_session(
        self,
        session_name: str,
        accelerator: str = "G4",
        timeout_sec: float = 420,
    ) -> str:
        acc = accelerator.strip().upper()
        args = ["new", "-s", session_name]
        if acc == "G4":
            args.extend(["--gpu", "G4"])
        elif acc != "CPU":
            raise ColabError(f"Unsupported accelerator: {accelerator}")
        return self._run(args, timeout_sec=timeout_sec)

    def stop_session(self, session_name: str, timeout_sec: float = 120) -> str:
        return self._run(["stop", "-s", session_name], timeout_sec=timeout_sec)

    def upload_file(
        self,
        session_name: str,
        local_path: str,
        remote_path: str,
        timeout_sec: float = 240,
    ) -> str:
        return self._run(
            ["upload", "-s", session_name, local_path, remote_path],
            timeout_sec=timeout_sec,
        )

    def download_file(
        self,
        session_name: str,
        remote_path: str,
        local_path: str,
        timeout_sec: float = 300,
    ) -> str:
        local_dir = os.path.dirname(os.path.abspath(local_path))
        if local_dir:
            os.makedirs(local_dir, exist_ok=True)
        return self._run(
            ["download", "-s", session_name, remote_path, local_path],
            timeout_sec=timeout_sec,
        )

    def exec_file(
        self,
        session_name: str,
        script_path: str,
        remote_timeout_sec: int = 120,
        env_vars: dict[str, str] | None = None,
        timeout_sec: float = 150,
    ) -> str:
        args = ["exec", "-s", session_name, "--timeout", str(int(remote_timeout_sec))]
        for k, v in (env_vars or {}).items():
            args.extend(["--env", f"{k}={v}"])
        args.extend(["-f", script_path])
        return self._run(args, timeout_sec=timeout_sec)

    def unassign_endpoint(
        self,
        endpoint: str,
        session_name: str | None = None,
        timeout_sec: float = 60,
    ) -> str:
        """Strictly unassign a single targeted endpoint without touching other sessions."""
        ep = (endpoint or "").strip()
        if not ep:
            raise ColabError("Refusing unassign_endpoint: endpoint cannot be empty")
        self._check_executable()
        py_code = (
            "import sys\n"
            "from colab_cli.common import state\n"
            "state.config_path = sys.argv[1]\n"
            "target_name = sys.argv[2]\n"
            "target_ep = sys.argv[3]\n"
            "unassigned = []\n"
            "for a in state.client.list_assignments():\n"
            "    if a.endpoint == target_ep:\n"
            "        state.client.unassign(a.endpoint)\n"
            "        unassigned.append(a.endpoint)\n"
            "if target_name:\n"
            "    try:\n"
            "        state.store.remove(target_name)\n"
            "    except Exception:\n"
            "        pass\n"
            "print('UNASSIGNED_ENDPOINT:' + ','.join(unassigned))\n"
        )
        cmd = [self.python_exe, "-c", py_code, self.config_path, session_name or "", ep]
        return self._invoke(cmd, f"unassign endpoint {ep}", timeout_sec=timeout_sec)


# ---------------------------------------------------------------- Mock Adapter


@dataclass
class _MockSession:
    key: str
    info: SessionInfo
    created_mono: float = 0.0


class MockColab(ColabAdapter):
    """Local simulation adapter with deterministic balance, power-cycle, orphan simulation,
    and balance-delta settlement for zero-cost demos and automated tests.
    """

    kind = "mock"
    FAKE_BALANCE = 12345.67
    VERSION = "mock-0"

    def __init__(self):
        self._lock = threading.Lock()
        self._sessions: list[_MockSession] = []
        self._balance: float = self.FAKE_BALANCE
        self.new_behavior: str = "ok"       # ok | fail_once | timeout_with_orphan | always_fail
        self._fail_once_consumed: bool = False
        self.ccu_burn: float | None = None  # Fixed CCU deduction on stop when explicitly set
        self.bootstrap_polls: int = 1       # Number of bootstrap status polls before ready
        self._boot_poll_count: dict[str, int] = {}
        self.uploads: list[tuple[str, str, str]] = []
        self.exec_records: list[dict] = []
        self.unassigned_endpoints: list[str] = []

    def configure_behavior(
        self,
        *,
        new_behavior: str | None = None,
        ccu_burn: float | None = None,
        bootstrap_polls: int | None = None,
        balance_ccu: float | None = None,
    ) -> dict:
        with self._lock:
            if new_behavior is not None:
                if new_behavior not in ("ok", "fail_once", "timeout_with_orphan", "always_timeout_with_orphan", "always_fail"):
                    raise ValueError(f"Unsupported new_behavior: {new_behavior}")
                self.new_behavior = "timeout_with_orphan" if new_behavior == "always_timeout_with_orphan" else new_behavior
                self._fail_once_consumed = False
            if ccu_burn is not None:
                self.ccu_burn = float(ccu_burn)
            if bootstrap_polls is not None:
                self.bootstrap_polls = max(1, int(bootstrap_polls))
            if balance_ccu is not None:
                self._balance = float(balance_ccu)
            return {
                "new_behavior": self.new_behavior,
                "ccu_burn": self.ccu_burn,
                "bootstrap_polls": self.bootstrap_polls,
                "balance_ccu": self._balance,
            }

    def usage(self) -> UsageInfo:
        with self._lock:
            n = len(self._sessions)
            bal = round(self._balance, 4)
            rate = sum(10.05 if s.info.accelerator == "G4" else 0.08 for s in self._sessions) if n else 0.0
        return UsageInfo(
            balance_ccu=bal,
            reported_rate_ccu_per_hour=round(rate, 4) if n else None,
            assignments=n,
            source="mock",
            raw="mock: simulated balance",
        )

    def sessions(self) -> list[SessionInfo]:
        with self._lock:
            return [SessionInfo(**vars(s.info)) for s in self._sessions]

    def version(self) -> str:
        return self.VERSION

    def add(self, accelerator: str, name: str | None, orphan: bool) -> SessionInfo:
        acc = accelerator.upper()
        if acc not in ("CPU", "G4"):
            raise ValueError("accelerator must be CPU or G4")
        with self._lock:
            key = name or f"mock-{acc.lower()}-{uuid.uuid4().hex[:6]}"
            if any(s.key == key for s in self._sessions):
                raise KeyError(f"Mock session already exists: {key}")
            endpoint = f"mock-{acc.lower()}-{uuid.uuid4().hex[:10]}"
            info = SessionInfo(
                name=None if orphan else key,
                accelerator=acc,
                endpoint=endpoint,
                orphan=bool(orphan),
                shape="Standard",
                variant="GPU" if acc == "G4" else "DEFAULT",
            )
            self._sessions.append(_MockSession(key=key, info=info, created_mono=time.monotonic()))
            return info

    def remove(self, name_or_endpoint: str) -> bool:
        with self._lock:
            before = len(self._sessions)
            self._sessions = [
                s for s in self._sessions if s.key != name_or_endpoint and s.info.endpoint != name_or_endpoint
            ]
            return len(self._sessions) < before

    # ---- Simulated power-cycle settlement
    def _settle_session_burn_locked(self, removed: list[_MockSession]) -> None:
        for ms in removed:
            if self.ccu_burn is not None:
                self._balance = round(self._balance - float(self.ccu_burn), 4)
            elif ms.info.accelerator == "G4":
                elapsed_hr = max(0.0, (time.monotonic() - (ms.created_mono or time.monotonic())) / 3600.0)
                burn = round(max(0.15, elapsed_hr * 10.05), 2)
                self._balance = round(self._balance - burn, 4)

    def new_session(
        self,
        session_name: str,
        accelerator: str = "G4",
        timeout_sec: float = 420,
    ) -> str:
        acc = accelerator.strip().upper()
        if acc not in ("CPU", "G4"):
            raise ColabError(f"Unsupported accelerator: {accelerator}")
        with self._lock:
            beh = self.new_behavior
            if beh == "fail_once" and not self._fail_once_consumed:
                self._fail_once_consumed = True
                # Simulate a timeout that leaves behind an unnamed late-arriving orphan
                ep = f"mock-orphan-{acc.lower()}-{uuid.uuid4().hex[:8]}"
                orphan_info = SessionInfo(
                    name=None,
                    accelerator=acc,
                    endpoint=ep,
                    orphan=True,
                    shape="Standard",
                    variant="GPU" if acc == "G4" else "DEFAULT",
                )
                self._sessions.append(_MockSession(key=ep, info=orphan_info, created_mono=time.monotonic()))
                raise ColabError(f"Mock colab new timed out (late orphan created: {ep})", timed_out=True)

            if beh == "timeout_with_orphan":
                ep = f"mock-orphan-{acc.lower()}-{uuid.uuid4().hex[:8]}"
                orphan_info = SessionInfo(
                    name=None,
                    accelerator=acc,
                    endpoint=ep,
                    orphan=True,
                    shape="Standard",
                    variant="GPU" if acc == "G4" else "DEFAULT",
                )
                self._sessions.append(_MockSession(key=ep, info=orphan_info, created_mono=time.monotonic()))
                raise ColabError(f"Mock colab new timed out (late orphan: {ep})", timed_out=True)

            if beh == "always_fail":
                raise ColabError("Mock colab new allocation failed (503 Service Unavailable)")

            if any(s.key == session_name or s.info.name == session_name for s in self._sessions):
                raise ColabError(f"Mock session already exists: {session_name}")

            ep = f"mock-{acc.lower()}-{uuid.uuid4().hex[:10]}"
            info = SessionInfo(
                name=session_name,
                accelerator=acc,
                endpoint=ep,
                orphan=False,
                shape="Standard",
                variant="GPU" if acc == "G4" else "DEFAULT",
            )
            self._sessions.append(_MockSession(key=session_name, info=info, created_mono=time.monotonic()))
            return f"[colab] Creating session '{session_name}'...\n[colab] Session READY."

    def stop_session(self, session_name: str, timeout_sec: float = 120) -> str:
        with self._lock:
            removed = [s for s in self._sessions if s.key == session_name or s.info.name == session_name]
            self._sessions = [s for s in self._sessions if s not in removed]
            self._settle_session_burn_locked(removed)
        return f"[colab] Session '{session_name}' stopped."

    def upload_file(
        self,
        session_name: str,
        local_path: str,
        remote_path: str,
        timeout_sec: float = 240,
    ) -> str:
        with self._lock:
            self.uploads.append((session_name, local_path, remote_path))
        return f"[colab] Uploaded {os.path.basename(local_path)} -> {remote_path}"

    def download_file(
        self,
        session_name: str,
        remote_path: str,
        local_path: str,
        timeout_sec: float = 300,
    ) -> str:
        local_dir = os.path.dirname(os.path.abspath(local_path))
        if local_dir:
            os.makedirs(local_dir, exist_ok=True)
        return f"[colab] Downloaded {remote_path} -> {os.path.basename(local_path)}"

    def exec_file(
        self,
        session_name: str,
        script_path: str,
        remote_timeout_sec: int = 120,
        env_vars: dict[str, str] | None = None,
        timeout_sec: float = 150,
    ) -> str:
        content = ""
        if script_path and os.path.isfile(script_path):
            try:
                with open(script_path, "r", encoding="utf-8") as f:
                    content = f.read()
            except Exception:
                content = ""
        rec = {
            "session_name": session_name,
            "script_path": script_path,
            "remote_timeout_sec": remote_timeout_sec,
            "env_vars": dict(env_vars or {}),
            "content": content,
        }
        with self._lock:
            self.exec_records.append(rec)
            if "WATCHDOG_STARTED" in content or "--mode', 'watchdog'" in content or '--mode", "watchdog"' in content:
                return "WATCHDOG_STARTED pid=4242"
            if "HB_TOUCHED" in content:
                return "HB_TOUCHED"
            if "BOOTSTRAP_SPAWNED" in content:
                self._boot_poll_count[session_name] = 0
                return "BOOTSTRAP_SPAWNED pid=4343 poll=None mode="
            if "BOOT_STATUS_JSON:" in content:
                cnt = self._boot_poll_count.get(session_name, 0) + 1
                self._boot_poll_count[session_name] = cnt
                if cnt < self.bootstrap_polls:
                    payload = {
                        "status": "running",
                        "phase": "staging_models_to_local_nvme",
                        "elapsed_sec": round(cnt * 1.5, 1),
                        "gpu_info": "Mock NVIDIA RTX PRO 6000 Blackwell, 97887 MiB",
                        "comfyui": None,
                        "reused_comfyui_env": False,
                        "error": None,
                        "tail": ["[BOOTSTRAP] Downloading models to local NVMe..."],
                    }
                else:
                    payload = {
                        "status": "ready",
                        "phase": "completed",
                        "elapsed_sec": round(cnt * 2.0, 1),
                        "gpu_info": "Mock NVIDIA RTX PRO 6000 Blackwell, 97887 MiB",
                        "comfyui": {"pid": 4444, "port": 8188},
                        "reused_comfyui_env": False,
                        "error": None,
                        "tail": ["[BOOTSTRAP] GPU bootstrap & ComfyUI startup READY."],
                    }
                return "BOOT_STATUS_JSON:" + json.dumps(payload, ensure_ascii=False)
        return "MOCK_EXEC_OK"

    def unassign_endpoint(
        self,
        endpoint: str,
        session_name: str | None = None,
        timeout_sec: float = 60,
    ) -> str:
        ep = (endpoint or "").strip()
        if not ep:
            raise ColabError("endpoint cannot be empty")
        with self._lock:
            removed = [s for s in self._sessions if s.info.endpoint == ep]
            self._sessions = [s for s in self._sessions if s not in removed]
            self._settle_session_burn_locked(removed)
            self.unassigned_endpoints.append(ep)
        return f"UNASSIGNED_ENDPOINT:{ep if removed else ''}"
