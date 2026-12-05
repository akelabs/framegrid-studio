"""Single-command launcher for FrameGrid Studio:

    python app/run.py [--port 8710] [--mode auto|mock|real] [--data-dir ./data]

- Binds strictly to 127.0.0.1 (local loopback security boundary); no --host flag is exposed.
- Default --mode auto probes the Colab CLI via panel_config.json -> COLAB_EXE -> PATH ->
  adjacent virtualenv. If `colab version` succeeds, real mode is used; otherwise the app
  falls back to mock demo mode and records the reason in /api/health and /api/env.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import uvicorn  # noqa: E402

from panel.colab_adapter import ColabError, RealColab  # noqa: E402
from panel.config import load_panel_config  # noqa: E402
from panel.main import DEFAULT_DATA_DIR, create_app  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="FrameGrid Studio - 2D Node Canvas & Remote GPU Workbench")
    ap.add_argument("--port", type=int, default=8710)
    ap.add_argument("--mode", choices=["auto", "mock", "real"], default="auto")
    ap.add_argument(
        "--data-dir",
        default=DEFAULT_DATA_DIR,
        help="Runtime data directory (default: <project>/data)",
    )
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    os.makedirs(args.data_dir, exist_ok=True)
    cfg = load_panel_config(args.data_dir)
    colab_config = os.path.join(args.data_dir, "colab_sessions.json")

    probe = None
    adapter = None
    if args.mode == "mock":
        mode, reason = "mock", "Started with --mode mock"
    else:
        real = RealColab(None, colab_config, cfg=cfg)
        try:
            v = real.version()
            probe = {"available": True, "version": v, "exe": real.exe, "blocked": False, "error": None}
        except ColabError as exc:
            probe = {"available": False, "version": None, "exe": real.exe, "blocked": exc.blocked, "error": exc.message}
        if args.mode == "real":
            mode = "real"
            reason = "Started with --mode real" + (
                "" if probe["available"] else f" (Colab CLI unavailable: {probe['error']})"
            )
            adapter = real
        elif probe["available"]:
            mode, reason, adapter = "real", f"Auto: colab version succeeded ({probe['version']})", real
        else:
            mode, reason = "mock", f"Auto fallback to mock mode: {probe['error']}"
    logging.getLogger("panel").info("Startup mode=%s: %s", mode, reason)

    app = create_app(
        mode=mode,
        mode_reason=reason,
        adapter=adapter,
        colab_probe=probe,
        data_dir=args.data_dir,
        port=args.port,
        auto_seed_demo=(mode == "mock"),
    )
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info", timeout_graceful_shutdown=3)
    return 0


if __name__ == "__main__":
    sys.exit(main())
