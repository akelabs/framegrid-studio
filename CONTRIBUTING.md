# Contributing to FrameGrid Studio

Thank you for your interest in contributing to **FrameGrid Studio**. We welcome bug fixes, new cloud GPU compute adapters, UI/accessibility improvements, Playwright E2E tests, and documentation updates.

---

## Project Structure

```text
framegrid-studio/
├── app/
│   ├── run.py                 # Loopback-only FastAPI launcher (--mode auto|mock|real)
│   ├── panel/
│   │   ├── main.py            # FastAPI control plane, SSE & write-guard middleware
│   │   ├── colab_adapter.py   # Pluggable compute adapter layer (Mock & RealColab)
│   │   ├── power.py           # Hard-cap approval, 3-step verified stop & watchdog
│   │   ├── studio.py          # 2D node canvas <-> storyboard bidirectional sync
│   │   ├── tasks.py           # Shot queue & batch execution engine
│   │   ├── db.py              # SQLite WAL ledger & state persistence
│   │   ├── qc.py              # Media inspection & shot review endpoints
│   │   ├── drive.py           # Asset & optional cloud storage bridge
│   │   └── static/            # Pop Studio desktop (1440px) & mobile (390px) UI
│   └── tests/                 # Zero-CCU pytest suite
├── docs/                      # Zero-build static product website (GitHub Pages)
├── scripts/                   # Cross-platform bootstrap scripts & requirements.txt
└── .github/workflows/         # Continuous integration checks
```

---

## Local Development Setup

1. Fork the repository and clone your fork:

   ```bash
   git clone https://github.com/<your-handle>/framegrid-studio.git
   cd framegrid-studio
   ```

2. Create a Python 3.12+ virtual environment and install dependencies:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate          # Windows: .\.venv\Scripts\Activate.ps1
   pip install -r scripts/requirements.txt
   ```

3. Run the workbench in zero-GPU mock mode against an isolated data directory:

   ```bash
   python app/run.py --mode mock --port 8710 --data-dir ./tmp-dev-data
   ```

4. Run the full test suite (all tests must pass with zero cloud calls):

   ```bash
   python -m pytest app/tests -q
   ```

---

## Engineering Guardrails

Before submitting a pull request, please verify that your changes uphold these non-negotiable invariants:

1. **Zero silent GPU spend:** Any feature that launches remote compute must route through the explicit hard-cap approval flow (`PowerManager`). Never pre-fill budget caps with implicit defaults.
2. **External session safety:** Never terminate cloud sessions that were not created and tracked by this FrameGrid instance. Unknown (`[?]`) or external sessions are read-only alerts only.
3. **Measured vs. Estimated ledger separation:** Estimated burn rows must remain tagged and excluded from measured balance-delta cumulative totals.
4. **Loopback security boundary:** Preserve `127.0.0.1` binding and `Host` / `Origin` / custom write-header validation on mutating routes.
5. **Cross-platform scripts:** Keep Windows PowerShell scripts (`scripts/install.ps1`) strictly 100% ASCII so they run cleanly under Windows PowerShell 5.1 regardless of system locale.
6. **Responsive & neutral-gray media UI:** Verify both `1440px` desktop and `390px` mobile layouts have zero horizontal overflow and preserve neutral `#F2F2F0` backgrounds around media previews.
7. **Zero secrets or personal data:** Never commit API keys, OAuth tokens, real cloud session configs, private URLs, or personal workstation paths.

---

## Submitting a Pull Request

1. Create a focused feature branch (`git checkout -b feat/modal-gpu-adapter`).
2. Add or update unit tests in `app/tests/` covering both the happy path and failure/edge cases.
3. Verify locally:
   - `python -m pytest app/tests -q` passes with `0 failed`.
   - JavaScript changes have zero syntax errors or console warnings.
   - `docs/` asset paths remain relative (`./assets/...`) so GitHub Pages deploys cleanly under subpaths.
4. Open a Pull Request describing the motivation, architectural trade-offs, and test evidence.

---

## High-Impact Areas to Contribute

- **Multi-Cloud GPU Adapters:** Implement the compute adapter interface for Modal, RunPod, or Lambda Labs.
- **Playwright E2E Tests:** Add automated browser coverage for canvas node wiring, hard-cap approval modals, and `/m` mobile review flows.
- **CRDT Canvas Sync:** Help design conflict-free real-time graph synchronization for multi-user studios.
- **Timeline Export:** Add OpenTimelineIO (OTIO) or EDL export from delivery stitch nodes.
