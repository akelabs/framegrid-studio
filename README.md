<div align="center">

<img src="./docs/assets/social-preview.png" alt="FrameGrid Studio — 2D Node Canvas & Remote GPU Orchestration Workbench" width="100%">

# FrameGrid Studio

**The Open-Source 2D Node Canvas & Remote GPU Control Plane for AI Video & Image Production Teams**

[![Version: v0.7.0 Beta](https://img.shields.io/badge/Release-v0.7.0%20Beta-FF6B9D.svg?style=flat-square&labelColor=111111)](https://akelabs.github.io/framegrid-studio/)
[![License: MIT](https://img.shields.io/badge/License-MIT-FFD23F.svg?style=flat-square&labelColor=111111)](./LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3D5AFE.svg?style=flat-square&labelColor=111111)](https://www.python.org/)
[![Tests: 159 (141 Local Pass)](https://img.shields.io/badge/Tests-159%20(141%20Local%20Pass)-2BB673.svg?style=flat-square&labelColor=111111)](./app/tests)
[![Website](https://img.shields.io/badge/Website-akelabs.github.io-111111.svg?style=flat-square&labelColor=FFD23F)](https://akelabs.github.io/framegrid-studio/)

[Product Website](https://akelabs.github.io/framegrid-studio/) · [30-Second Local Demo](#-30-second-local-demo-zero-gpu) · [Architecture](#-architecture-overview) · [Open-Core & Cloud](#-open-core--cloud-roadmap) · [2027 Roadmap](#-public-engineering-roadmap-q1q2-2027) · [中文文档](./README.zh-CN.md)

</div>

---

## Why FrameGrid Studio?

AI video and visual production teams rarely stall on model quality alone—they stall on operational chaos:

1. **Fragmented notebooks & graphs:** Prompts, character references, and ComfyUI pipelines end up scattered across ephemeral browser tabs.
2. **Runaway cloud GPU spend:** Forgetting to stop a 96 GB GPU instance—or leaking an unnamed orphan session—silently drains monthly credits.
3. **Cross-shot subject drift:** Re-uploading ad-hoc references breaks facial identity, wardrobe, and lighting continuity across scenes.
4. **Slow director review:** Creative leads cannot inspect dailies, approve reruns, or green-light GPU caps cleanly from a phone.

**FrameGrid Studio** solves these with a self-hosted, local-first control plane built on FastAPI, SQLite, and a high-contrast Pop Studio web UI with neutral-gray (`#F2F2F0`) media review frames.

---

## Core Capabilities

| Subsystem | Route / Module | What It Solves |
| --- | --- | --- |
| **2D Infinite Node Canvas** | `/canvas` (`studio.py`) | Pan/zoom dot-grid canvas with live SVG Bezier wiring, downstream port spawning (`Image`, `Video Shot`, `Delivery Stitch`), minimap, auto-layout, and bidirectional sync with structured storyboard shot lists. |
| **`@Subject` Identity Registry** | `/assets` & `/canvas` | Bind canonical multi-angle reference packs (e.g., `@Nova`, `@Atlas`) once and propagate consistent visual anchors across every wired shot. |
| **Hard-Cap GPU Budget Gate & Watchdog** | `power.py` | Blank-by-default CCU hard-cap modal before every GPU batch (extra confirmation above 30 CCU), idle-session alerts, **3-step verified shutdown** (stop -> 2x consecutive empty session checks -> delayed usage reconciliation), and read-only isolation for external/unknown `[?]` sessions. |
| **Exact Balance-Delta Compute Ledger** | `/ledger` (`db.py`) | Strictly separates **measured** post-stop balance deltas from **estimated** lines (excluded from totals), calculating true CCU cost per usable shot and tracking rerun ratios. |
| **Mobile-First Shot Approval** | `/m`, `/m/approve`, `/m/review` | Purpose-built 390px director workflow for neutral-gray shot QC, remote budget sign-off, and one-tap emergency GPU shutdown. |
| **Zero-GPU Mock Sandbox** | `--mode mock` | Boots the complete workbench locally with pre-seeded subjects, canvas graphs, simulated GPU telemetry, and sample ledger entries—zero cloud credentials required. |

---

## Screenshots

<table>
  <tr>
    <td width="50%">
      <img src="./docs/assets/hero-canvas.png" alt="FrameGrid Studio 2D Infinite Node Canvas" width="100%"><br>
      <strong>2D Infinite Node Canvas (<code>/canvas</code>)</strong> — Wire <code>@Subject</code> anchors into Image, Video, and Delivery nodes.
    </td>
    <td width="50%">
      <img src="./docs/assets/overview-dashboard.png" alt="FrameGrid Studio Overview & GPU Watchdog" width="100%"><br>
      <strong>Overview &amp; GPU Watchdog (<code>/</code>)</strong> — Live CCU balance, active sessions, idle alerts, and verified power controls.
    </td>
  </tr>
  <tr>
    <td width="50%">
      <img src="./docs/assets/ledger-view.png" alt="FrameGrid Studio Exact Balance-Delta Compute Ledger" width="100%"><br>
      <strong>Exact Balance-Delta Ledger (<code>/ledger</code>)</strong> — Measured vs. estimated firewall and cost per usable clip.
    </td>
    <td width="50%" align="center">
      <img src="./docs/assets/mobile-approval.png" alt="FrameGrid Studio 390px Mobile Shot Approval" width="54%"><br>
      <strong>Mobile Shot Approval (<code>/m</code>)</strong> — 390px director review, hard-cap approval, and remote kill-switch.
    </td>
  </tr>
</table>

---

## 30-Second Local Demo (Zero GPU)

Try the full workbench locally without any cloud account or GPU hardware.

### macOS / Linux

```bash
git clone https://github.com/akelabs/framegrid-studio.git
cd framegrid-studio

python3 -m venv .venv
source .venv/bin/activate
pip install -r scripts/requirements.txt

# Boot in full-featured mock mode (binds strictly to 127.0.0.1)
python app/run.py --mode mock --port 8710
```

### Windows (PowerShell)

```powershell
git clone https://github.com/akelabs/framegrid-studio.git
cd framegrid-studio

py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r scripts\requirements.txt

# Boot in full-featured mock mode (binds strictly to 127.0.0.1)
python app\run.py --mode mock --port 8710
```

Then open:
- **2D Node Canvas:** `http://127.0.0.1:8710/canvas`
- **Overview & GPU Watchdog:** `http://127.0.0.1:8710/`
- **Compute Ledger:** `http://127.0.0.1:8710/ledger`
- **Mobile Director View:** `http://127.0.0.1:8710/m`

### Installer Scripts

Cross-platform bootstrap helpers live in `scripts/`:
- macOS / Linux: `bash scripts/install.sh`
- Windows PowerShell: `.\scripts\install.ps1`

---

## Architecture Overview

```text
+-------------------------------------------------------------------+
|  Browser Clients (Desktop 1440px & Mobile 390px Pop Studio UI)    |
|  - /canvas (2D SVG/DOM graph)  - / (Watchdog)  - /m (Mobile QC)   |
+----------------------------------+--------------------------------+
                                   | HTTP + Adaptive SSE (5s / 60s)
                                   v
+-------------------------------------------------------------------+
|  Local-First FastAPI Control Plane (127.0.0.1 loopback only)      |
|  - Host + Origin + Custom Write-Header security boundary          |
|  - StudioManager (2D graph <-> storyboard sync)                   |
|  - PowerManager (hard CCU caps, 2x verified stop, orphan guard)   |
|  - SQLite WAL ledger & asset registry (zero cloud secrets in git) |
+----------------------------------+--------------------------------+
                                   | Pluggable Compute Adapter API
                                   v
+-------------------------------------------------------------------+
|  Compute Adapters                                                 |
|  - MockColab (instant zero-GPU sandbox)                           |
|  - RealColab (isolated session config via colab CLI)              |
|  - Roadmap: Modal / RunPod / Lambda Labs adapters                 |
+-------------------------------------------------------------------+
```

### Security & Cost-Control Defaults

- **Loopback-only binding:** `app/run.py` binds strictly to `127.0.0.1` with no public `--host` exposure.
- **Mutating request guards:** All non-`GET`/`HEAD` requests require validated `Host`, `Origin`, and custom panel headers.
- **Read-only external session detection:** Sessions owned by outside notebooks or unknown sources (`[?]`) are surfaced as alerts and are never terminated automatically.
- **Runtime data stays outside Git:** Databases, credentials, and media assets live in a local `data/` directory excluded by `.gitignore`.

---

## Development & Testing

Run the full automated Python test suite locally (zero cloud calls, 0 CCU):

```bash
python -m pytest app/tests -q
```

See [CONTRIBUTING.md](./CONTRIBUTING.md) for code conventions, architecture boundaries, and pull request guidelines.

---

## Open-Core & Cloud Roadmap

- **Open-Source Local Core (MIT · Free Forever):** Local-first 2D infinite node canvas, `@Subject` registry, hard-cap GPU budget approval gate, 3-step verified stop watchdog, exact balance-delta ledger, 390px mobile UI, zero-GPU mock mode, and 159 automated pytest checks (141 passing locally with 0 GPU + 18 optional live-GPU integration tests).
- **Managed Cloud & Team Workspace (Early Access · 2027):** Multi-cloud GPU routing (**Modal, RunPod, Lambda, GCP**), CRDT multiplayer canvas sync, multi-tenant RBAC, cloud asset sync, and per-client budget pools. Follow progress or request design-partner early access in [GitHub Discussions](https://github.com/akelabs/framegrid-studio/discussions).

---

## Public Engineering Roadmap (Q1–Q2 2027)

- [x] **v0.7.0 Open-Source Beta (Shipped):** Local-first zero-build architecture, 2D infinite node canvas, `@Subject` consistency registry, hard-cap GPU budget guardrails, 3-step verified stop watchdog, exact balance-delta ledger, 390px mobile approval UI, and 159 automated pytest checks (141 local pass, 18 live-GPU integration, 0 failed).
- [ ] **Q1 2027 — Multi-Cloud GPU Adapters:** Native pluggable compute adapters for **Modal**, **RunPod**, **Lambda Labs**, and **GCP** with unified spot/on-demand telemetry, budget guard parity, and automated fault recovery.
- [ ] **Q1–Q2 2027 — Playwright E2E Suite & Progressive TypeScript:** Full automated browser regression across 1440px desktop & 390px mobile flows, plus progressive TypeScript migration for canvas graph and state modules.
- [ ] **Q2 2027 — CRDT Multiplayer Canvas & Team Cloud:** Real-time collaborative CRDT canvas sync, multi-tenant RBAC, cloud asset sync, shared `@Subject` libraries, and OpenTimelineIO (OTIO) conform export.

---

## License & Disclaimer

Released under the [MIT License](./LICENSE). Copyright (c) 2026 AkeLabs.

> **Disclaimer:** FrameGrid Studio is an independent open-source project and is not affiliated with, endorsed by, or sponsored by Google Colab or ComfyUI.
