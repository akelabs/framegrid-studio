/* ==========================================================================
   FrameGrid Studio — Interactive Product Website Logic
   Zero-dependency vanilla JS: 2D Node Graph sandbox, Hard-Cap Budget Gate
   simulator, Workbench Gallery tabs, OS quick-start switcher & clipboard copy.
   ========================================================================== */

(() => {
  'use strict';

  /* ------------------------------------------------------------------------
     1. Mobile Navigation Drawer
     ------------------------------------------------------------------------ */
  const menuBtn = document.getElementById('mobile-menu-btn');
  const mobileDrawer = document.getElementById('mobile-drawer');

  if (menuBtn && mobileDrawer) {
    const closeMenu = () => {
      mobileDrawer.hidden = true;
      menuBtn.setAttribute('aria-expanded', 'false');
    };

    menuBtn.addEventListener('click', () => {
      const nextOpen = mobileDrawer.hidden;
      mobileDrawer.hidden = !nextOpen;
      menuBtn.setAttribute('aria-expanded', String(nextOpen));
    });

    mobileDrawer.querySelectorAll('a').forEach((link) => {
      link.addEventListener('click', closeMenu);
    });

    document.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape' && !mobileDrawer.hidden) {
        closeMenu();
        menuBtn.focus();
      }
    });
  }

  /* ------------------------------------------------------------------------
     2. Interactive 2D Node Graph Sandbox + Hard-Cap Budget Approval Simulator
     ------------------------------------------------------------------------ */
  const PRESETS = {
    trailer: {
      label: 'Neon Skyline Trailer',
      nodes: [
        {
          id: 'subject',
          type: 'SUBJECT',
          headerBg: 'bg-yellow',
          title: '@Nova (Lead)',
          previewLeft: 'ID LOCK',
          previewRight: '4 refs',
          metaLeft: 'Seed #4091',
          status: 'locked',
          cost: 0,
          x: 20,
          y: 122,
          inPort: false,
          outPort: true,
        },
        {
          id: 'img_a',
          type: 'IMAGE NODE',
          headerBg: 'bg-pink',
          title: 'Shot 01 · Rooftop',
          previewLeft: '16:9 KF',
          previewRight: '2.4s',
          metaLeft: '0.45 CCU est',
          status: 'queued',
          cost: 0.42,
          x: 228,
          y: 28,
          inPort: true,
          outPort: true,
        },
        {
          id: 'vid_b',
          type: 'VIDEO NODE',
          headerBg: 'bg-blue',
          title: 'Shot 02 · Rain Pan',
          previewLeft: '5s 24fps',
          previewRight: 'G4 96GB',
          metaLeft: '1.15 CCU est',
          status: 'queued',
          cost: 1.08,
          x: 228,
          y: 214,
          inPort: true,
          outPort: true,
        },
        {
          id: 'deliver',
          type: 'DELIVERY',
          headerBg: 'bg-green',
          title: 'Trailer Cut v3',
          previewLeft: 'MP4 Stitch',
          previewRight: 'Mobile QC',
          metaLeft: '0.10 CCU est',
          status: 'queued',
          cost: 0.08,
          x: 434,
          y: 122,
          inPort: true,
          outPort: false,
        },
      ],
      edges: [
        { from: 'subject', to: 'img_a', label: '@Nova ref' },
        { from: 'subject', to: 'vid_b', label: '@Nova ref' },
        { from: 'img_a', to: 'deliver', label: 'Keyframe' },
        { from: 'vid_b', to: 'deliver', label: '5s Clip' },
      ],
    },
    lookbook: {
      label: 'Studio Lookbook',
      nodes: [
        {
          id: 'subject',
          type: 'SUBJECT',
          headerBg: 'bg-yellow',
          title: '@Atlas (Jacket)',
          previewLeft: 'SKU LOCK',
          previewRight: '6 refs',
          metaLeft: 'Texture Lock',
          status: 'locked',
          cost: 0,
          x: 20,
          y: 122,
          inPort: false,
          outPort: true,
        },
        {
          id: 'img_a',
          type: 'IMAGE NODE',
          headerBg: 'bg-pink',
          title: 'Editorial 3/4 Pose',
          previewLeft: '4:5 Portrait',
          previewRight: 'Neutral BG',
          metaLeft: '0.35 CCU est',
          status: 'queued',
          cost: 0.31,
          x: 228,
          y: 28,
          inPort: true,
          outPort: true,
        },
        {
          id: 'vid_b',
          type: 'VIDEO NODE',
          headerBg: 'bg-blue',
          title: 'Fabric Turntable',
          previewLeft: '4s Loop',
          previewRight: 'G4 96GB',
          metaLeft: '0.95 CCU est',
          status: 'queued',
          cost: 0.89,
          x: 228,
          y: 214,
          inPort: true,
          outPort: true,
        },
        {
          id: 'deliver',
          type: 'DELIVERY',
          headerBg: 'bg-green',
          title: 'Lookbook Pack',
          previewLeft: 'Director QC',
          previewRight: '/m Approve',
          metaLeft: '0.05 CCU est',
          status: 'queued',
          cost: 0.04,
          x: 434,
          y: 122,
          inPort: true,
          outPort: false,
        },
      ],
      edges: [
        { from: 'subject', to: 'img_a', label: '@Atlas lock' },
        { from: 'subject', to: 'vid_b', label: '@Atlas lock' },
        { from: 'img_a', to: 'deliver', label: 'Hero Still' },
        { from: 'vid_b', to: 'deliver', label: '4s Loop' },
      ],
    },
    commercial: {
      label: 'Product Commercial',
      nodes: [
        {
          id: 'subject',
          type: 'SUBJECT',
          headerBg: 'bg-yellow',
          title: '@Chrono Watch',
          previewLeft: 'CAD + Ref',
          previewRight: '3 angles',
          metaLeft: 'Dial Locked',
          status: 'locked',
          cost: 0,
          x: 20,
          y: 122,
          inPort: false,
          outPort: true,
        },
        {
          id: 'img_a',
          type: 'IMAGE NODE',
          headerBg: 'bg-pink',
          title: 'Macro Bezel Light',
          previewLeft: '4K Still',
          previewRight: 'Studio Key',
          metaLeft: '0.40 CCU est',
          status: 'queued',
          cost: 0.36,
          x: 228,
          y: 28,
          inPort: true,
          outPort: true,
        },
        {
          id: 'vid_b',
          type: 'VIDEO NODE',
          headerBg: 'bg-blue',
          title: 'Splash Slow-Mo',
          previewLeft: '6s 60fps',
          previewRight: 'G4 96GB',
          metaLeft: '1.35 CCU est',
          status: 'queued',
          cost: 1.24,
          x: 228,
          y: 214,
          inPort: true,
          outPort: true,
        },
        {
          id: 'deliver',
          type: 'DELIVERY',
          headerBg: 'bg-green',
          title: '15s Ad Master',
          previewLeft: 'Broadcast',
          previewRight: 'Measured',
          metaLeft: '0.12 CCU est',
          status: 'queued',
          cost: 0.11,
          x: 434,
          y: 122,
          inPort: true,
          outPort: false,
        },
      ],
      edges: [
        { from: 'subject', to: 'img_a', label: 'Product lock' },
        { from: 'subject', to: 'vid_b', label: 'Product lock' },
        { from: 'img_a', to: 'deliver', label: 'Endcard' },
        { from: 'vid_b', to: 'deliver', label: 'Hero Cut' },
      ],
    },
  };

  const stageEl = document.getElementById('sandbox-stage');
  const svgEl = document.getElementById('sandbox-svg');
  const nodesLayer = document.getElementById('sandbox-nodes');
  const labelsLayer = document.getElementById('sandbox-edge-labels');
  const balDisplay = document.getElementById('sim-balance');
  const deltaDisplay = document.getElementById('sim-delta');
  const statusPill = document.getElementById('sim-session-pill');
  const runBtn = document.getElementById('sim-run-btn');
  const stopBtn = document.getElementById('sim-stop-btn');
  const resetBtn = document.getElementById('sim-reset-btn');
  const presetBtns = document.querySelectorAll('[data-preset]');

  // Budget Approval Dialog elements
  const budgetDialog = document.getElementById('budget-dialog');
  const budgetForm = document.getElementById('budget-form');
  const capInput = document.getElementById('sim-cap-input');
  const over30Box = document.getElementById('sim-over30-box');
  const over30Chk = document.getElementById('sim-over30-chk');
  const budgetSummary = document.getElementById('sim-budget-summary');
  const budgetErr = document.getElementById('sim-budget-err');
  const budgetCancel = document.getElementById('sim-budget-cancel');
  const capQuickBtns = document.querySelectorAll('[data-cap-fill]');

  let currentPresetKey = 'trailer';
  let stateNodes = [];
  let stateEdges = [];
  let balanceCCU = 482.5;
  let sessionSpentCCU = 0.0;
  let isRunning = false;
  let runTimers = [];

  const statusText = (s) => {
    switch (s) {
      case 'locked': return 'LOCKED';
      case 'running': return 'RUNNING';
      case 'rendered': return 'RENDERED';
      default: return 'QUEUED';
    }
  };

  function clearRunTimers() {
    runTimers.forEach((t) => window.clearTimeout(t));
    runTimers = [];
  }

  function updateMetricsUI() {
    if (balDisplay) balDisplay.textContent = `${balanceCCU.toFixed(2)} CCU`;
    if (deltaDisplay) deltaDisplay.textContent = `-${sessionSpentCCU.toFixed(2)} CCU`;
  }

  function renderEdges() {
    if (!svgEl || !labelsLayer) return;
    svgEl.innerHTML = '';
    labelsLayer.innerHTML = '';

    const byId = new Map(stateNodes.map((n) => [n.id, n]));
    const nodeWidth = 176;
    const nodeHalfHeight = 68;

    stateEdges.forEach((edge) => {
      const a = byId.get(edge.from);
      const b = byId.get(edge.to);
      if (!a || !b) return;

      const x1 = a.x + nodeWidth;
      const y1 = a.y + nodeHalfHeight;
      const x2 = b.x;
      const y2 = b.y + nodeHalfHeight;
      const dx = Math.max(46, Math.abs(x2 - x1) * 0.45);
      const d = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;

      const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      path.setAttribute('d', d);
      const active = b.status === 'running';
      path.setAttribute('class', active ? 'edge-path edge-path-active' : 'edge-path');
      svgEl.appendChild(path);

      // Midpoint label
      const mx = (x1 + x2) / 2;
      const my = (y1 + y2) / 2;
      const lbl = document.createElement('span');
      lbl.className = 'edge-label-pill';
      lbl.textContent = edge.label;
      lbl.style.left = `${mx}px`;
      lbl.style.top = `${my}px`;
      labelsLayer.appendChild(lbl);
    });
  }

  function attachDrag(nodeEl, nodeData) {
    let pointerId = null;
    let startX = 0;
    let startY = 0;
    let origX = 0;
    let origY = 0;

    nodeEl.addEventListener('pointerdown', (ev) => {
      if (ev.button !== 0 && ev.pointerType === 'mouse') return;
      pointerId = ev.pointerId;
      startX = ev.clientX;
      startY = ev.clientY;
      origX = nodeData.x;
      origY = nodeData.y;
      nodeEl.classList.add('dragging');
      nodeEl.setPointerCapture(pointerId);
    });

    nodeEl.addEventListener('pointermove', (ev) => {
      if (pointerId !== ev.pointerId) return;
      const stageW = stageEl ? stageEl.clientWidth : 640;
      const stageH = stageEl ? stageEl.clientHeight : 410;
      const nextX = Math.max(8, Math.min(stageW - 184, origX + (ev.clientX - startX)));
      const nextY = Math.max(8, Math.min(stageH - 144, origY + (ev.clientY - startY)));
      nodeData.x = nextX;
      nodeData.y = nextY;
      nodeEl.style.left = `${nextX}px`;
      nodeEl.style.top = `${nextY}px`;
      renderEdges();
    });

    const endDrag = (ev) => {
      if (pointerId !== ev.pointerId) return;
      nodeEl.classList.remove('dragging');
      try {
        nodeEl.releasePointerCapture(pointerId);
      } catch (_) {
        // ignore release error if pointer already lost
      }
      pointerId = null;
    };

    nodeEl.addEventListener('pointerup', endDrag);
    nodeEl.addEventListener('pointercancel', endDrag);
  }

  function renderNodes() {
    if (!nodesLayer) return;
    nodesLayer.innerHTML = '';

    stateNodes.forEach((n) => {
      const el = document.createElement('div');
      el.className = 'fg-node';
      el.dataset.nodeId = n.id;
      el.style.left = `${n.x}px`;
      el.style.top = `${n.y}px`;
      el.setAttribute('role', 'group');
      el.setAttribute('aria-label', `${n.type}: ${n.title}`);

      el.innerHTML = `
        ${n.inPort ? '<span class="port port-in" aria-hidden="true"></span>' : ''}
        ${n.outPort ? '<span class="port port-out" aria-hidden="true"></span>' : ''}
        <div class="fg-node-head ${n.headerBg}">
          <span>${n.type}</span>
          <span>#${n.id === 'subject' ? '00' : n.id === 'img_a' ? '01' : n.id === 'vid_b' ? '02' : '03'}</span>
        </div>
        <div class="fg-node-body">
          <div class="fg-node-title">${n.title}</div>
          <div class="fg-node-preview">
            <span>${n.previewLeft}</span>
            <span>${n.previewRight}</span>
          </div>
          <div class="fg-node-meta">
            <span>${n.metaLeft}</span>
            <span class="node-status status-${n.status}">${statusText(n.status)}</span>
          </div>
        </div>
      `;

      attachDrag(el, n);
      nodesLayer.appendChild(el);
    });

    renderEdges();
  }

  function loadPreset(key) {
    clearRunTimers();
    isRunning = false;
    currentPresetKey = PRESETS[key] ? key : 'trailer';
    const src = PRESETS[currentPresetKey];
    stateNodes = src.nodes.map((n) => ({ ...n }));
    stateEdges = src.edges.map((e) => ({ ...e }));

    presetBtns.forEach((btn) => {
      btn.setAttribute('aria-pressed', String(btn.dataset.preset === currentPresetKey));
    });

    if (statusPill) {
      statusPill.textContent = 'GPU Idle · 0 CCU/hr';
      statusPill.className = 'pill bg-white';
    }
    if (stopBtn) stopBtn.hidden = true;
    if (runBtn) runBtn.disabled = false;

    renderNodes();
    updateMetricsUI();
  }

  function updateOver30Warning() {
    if (!capInput || !over30Box || !over30Chk) return;
    const val = parseFloat(capInput.value);
    const high = Number.isFinite(val) && val > 30;
    over30Box.hidden = !high;
    if (!high) over30Chk.checked = false;
  }

  function openBudgetModal() {
    if (!budgetDialog) return;
    const pending = stateNodes.filter((n) => n.status !== 'locked' && n.status !== 'rendered');
    const targets = pending.length ? pending : stateNodes.filter((n) => n.id !== 'subject');
    if (!pending.length) {
      // Allow re-running the graph cleanly
      targets.forEach((n) => {
        n.status = 'queued';
      });
      renderNodes();
    }

    const estTotal = targets.reduce((acc, n) => acc + n.cost, 0);
    if (budgetSummary) {
      budgetSummary.innerHTML = `
        <div><strong>Workflow:</strong> ${PRESETS[currentPresetKey].label} (${targets.length} nodes)</div>
        <div><strong>Estimated burn:</strong> ~${estTotal.toFixed(2)} CCU on G4 (96 GB VRAM)</div>
        <div><strong>Safety rule:</strong> Cap defaults to empty. GPU auto-stops if balance delta reaches cap.</div>
      `;
    }
    if (capInput) capInput.value = '';
    if (budgetErr) {
      budgetErr.hidden = true;
      budgetErr.textContent = '';
    }
    updateOver30Warning();
    budgetDialog.showModal();
    if (capInput) capInput.focus();
  }

  function startSimulatedRun(capValue) {
    clearRunTimers();
    isRunning = true;
    if (runBtn) runBtn.disabled = true;
    if (stopBtn) stopBtn.hidden = false;
    if (statusPill) {
      statusPill.textContent = `G4 Active · Cap ${capValue.toFixed(1)} CCU`;
      statusPill.className = 'pill bg-green';
    }

    const queue = stateNodes.filter((n) => n.id !== 'subject');
    let elapsed = 0;

    queue.forEach((node, idx) => {
      const startAt = elapsed;
      const finishAt = elapsed + 900;
      elapsed = finishAt + 220;

      runTimers.push(
        window.setTimeout(() => {
          node.status = 'running';
          renderNodes();
        }, startAt),
      );

      runTimers.push(
        window.setTimeout(() => {
          node.status = 'rendered';
          balanceCCU = Math.max(0, balanceCCU - node.cost);
          sessionSpentCCU += node.cost;
          renderNodes();
          updateMetricsUI();

          if (idx === queue.length - 1) {
            isRunning = false;
            if (runBtn) runBtn.disabled = false;
            if (stopBtn) stopBtn.hidden = true;
            if (statusPill) {
              statusPill.textContent = 'Verified Stop · Ledger Synced';
              statusPill.className = 'pill bg-yellow-soft';
            }
          }
        }, finishAt),
      );
    });
  }

  if (stageEl) {
    loadPreset('trailer');

    presetBtns.forEach((btn) => {
      btn.addEventListener('click', () => loadPreset(btn.dataset.preset));
    });

    if (resetBtn) {
      resetBtn.addEventListener('click', () => loadPreset(currentPresetKey));
    }

    if (runBtn) {
      runBtn.addEventListener('click', openBudgetModal);
    }

    if (stopBtn) {
      stopBtn.addEventListener('click', () => {
        clearRunTimers();
        isRunning = false;
        stateNodes.forEach((n) => {
          if (n.status === 'running') n.status = 'queued';
        });
        renderNodes();
        stopBtn.hidden = true;
        if (runBtn) runBtn.disabled = false;
        if (statusPill) {
          statusPill.textContent = 'Emergency Stop Verified (0 active)';
          statusPill.className = 'pill bg-red-soft';
        }
      });
    }

    if (capInput) {
      capInput.addEventListener('input', updateOver30Warning);
    }

    capQuickBtns.forEach((btn) => {
      btn.addEventListener('click', () => {
        if (!capInput) return;
        capInput.value = btn.dataset.capFill || '';
        updateOver30Warning();
        if (budgetErr) budgetErr.hidden = true;
      });
    });

    if (budgetCancel && budgetDialog) {
      budgetCancel.addEventListener('click', () => budgetDialog.close());
    }

    if (budgetForm && budgetDialog) {
      budgetForm.addEventListener('submit', (ev) => {
        ev.preventDefault();
        const cap = parseFloat(capInput ? capInput.value : '');
        if (!Number.isFinite(cap) || cap < 0.1) {
          if (budgetErr) {
            budgetErr.textContent = 'Enter a valid hard cap (>= 0.1 CCU) before launching GPU nodes.';
            budgetErr.hidden = false;
          }
          return;
        }
        if (cap > 30 && over30Chk && !over30Chk.checked) {
          if (budgetErr) {
            budgetErr.textContent = 'High-budget cap (> 30 CCU) requires explicit confirmation checkbox.';
            budgetErr.hidden = false;
          }
          return;
        }
        budgetDialog.close();
        startSimulatedRun(cap);
      });
    }
  }

  /* ------------------------------------------------------------------------
     3. Live Workbench Screenshot Gallery Tabs
     ------------------------------------------------------------------------ */
  const GALLERY_VIEWS = {
    canvas: {
      url: 'http://127.0.0.1:8710/canvas',
      src: './assets/hero-canvas.png',
      alt: 'FrameGrid Studio 2D Infinite Node Canvas showing subject lock, image, video, and delivery nodes',
      title: '2D Infinite Node Canvas & @Subject Consistency',
      desc: 'Drag-and-wire @Subject reference anchors into downstream image, video, and stitch nodes with minimap navigation and instant auto-layout.',
      badge: 'Desktop 1440px',
      mobile: false,
    },
    overview: {
      url: 'http://127.0.0.1:8710/',
      src: './assets/overview-dashboard.png',
      alt: 'FrameGrid Studio Overview Dashboard displaying live GPU sessions, CCU balance, and auto-shutdown watchdog',
      title: 'Control Plane Overview & GPU Watchdog',
      desc: 'Live compute balance, hourly burn rate, active session verification, idle-machine alerts, and one-click emergency stop.',
      badge: 'Desktop 1440px',
      mobile: false,
    },
    ledger: {
      url: 'http://127.0.0.1:8710/ledger',
      src: './assets/ledger-view.png',
      alt: 'FrameGrid Studio Exact Balance-Delta Compute Ledger comparing measured CCU spend and cost per usable shot',
      title: 'Exact Balance-Delta Compute Ledger',
      desc: 'Separates measured post-stop balance deltas from estimates, tracking usable shots, reruns, and true unit cost per approved clip.',
      badge: 'Desktop 1440px',
      mobile: false,
    },
    mobile: {
      url: 'http://127.0.0.1:8710/m',
      src: './assets/mobile-approval.png',
      alt: 'FrameGrid Studio Mobile-First 390px Shot Approval and Budget Gate interface',
      title: 'Mobile-First Shot Approval & Remote Kill-Switch',
      desc: 'Purpose-built 390px director view to approve hard CCU caps, review candidate shots on neutral gray frames, and stop idle GPUs from anywhere.',
      badge: 'Mobile 390px',
      mobile: true,
    },
  };

  const galleryTabs = document.querySelectorAll('[data-gallery-tab]');
  const galleryUrl = document.getElementById('gallery-url');
  const galleryImgWrap = document.getElementById('gallery-img-wrap');
  const galleryImg = document.getElementById('gallery-img');
  const galleryTitle = document.getElementById('gallery-title');
  const galleryDesc = document.getElementById('gallery-desc');
  const galleryBadge = document.getElementById('gallery-badge');

  function selectGalleryView(key) {
    const item = GALLERY_VIEWS[key];
    if (!item) return;

    galleryTabs.forEach((tab) => {
      tab.setAttribute('aria-selected', String(tab.dataset.galleryTab === key));
    });
    if (galleryUrl) galleryUrl.textContent = item.url;
    if (galleryImg) {
      galleryImg.src = item.src;
      galleryImg.alt = item.alt;
    }
    if (galleryImgWrap) {
      galleryImgWrap.classList.toggle('is-mobile', item.mobile);
    }
    if (galleryTitle) galleryTitle.textContent = item.title;
    if (galleryDesc) galleryDesc.textContent = item.desc;
    if (galleryBadge) galleryBadge.textContent = item.badge;
  }

  galleryTabs.forEach((tab) => {
    tab.addEventListener('click', () => selectGalleryView(tab.dataset.galleryTab));
  });

  /* ------------------------------------------------------------------------
     4. 30-Second Local Demo OS Switcher + Clipboard Copy
     ------------------------------------------------------------------------ */
  const DEMO_COMMANDS = {
    unix: `# 1. Clone FrameGrid Studio
git clone https://github.com/akelabs/framegrid-studio.git
cd framegrid-studio

# 2. Install Python dependencies (Python 3.12+)
python3 -m venv .venv
source .venv/bin/activate
pip install -r scripts/requirements.txt

# 3. Launch in zero-GPU mock mode (pre-seeded with @Nova & @Atlas)
python app/run.py --mode mock --port 8710

# Open http://127.0.0.1:8710/canvas in your browser`,
    windows: `# 1. Clone FrameGrid Studio
git clone https://github.com/akelabs/framegrid-studio.git
cd framegrid-studio

# 2. Install Python dependencies (Python 3.12+)
py -3.12 -m venv .venv
.\\.venv\\Scripts\\Activate.ps1
pip install -r scripts\\requirements.txt

# 3. Launch in zero-GPU mock mode (pre-seeded with @Nova & @Atlas)
python app\\run.py --mode mock --port 8710

# Open http://127.0.0.1:8710/canvas in your browser`,
  };

  const osTabs = document.querySelectorAll('[data-os-tab]');
  const codeBlock = document.getElementById('demo-code-block');
  const copyBtn = document.getElementById('demo-copy-btn');
  let activeOs = 'unix';

  function renderDemoCode(osKey) {
    activeOs = DEMO_COMMANDS[osKey] ? osKey : 'unix';
    osTabs.forEach((t) => {
      t.setAttribute('aria-selected', String(t.dataset.osTab === activeOs));
    });
    if (codeBlock) {
      codeBlock.textContent = DEMO_COMMANDS[activeOs];
    }
  }

  osTabs.forEach((tab) => {
    tab.addEventListener('click', () => renderDemoCode(tab.dataset.osTab));
  });

  if (codeBlock) renderDemoCode('unix');

  if (copyBtn) {
    copyBtn.addEventListener('click', async () => {
      const text = DEMO_COMMANDS[activeOs] || '';
      try {
        await navigator.clipboard.writeText(text);
        copyBtn.textContent = 'Copied!';
      } catch (_) {
        // Fallback for non-secure contexts
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.setAttribute('readonly', '');
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        document.body.removeChild(ta);
        copyBtn.textContent = 'Copied!';
      }
      window.setTimeout(() => {
        copyBtn.textContent = 'Copy commands';
      }, 1800);
    });
  }
})();
