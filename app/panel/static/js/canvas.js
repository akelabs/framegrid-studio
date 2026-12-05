/* =========================================================================
   FrameGrid Studio · 2D Free-Zoom Node Canvas Engine (canvas.html)
   Built on native Pointer Events + CSS translate3d/scale + synchronized SVG cubic Bezier edges:
   - Cursor-centered wheel zoom (0.25x-2.0x), Space/middle-click/background drag pan, Fit View, Auto Layout, Minimap
   - Node types: subject/asset references, h3_image (Stack flip + ★ Final + 2x2/3x3 split nodes),
                 h3_video (S1..Sn, <=3 ref-image guard, speech-rate check, extract first/last/current frame),
                 delivery stitch node
   - Dragging or clicking the right + port opens the spawn menu and auto-injects upstream @tag
   - Persistent top runtime safety strip (G4 session, CCU balance, Stop Now), bidirectional sync with Shot List,
     and Budget Approval Gate
   Rules: zero hardcoded color literals; all dynamic HTML escaped via FG.esc(); all estimates tagged via FG.estTag().
   ========================================================================= */
(function (global) {
  'use strict';

  var T = global.FG;
  if (!T) return;
  var $ = T.$, esc = T.esc, D = T.DASH;

  var NODE_W = 306;
  var PORT_Y_OFFSET = 87;
  var MIN_ZOOM = 0.25;
  var MAX_ZOOM = 2.0;

  var VALID_FRAMES = [73, 90, 107, 124, 141, 158, 175, 192, 209, 226, 243, 260, 277, 294, 311];
  var SIZE_OPTIONS = [
    { val: '1440x2560', w: 1440, h: 2560, label: '1440×2560 (4MP Portrait)' },
    { val: '2880x5120', w: 2880, h: 5120, label: '2880×5120 (14.7MP)' },
    { val: '3072x5472', w: 3072, h: 5472, label: '3072×5472 (16.8MP Master)' },
    { val: '4096x4096', w: 4096, h: 4096, label: '4096×4096 (Grid Square)' }
  ];

  var ROLE_BADGE_MAP = {
    subject: 'Subject/@',
    first_frame: '① First',
    scene: 'Scene',
    style: 'Style',
    voice: 'Voice',
    delivery: 'Delivery'
  };

  function uid(prefix) {
    return (prefix || 'nd') + '_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 6);
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function countSpoken(text) {
    if (!text) return 0;
    return String(text)
      .replace(/<\/?d>/gi, '')
      .replace(/\[[A-Za-z0-9_\-\s]+\]/g, '')
      .replace(/[\s\u3000-\u303f\uff00-\uffef,.!?;:'"()\[\]{}\-\u2014\u2026\u00b7~`@#$%^&*+=|\\/<>]+/g, '')
      .length;
  }

  function calcCpsInfo(dialogueText, frames) {
    var f = parseInt(frames, 10) || 124;
    var n = countSpoken(dialogueText);
    var totalSec = f / 24.0;
    var effSec = Math.max(0.1, totalSec - 1.05);
    var cps = n > 0 ? (n / effSec) : 0;
    var over = n > 0 && (totalSec < (n / 3.6) + 1.05 - 1e-6);
    return { chars: n, cps: cps, over: over, sec: totalSec };
  }

  function initShell() {
    var env = null, health = null, envErr = null;
    function render() {
      T.setHTML('#env-nav', T.envHTML(env, health, envErr));
      var mp = T.modePill(health);
      T.setHTML('#mode-pill', mp);
      T.setHTML('#m-mode', mp);
      var host = env
        ? ('Runtime ' + (env.host || 'unknown') + (env.colab && env.colab.available ? ' · backend ready' : ' · backend unavailable'))
        : (envErr ? 'Runtime unreachable' : 'Runtime loading...');
      T.setText('#m-host', host);
    }
    T.api('/api/health').then(function (h) { health = h; render(); }, function () {});
    T.api('/api/env').then(function (e) { env = e; render(); }, function (e) { envErr = e; render(); });
    T.fixLinks();
  }

  function initCanvasPage() {
    initShell();

    var urlParams = new URLSearchParams(location.search);
    var state = {
      canvases: [],
      canvasId: urlParams.get('canvas_id') || '',
      taskId: urlParams.get('task_id') || '',
      appendAssetId: urlParams.get('append_asset_id') || '',
      title: 'Untitled Node Canvas',
      viewport: { x: 76, y: 54, zoom: 1.0 },
      nodes: [],
      edges: [],
      selectedNodeId: '',
      subjects: [],
      studioAssets: [],
      usage: null,
      sessions: null,
      spaceDown: false,
      saveTimer: null,
      saving: false,
      toastTimer: null,
      spawnCtx: null, // { sourceId, worldX, worldY }
      batchTargetNodeIds: [], // Target image nodes; auto-collected when running whole canvas
      runTaskAfterImages: false,
      assetBindNodeId: '',
      pollTimer: null
    };

    var stageEl = $('#cv-stage');
    var svgEl = $('#cv-edges-svg');
    var edgesGroupEl = $('#cv-edges-group');
    var draftEdgeEl = $('#cv-draft-edge');
    var worldEl = $('#cv-world');
    var nodesLayerEl = $('#cv-nodes-layer');
    var edgeBadgesEl = $('#cv-edge-badges');
    var spawnMenuEl = $('#cv-spawn-menu');

    // ---------------------------------------------------------------- Toasts and save status
    function showToast(msg, cls, durationMs) {
      var box = $('#cv-toast');
      if (!box) return;
      if (state.toastTimer) clearTimeout(state.toastTimer);
      if (!msg) { box.hidden = true; return; }
      box.className = 'banner cv-toast ' + (cls || 'bg-yellow');
      box.textContent = msg;
      box.hidden = false;
      state.toastTimer = setTimeout(function () {
        box.hidden = true;
      }, durationMs || 4200);
    }

    function setSaveStatus(txt, cls) {
      var pill = $('#cv-save-pill');
      if (!pill) return;
      pill.textContent = txt;
      pill.className = 'tag ' + (cls || 'bg-green-soft');
    }

    // ---------------------------------------------------------------- Persistent top runtime safety strip
    var primaryStopSession = null;
    var P = global.FGPower ? global.FGPower.create({
      getInitialUsage: function () { return state.usage; },
      getInitialSessions: function () { return state.sessions; },
      onPreflightUsage: function (u) { state.usage = u; renderSafetyStrip(); },
      onPreflightSessions: function (s) { state.sessions = s; renderSafetyStrip(); },
      onSessionsChanged: function () { loadMachineStatus(); },
      onLedgerUpdated: function () { loadMachineStatus(); },
      onPowerStateRender: function () { renderSafetyStrip(); },
      onActionError: function (msg) { showToast(msg, 'bg-red-soft', 6000); }
    }) : null;

    function renderSafetyStrip() {
      var u = state.usage;
      var balPill = $('#cv-bal-pill');
      if (balPill) {
        balPill.textContent = (u && u.balance_ccu !== null && u.balance_ccu !== undefined)
          ? ('Balance ' + T.num(u.balance_ccu) + ' CCU')
          : 'Balance — CCU';
      }

      var sObj = state.sessions;
      var list = (sObj && Array.isArray(sObj.sessions)) ? sObj.sessions : [];
      var managed = list.filter(T.isPanelManaged);
      var sessPill = $('#cv-sess-pill');
      var stopBtn = $('#cv-btn-stop-machine');
      var onBtn = $('#cv-btn-power-on');
      primaryStopSession = null;

      if (managed.length > 0) {
        var ms = managed[0];
        primaryStopSession = T.canStop(ms) ? ms.name : null;
        var stopping = !!(primaryStopSession && P && P.isStoppingSession(primaryStopSession));
        var remSec = T.calcRemainingSec(ms.auto_stop_at, ms.remaining_seconds, Date.now());
        var remTxt = remSec !== null ? (' · ' + Math.max(0, Math.ceil(remSec / 60)) + 'm left') : '';
        if (sessPill) {
          sessPill.className = 'pill ' + (stopping ? 'bg-yellow' : 'bg-green');
          sessPill.textContent = (stopping ? 'Stopping: ' : 'G4 Online: ') + T.sessName(ms) + remTxt;
        }
        if (stopBtn) {
          stopBtn.hidden = !primaryStopSession;
          stopBtn.disabled = stopping;
          stopBtn.textContent = stopping ? 'Stopping...' : 'Stop Now';
        }
        if (onBtn) onBtn.hidden = true;
      } else {
        if (sessPill) {
          sessPill.className = 'pill bg-white';
          sessPill.textContent = list.length > 0 ? ('External instances: ' + list.length) : 'G4 Offline';
        }
        if (stopBtn) stopBtn.hidden = true;
        if (onBtn) onBtn.hidden = false;
      }
    }

    function loadMachineStatus() {
      T.api('/api/usage').then(function (u) { state.usage = u; renderSafetyStrip(); }, function () {});
      T.api('/api/sessions').then(function (s) { state.sessions = s; renderSafetyStrip(); }, function (e) {
        if (e && e.body && Array.isArray(e.body.sessions)) {
          state.sessions = e.body;
          renderSafetyStrip();
        }
      });
      if (P) P.loadPowerState();
    }

    // ---------------------------------------------------------------- Lookup & normalization helpers
    function findNode(id) {
      for (var i = 0; i < state.nodes.length; i++) {
        if (state.nodes[i] && String(state.nodes[i].id) === String(id)) return state.nodes[i];
      }
      return null;
    }

    function findAssetObj(assetId) {
      if (!assetId) return null;
      for (var i = 0; i < state.studioAssets.length; i++) {
        var a = state.studioAssets[i];
        if (a && String(a.asset_id || a.id) === String(assetId)) return a;
      }
      for (var j = 0; j < state.subjects.length; j++) {
        var anchs = state.subjects[j].anchor_assets || [];
        for (var k = 0; k < anchs.length; k++) {
          if (anchs[k] && String(anchs[k].asset_id || anchs[k].id) === String(assetId)) return anchs[k];
        }
      }
      return null;
    }

    function findSubjectObj(subjectId) {
      if (!subjectId) return null;
      for (var i = 0; i < state.subjects.length; i++) {
        if (String(state.subjects[i].subject_id) === String(subjectId)) return state.subjects[i];
      }
      return null;
    }

    function normalizeNode(n, idx) {
      var copy = Object.assign({}, n || {});
      copy.id = String(copy.id || copy.node_id || uid('nd'));
      copy.type = copy.type || 'h3_image';
      copy.x = typeof copy.x === 'number' && !isNaN(copy.x) ? Math.round(copy.x) : (80 + (idx % 4) * 360);
      copy.y = typeof copy.y === 'number' && !isNaN(copy.y) ? Math.round(copy.y) : (80 + Math.floor(idx / 4) * 320);
      if (!Array.isArray(copy.stack_asset_ids)) copy.stack_asset_ids = copy.asset_id ? [copy.asset_id] : [];
      if (!Array.isArray(copy.at_refs)) copy.at_refs = [];
      if (copy.type === 'h3_image') {
        copy.width = parseInt(copy.width, 10) || 1440;
        copy.height = parseInt(copy.height, 10) || 2560;
        copy.encoder_profile = copy.encoder_profile || 'shared_heretic_nvfp4';
        copy.title = copy.title || 'Image Gen / Edit';
      } else if (copy.type === 'h3_video') {
        copy.shot_id = copy.shot_id || ('S' + (idx + 1));
        copy.speaker = copy.speaker || 'A';
        copy.frames = parseInt(copy.frames, 10) || 124;
        copy.title = copy.title || ('Shot ' + copy.shot_id);
      } else if (copy.type === 'delivery') {
        copy.title = copy.title || 'BT.709 Delivery Stitch';
      } else if (copy.type === 'subject') {
        copy.title = copy.title || '@Nova Subject Pack';
      } else {
        copy.title = copy.title || 'Reference Asset';
      }
      return copy;
    }

    function normalizeEdge(e, idx) {
      var copy = Object.assign({}, e || {});
      copy.id = String(copy.id || copy.edge_id || uid('ed'));
      copy.source = String(copy.source || copy.from || '');
      copy.target = String(copy.target || copy.to || '');
      copy.role = copy.role || 'first_frame';
      if (copy.slot_index !== undefined && copy.slot_index !== null) {
        copy.slot_index = parseInt(copy.slot_index, 10) || 1;
      }
      return copy;
    }

    function nodeShortAtTag(node) {
      if (!node) return '';
      if (node.type === 'subject') {
        var sub = node.subject || findSubjectObj(node.subject_id);
        if (sub) return sub.at_tag || ('@' + (sub.short_name || 'Nova'));
        return '@' + String(node.title || 'Nova').replace(/^@/, '').replace(/\s+/g, '_');
      }
      var ast = node.active_asset || findAssetObj(node.active_asset_id || node.asset_id);
      if (ast && global.FGStudio) {
        var t = global.FGStudio.assetAtTag(ast);
        if (t) return t;
      }
      var clean = String(node.shot_id || node.title || node.id).replace(/^@/, '').replace(/\s+/g, '_');
      return '@' + clean;
    }

    function incomingEdges(nodeId) {
      return state.edges.filter(function (e) { return e && String(e.target) === String(nodeId); });
    }

    function countVideoRefImagesForNode(videoNodeId, extraSourceNode) {
      var ins = incomingEdges(videoNodeId);
      var total = 0;
      ins.forEach(function (e) {
        var src = findNode(e.source);
        if (!src) return;
        if (src.type === 'subject') {
          var sub = src.subject || findSubjectObj(src.subject_id);
          var anchCnt = (sub && Array.isArray(sub.anchor_asset_ids) && sub.anchor_asset_ids.length) ? Math.min(2, sub.anchor_asset_ids.length) : 2;
          total += anchCnt;
        } else if (src.type === 'asset' || src.type === 'h3_image' || src.type === 'h3_video') {
          total += 1;
        }
      });
      if (extraSourceNode) {
        if (extraSourceNode.type === 'subject') {
          var exSub = extraSourceNode.subject || findSubjectObj(extraSourceNode.subject_id);
          var exCnt = (exSub && Array.isArray(exSub.anchor_asset_ids) && exSub.anchor_asset_ids.length) ? Math.min(2, exSub.anchor_asset_ids.length) : 2;
          total += exCnt;
        } else {
          total += 1;
        }
      }
      return total;
    }

    // ---------------------------------------------------------------- Viewport transforms & minimap
    function screenToWorld(clientX, clientY) {
      var r = stageEl.getBoundingClientRect();
      return {
        x: (clientX - r.left - state.viewport.x) / state.viewport.zoom,
        y: (clientY - r.top - state.viewport.y) / state.viewport.zoom
      };
    }

    function applyViewportTransform() {
      var z = clamp(Number(state.viewport.zoom) || 1, MIN_ZOOM, MAX_ZOOM);
      state.viewport.zoom = z;
      var x = Number(state.viewport.x) || 0;
      var y = Number(state.viewport.y) || 0;
      var tf = 'translate3d(' + x.toFixed(1) + 'px,' + y.toFixed(1) + 'px,0) scale(' + z.toFixed(4) + ')';
      if (svgEl) svgEl.style.transform = tf;
      if (worldEl) worldEl.style.transform = tf;
      if (stageEl) {
        var step = Math.max(8, 24 * z);
        stageEl.style.backgroundSize = step.toFixed(1) + 'px ' + step.toFixed(1) + 'px';
        stageEl.style.backgroundPosition = x.toFixed(1) + 'px ' + y.toFixed(1) + 'px';
      }
      var zr = $('#cv-zoom-reset');
      if (zr) zr.textContent = Math.round(z * 100) + '%';
      renderMinimap();
    }

    function zoomAtPoint(nextZoom, clientX, clientY) {
      var r = stageEl.getBoundingClientRect();
      var cx = clientX !== undefined ? clientX : (r.left + r.width / 2);
      var cy = clientY !== undefined ? clientY : (r.top + r.height / 2);
      var before = screenToWorld(cx, cy);
      var z = clamp(nextZoom, MIN_ZOOM, MAX_ZOOM);
      state.viewport.zoom = z;
      state.viewport.x = (cx - r.left) - before.x * z;
      state.viewport.y = (cy - r.top) - before.y * z;
      applyViewportTransform();
      scheduleSaveCanvas(true);
    }

    function fitView() {
      if (!stageEl || !state.nodes.length) {
        state.viewport = { x: 76, y: 54, zoom: 1.0 };
        applyViewportTransform();
        return;
      }
      var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      state.nodes.forEach(function (n) {
        minX = Math.min(minX, n.x);
        minY = Math.min(minY, n.y);
        maxX = Math.max(maxX, n.x + NODE_W);
        maxY = Math.max(maxY, n.y + 390);
      });
      var r = stageEl.getBoundingClientRect();
      var pad = 64;
      var bw = Math.max(320, maxX - minX);
      var bh = Math.max(320, maxY - minY);
      var zx = (r.width - pad * 2) / bw;
      var zy = (r.height - pad * 2) / bh;
      var z = clamp(Math.min(zx, zy, 1.15), MIN_ZOOM, MAX_ZOOM);
      state.viewport.zoom = z;
      state.viewport.x = (r.width - bw * z) / 2 - minX * z;
      state.viewport.y = (r.height - bh * z) / 2 - minY * z;
      applyViewportTransform();
      scheduleSaveCanvas(true);
    }

    function autoLayout() {
      if (!state.nodes.length) return;
      var cols = { subject: [], asset: [], h3_image: [], h3_video: [], delivery: [] };
      state.nodes.forEach(function (n) {
        var bucket = cols[n.type] ? n.type : 'h3_image';
        cols[bucket].push(n);
      });
      var colGroups = [
        cols.subject.concat(cols.asset),
        cols.h3_image,
        cols.h3_video,
        cols.delivery
      ].filter(function (arr) { return arr.length > 0; });

      var curX = 80;
      colGroups.forEach(function (arr) {
        arr.forEach(function (n, rowIdx) {
          n.x = curX;
          n.y = 70 + rowIdx * 430;
          var el = nodesLayerEl.querySelector('[data-cv-node-id="' + CSS.escape(n.id) + '"]');
          if (el) {
            el.style.left = n.x + 'px';
            el.style.top = n.y + 'px';
          }
        });
        curX += 390;
      });
      renderEdges();
      fitView();
      scheduleSaveCanvas(false);
      showToast('Canvas arranged by pipeline topology.', 'bg-green-soft', 2400);
    }

    function computeWorldBounds() {
      if (!state.nodes.length) return { minX: 0, minY: 0, maxX: 1400, maxY: 900 };
      var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      state.nodes.forEach(function (n) {
        minX = Math.min(minX, n.x - 100);
        minY = Math.min(minY, n.y - 100);
        maxX = Math.max(maxX, n.x + NODE_W + 100);
        maxY = Math.max(maxY, n.y + 440);
      });
      return {
        minX: minX,
        minY: minY,
        maxX: Math.max(minX + 800, maxX),
        maxY: Math.max(minY + 600, maxY)
      };
    }

    function renderMinimap() {
      var mm = $('#cv-minimap');
      var mmNodes = $('#cv-minimap-nodes');
      var mmVp = $('#cv-minimap-vp');
      if (!mm || !mmNodes || !mmVp || !stageEl) return;
      var mw = mm.clientWidth || 170;
      var mh = mm.clientHeight || 110;
      var b = computeWorldBounds();
      var bw = b.maxX - b.minX;
      var bh = b.maxY - b.minY;
      var scale = Math.min(mw / bw, mh / bh);

      mmNodes.innerHTML = state.nodes.map(function (n) {
        var nx = (n.x - b.minX) * scale;
        var ny = (n.y - b.minY) * scale;
        var nw = Math.max(8, NODE_W * scale);
        var nh = Math.max(6, 260 * scale);
        return '<div class="cv-mm-node type-' + esc(n.type) + '" style="left:' + nx.toFixed(1) + 'px;top:' + ny.toFixed(1) + 'px;width:' + nw.toFixed(1) + 'px;height:' + nh.toFixed(1) + 'px;"></div>';
      }).join('');

      var sr = stageEl.getBoundingClientRect();
      var vx0 = (-state.viewport.x / state.viewport.zoom - b.minX) * scale;
      var vy0 = (-state.viewport.y / state.viewport.zoom - b.minY) * scale;
      var vw = (sr.width / state.viewport.zoom) * scale;
      var vh = (sr.height / state.viewport.zoom) * scale;
      mmVp.style.left = clamp(vx0, 0, mw - 6).toFixed(1) + 'px';
      mmVp.style.top = clamp(vy0, 0, mh - 6).toFixed(1) + 'px';
      mmVp.style.width = clamp(vw, 8, mw).toFixed(1) + 'px';
      mmVp.style.height = clamp(vh, 8, mh).toFixed(1) + 'px';
    }

    // ---------------------------------------------------------------- SVG cubic Bezier edge rendering
    function bezierPathD(x1, y1, x2, y2) {
      var dx = Math.max(64, Math.abs(x2 - x1) * 0.48);
      return 'M ' + x1.toFixed(1) + ' ' + y1.toFixed(1) +
        ' C ' + (x1 + dx).toFixed(1) + ' ' + y1.toFixed(1) + ', ' +
        (x2 - dx).toFixed(1) + ' ' + y2.toFixed(1) + ', ' +
        x2.toFixed(1) + ' ' + y2.toFixed(1);
    }

    function renderEdges() {
      if (!edgesGroupEl || !edgeBadgesEl) return;
      var svgParts = [];
      var badgeParts = [];

      state.edges.forEach(function (e) {
        var sNode = findNode(e.source);
        var tNode = findNode(e.target);
        if (!sNode || !tNode) return;
        var x1 = sNode.x + NODE_W + 2;
        var y1 = sNode.y + PORT_Y_OFFSET;
        var x2 = tNode.x - 2;
        var y2 = tNode.y + PORT_Y_OFFSET;
        var d = bezierPathD(x1, y1, x2, y2);
        var roleKey = e.role || 'first_frame';
        svgParts.push(
          '<g class="cv-edge-group" data-cv-edge-id="' + esc(e.id) + '">' +
            '<path class="cv-edge-hit" d="' + d + '"></path>' +
            '<path class="cv-edge-outline" d="' + d + '"></path>' +
            '<path class="cv-edge-path role-' + esc(roleKey) + '" d="' + d + '"></path>' +
          '</g>'
        );

        var mx = (x1 + x2) / 2;
        var my = (y1 + y2) / 2;
        var slotPrefix = e.slot_index ? (['①', '②', '③'][e.slot_index - 1] || '') : '';
        var rText = ROLE_BADGE_MAP[roleKey] || roleKey;
        badgeParts.push(
          '<button type="button" class="cv-edge-pill" style="left:' + mx.toFixed(1) + 'px;top:' + my.toFixed(1) + 'px;" data-cv-del-edge="' + esc(e.id) + '" title="Click to disconnect edge">' +
            '<span>' + esc((slotPrefix ? slotPrefix + ' ' : '') + rText) + '</span>' +
            '<span>×</span>' +
          '</button>'
        );
      });

      edgesGroupEl.innerHTML = svgParts.join('');
      edgeBadgesEl.innerHTML = badgeParts.join('');
    }

    // ---------------------------------------------------------------- Node rendering
    function resolveNodeStackAssets(node) {
      var list = [];
      var seen = {};
      if (Array.isArray(node.stack_assets)) {
        node.stack_assets.forEach(function (a) {
          if (a && (a.asset_id || a.id) && !seen[a.asset_id || a.id]) {
            seen[a.asset_id || a.id] = true;
            list.push(a);
          }
        });
      }
      (node.stack_asset_ids || []).forEach(function (aid) {
        if (aid && !seen[aid]) {
          var found = findAssetObj(aid);
          seen[aid] = true;
          list.push(found || { asset_id: aid, filename: aid });
        }
      });
      if (node.active_asset && (node.active_asset.asset_id || node.active_asset.id) && !seen[node.active_asset.asset_id || node.active_asset.id]) {
        list.push(node.active_asset);
      } else if (node.asset_id && !seen[node.asset_id]) {
        var fa = findAssetObj(node.asset_id);
        list.push(fa || { asset_id: node.asset_id, filename: node.asset_id });
      }
      return list;
    }

    function buildAtCandidatesForCanvas(targetNode) {
      var cands = [];
      (state.subjects || []).forEach(function (sub) {
        cands.push({
          kind: 'subject',
          subject_id: sub.subject_id,
          short_name: sub.short_name,
          at_tag: sub.at_tag || ('@' + sub.short_name),
          anchor_assets: sub.anchor_assets || [],
          role_label: 'Subject'
        });
      });
      if (targetNode) {
        incomingEdges(targetNode.id).forEach(function (e, idx) {
          var up = findNode(e.source);
          if (!up) return;
          var stack = resolveNodeStackAssets(up);
          var thumb = '';
          if (up.type === 'subject') {
            var sub = up.subject || findSubjectObj(up.subject_id);
            if (sub && Array.isArray(sub.anchor_assets) && sub.anchor_assets[0] && global.FGStudio) {
              thumb = global.FGStudio.assetThumbUrl(sub.anchor_assets[0]);
            }
          } else if (stack[0] && global.FGStudio) {
            thumb = global.FGStudio.assetThumbUrl(stack[0]);
          }
          cands.push({
            kind: up.type === 'subject' ? 'subject' : 'asset',
            subject_id: up.subject_id || '',
            asset_id: up.active_asset_id || up.asset_id || '',
            at_tag: nodeShortAtTag(up),
            label: up.title || up.id,
            thumb_url: thumb,
            slot_index: e.slot_index || (idx + 1),
            role_label: ROLE_BADGE_MAP[e.role] || 'Upstream Ref'
          });
        });
      }
      (state.studioAssets || []).slice(0, 20).forEach(function (a) {
        cands.push(Object.assign({}, a, { kind: 'asset' }));
      });
      return cands;
    }

    function buildSingleNodeHTML(node) {
      var typeLabels = {
        subject: 'Subject',
        asset: 'Asset / Frame',
        h3_image: 'Image Gen',
        h3_video: 'Video Gen',
        delivery: 'Delivery'
      };
      var hasInPort = (node.type !== 'subject' && node.type !== 'asset');
      var hasOutPort = (node.type !== 'delivery');
      var bodyHTML = '';

      if (node.type === 'subject' || node.type === 'asset') {
        var sub = node.type === 'subject' ? (node.subject || findSubjectObj(node.subject_id)) : null;
        var ast = node.active_asset || findAssetObj(node.active_asset_id || node.asset_id);
        var mediaInner = '';
        if (sub && Array.isArray(sub.anchor_assets) && sub.anchor_assets.length) {
          var u0 = global.FGStudio ? global.FGStudio.assetThumbUrl(sub.anchor_assets[0]) : (sub.anchor_assets[0].thumb_url || '');
          mediaInner = u0 ? '<img src="' + esc(u0) + '" alt="">' : '<span class="strong">' + esc(sub.at_tag || ('@' + sub.short_name)) + '</span>';
        } else if (ast) {
          var ua = global.FGStudio ? global.FGStudio.assetThumbUrl(ast) : (ast.thumb_url || '');
          mediaInner = ua ? '<img src="' + esc(ua) + '" alt="">' : '<span class="small">' + esc(ast.filename || ast.asset_id) + '</span>';
        } else {
          mediaInner = '<span class="small sub">Click below to bind @Nova or an image asset</span>';
        }
        var tagBadge = nodeShortAtTag(node);
        bodyHTML =
          '<div class="wrap between g6">' +
            '<span class="pill bg-yellow-soft">' + esc(tagBadge) + '</span>' +
            (sub && (sub.default_voice_asset_id || sub.default_voice_asset) ? '<span class="tag bg-white">Has Voice</span>' : '') +
          '</div>' +
          '<div class="cv-media-stage">' + mediaInner + '</div>' +
          '<div class="wrap g6">' +
            '<button type="button" class="cv-btn-xs bg-yellow grow" data-cv-bind-asset="' + esc(node.id) + '">Pick @Subject / Asset</button>' +
            (ast ? '<button type="button" class="cv-btn-xs" data-cv-open-drawer="' + esc(node.id) + '">Refine</button>' : '') +
          '</div>';
      } else if (node.type === 'h3_image') {
        var stack = resolveNodeStackAssets(node);
        var activeId = node.active_asset_id || (stack[stack.length - 1] && (stack[stack.length - 1].asset_id || stack[stack.length - 1].id)) || '';
        var activeIdx = 0;
        for (var si = 0; si < stack.length; si++) {
          if (String(stack[si].asset_id || stack[si].id) === String(activeId)) { activeIdx = si; break; }
        }
        var curImgObj = stack[activeIdx] || null;
        var imgUrl = (curImgObj && global.FGStudio) ? global.FGStudio.assetThumbUrl(curImgObj) : '';
        var isSquare = Number(node.width) === Number(node.height);
        var curSizeVal = (node.width || 1440) + 'x' + (node.height || 2560);

        var stackOverlay = '';
        if (stack.length > 0) {
          var isStar = !!(curImgObj && curImgObj.is_starred);
          stackOverlay = '<div class="cv-stack-bar">' +
            '<div class="wrap g4">' +
              (stack.length > 1 ? '<button type="button" class="cv-btn-xs" data-cv-stack-step="-1">◀</button>' : '') +
              '<span class="num">Stack ' + (activeIdx + 1) + '/' + stack.length + '</span>' +
              (stack.length > 1 ? '<button type="button" class="cv-btn-xs" data-cv-stack-step="1">▶</button>' : '') +
            '</div>' +
            '<button type="button" class="cv-btn-xs ' + (isStar ? 'bg-yellow' : '') + '" data-cv-star-cur="1">' + (isStar ? '★ Final' : '★ Mark Final') + '</button>' +
          '</div>';
        }

        var newerWarn = node.has_newer_version
          ? '<div class="banner bg-yellow small"><span>Newer upstream ref available</span><button type="button" class="cv-btn-xs" data-cv-sync-newer="1">Switch</button></div>'
          : '';

        bodyHTML =
          newerWarn +
          '<div class="cv-media-stage' + (isSquare ? ' is-square' : '') + '">' +
            (imgUrl ? '<img src="' + esc(imgUrl) + '" alt="">' : '<span class="small sub">Pending Image Gen (' + esc(curSizeVal) + ')</span>') +
            stackOverlay +
          '</div>' +
          '<div class="at-input-wrap">' +
            '<div class="at-capsules-row"></div>' +
            '<textarea class="cv-mini-textarea cv-node-prompt" rows="2" placeholder="Type @ to mention subjects/refs, or /2x2-storyboard...">' + esc(node.raw_prompt || '') + '</textarea>' +
          '</div>' +
          '<div class="po-fields">' +
            '<select class="cv-mini-select cv-node-size">' +
              SIZE_OPTIONS.map(function (so) {
                return '<option value="' + esc(so.val) + '"' + (so.val === curSizeVal ? ' selected' : '') + '>' + esc(so.label) + '</option>';
              }).join('') +
            '</select>' +
            '<select class="cv-mini-select cv-node-encoder">' +
              '<option value="shared_heretic_nvfp4"' + (node.encoder_profile !== 'official_nvfp4' ? ' selected' : '') + '>Shared Fast NVFP4</option>' +
              '<option value="official_nvfp4"' + (node.encoder_profile === 'official_nvfp4' ? ' selected' : '') + '>Official NVFP4</option>' +
            '</select>' +
          '</div>' +
          '<div class="wrap g4">' +
            '<button type="button" class="cv-btn-xs bg-pink grow" data-cv-run-node="' + esc(node.id) + '">Approve &amp; Render</button>' +
            '<button type="button" class="cv-btn-xs bg-blue-soft" data-cv-split-node="' + esc(node.id) + '" data-grid="2x2"' + (curImgObj ? '' : ' disabled') + '>Split 4</button>' +
            '<button type="button" class="cv-btn-xs bg-blue-soft" data-cv-split-node="' + esc(node.id) + '" data-grid="3x3"' + (curImgObj ? '' : ' disabled') + '>Split 9</button>' +
            '<button type="button" class="cv-btn-xs" data-cv-open-drawer="' + esc(node.id) + '">Drawer</button>' +
          '</div>';
      } else if (node.type === 'h3_video') {
        var refCount = countVideoRefImagesForNode(node.id, null);
        var cpsObj = calcCpsInfo(node.dialogue_text, node.frames);
        var vUrl = node.take_preview_url || '';
        var fVal = parseInt(node.frames, 10) || 124;
        var fOpts = VALID_FRAMES.slice();
        if (fOpts.indexOf(fVal) < 0) { fOpts.push(fVal); fOpts.sort(function (a, b) { return a - b; }); }

        bodyHTML =
          '<div class="wrap between g6">' +
            '<span class="pill bg-yellow">' + esc(node.shot_id || 'S1') + '</span>' +
            '<span class="tag ' + (refCount >= 3 ? 'bg-pink-soft' : 'bg-blue-soft') + '">Refs ' + esc(refCount) + '/3</span>' +
            '<span class="tag ' + (cpsObj.over ? 'bg-red' : 'bg-green-soft') + '">' +
              (cpsObj.chars > 0 ? ('Pace ' + esc(cpsObj.cps.toFixed(1)) + '/s') : 'Silent') +
            '</span>' +
          '</div>' +
          '<div class="cv-media-stage">' +
            (vUrl
              ? '<video controls playsinline preload="metadata" src="' + esc(vUrl) + '"></video>'
              : '<span class="small sub">9:16 Video Gen shot pending render</span>') +
          '</div>' +
          '<div class="wrap g4">' +
            '<button type="button" class="cv-btn-xs" data-cv-extract="' + esc(node.id) + '" data-pos="first"' + (vUrl ? '' : ' disabled') + '>First Frame→</button>' +
            '<button type="button" class="cv-btn-xs" data-cv-extract="' + esc(node.id) + '" data-pos="last"' + (vUrl ? '' : ' disabled') + '>Last Frame→</button>' +
            '<button type="button" class="cv-btn-xs bg-yellow-soft" data-cv-extract="' + esc(node.id) + '" data-pos="timestamp"' + (vUrl ? '' : ' disabled') + '>Cur Frame→</button>' +
          '</div>' +
          '<div class="po-fields">' +
            '<input type="text" class="cv-mini-input cv-node-shotid" value="' + esc(node.shot_id || 'S1') + '" placeholder="Shot S1">' +
            '<select class="cv-mini-select cv-node-frames">' +
              fOpts.map(function (fv) {
                return '<option value="' + esc(fv) + '"' + (fv === fVal ? ' selected' : '') + '>' + esc(fv) + 'f (' + esc((fv / 24).toFixed(1)) + 's)</option>';
              }).join('') +
            '</select>' +
          '</div>' +
          '<textarea class="cv-mini-textarea cv-node-dialogue" rows="2" placeholder="Dialogue <d> (live pace check <=3.6/s)">' + esc(node.dialogue_text || '') + '</textarea>' +
          '<div class="at-input-wrap">' +
            '<div class="at-capsules-row"></div>' +
            '<textarea class="cv-mini-textarea cv-node-prompt" rows="2" placeholder="Type @ to mention subject/first-frame and describe motion &amp; framing...">' + esc(node.raw_prompt || '') + '</textarea>' +
          '</div>';
      } else if (node.type === 'delivery') {
        var upShots = incomingEdges(node.id).map(function (e) { return findNode(e.source); }).filter(Boolean);
        bodyHTML =
          '<div class="flat bg-green-soft col g4">' +
            '<span class="strong small">Connected upstream shots: ' + esc(upShots.length) + '</span>' +
            '<span class="small sub">' + (upShots.length ? esc(upShots.map(function (s) { return s.shot_id || s.title; }).join(' → ')) : 'Drag from a shot + port into this node') + '</span>' +
          '</div>' +
          '<div class="wrap g6">' +
            '<button type="button" class="cv-btn-xs bg-green grow" data-cv-goto-qc="1">Open QC &amp; Stitch</button>' +
            '<a class="cv-btn-xs bg-yellow" href="' + esc(T.assetsUrl(state.taskId)) + '" data-page="assets">Cloud Drive</a>' +
          '</div>';
      }

      var stackCls = (node.type === 'h3_image' && resolveNodeStackAssets(node).length > 1) ? ' has-stack' : '';
      var selCls = (state.selectedNodeId === node.id) ? ' is-selected' : '';

      return '<article class="cv-node' + stackCls + selCls + '" data-cv-node-id="' + esc(node.id) + '" style="left:' + node.x + 'px;top:' + node.y + 'px;">' +
        (hasInPort ? '<div class="cv-port cv-port-in" data-cv-port-in="' + esc(node.id) + '" title="Reference input port">●</div>' : '') +
        (hasOutPort ? '<button type="button" class="cv-port cv-port-out" data-cv-port-out="' + esc(node.id) + '" title="Drag to connect or click to spawn downstream node">+</button>' : '') +
        '<div class="cv-node-head type-' + esc(node.type) + '" data-cv-drag-handle="' + esc(node.id) + '">' +
          '<div class="wrap g6">' +
            '<span class="tag bg-white">' + esc(typeLabels[node.type] || node.type) + '</span>' +
            '<span class="strong small path-text">' + esc(node.title || node.id) + '</span>' +
          '</div>' +
          '<button type="button" class="cv-btn-xs" data-cv-del-node="' + esc(node.id) + '" title="Delete node">×</button>' +
        '</div>' +
        '<div class="cv-node-body">' + bodyHTML + '</div>' +
      '</article>';
    }

    function renderAllNodesAndEdges() {
      if (!nodesLayerEl) return;
      nodesLayerEl.innerHTML = state.nodes.map(buildSingleNodeHTML).join('');
      nodesLayerEl.querySelectorAll('.cv-node').forEach(function (el) {
        var nid = el.getAttribute('data-cv-node-id');
        var nObj = findNode(nid);
        var ta = el.querySelector('.cv-node-prompt');
        if (nObj && ta && global.FGStudio && global.FGStudio.attachAtMention) {
          global.FGStudio.attachAtMention(ta, function () {
            return buildAtCandidatesForCanvas(nObj);
          }, {
            onRefsChange: function (refs) {
              nObj.at_refs = refs.map(function (r) { return { tag: r.tag, kind: r.kind, id: r.id, role: r.role }; });
            }
          });
        }
      });
      renderEdges();
      renderMinimap();
      T.fixLinks();
    }

    // ---------------------------------------------------------------- Edge validation & downstream spawn
    function connectNodes(sourceId, targetId, preferredRole) {
      if (!sourceId || !targetId || String(sourceId) === String(targetId)) return false;
      var sNode = findNode(sourceId);
      var tNode = findNode(targetId);
      if (!sNode || !tNode) return false;

      var dup = state.edges.some(function (e) {
        return String(e.source) === String(sourceId) && String(e.target) === String(targetId);
      });
      if (dup) {
        showToast('These two nodes are already connected.', 'bg-yellow-soft', 2400);
        return false;
      }

      if (tNode.type === 'h3_video') {
        var projected = countVideoRefImagesForNode(tNode.id, sNode);
        if (projected > 3) {
          showToast('Blocked: Video Gen shots allow at most 3 reference images (this edge would make ' + projected + '/3). Disconnect an older edge first.', 'bg-red', 5200);
          return false;
        }
      }

      var curIns = incomingEdges(tNode.id);
      var slotIdx = curIns.length + 1;
      var role = preferredRole;
      if (!role) {
        if (tNode.type === 'delivery') role = 'delivery';
        else if (sNode.type === 'subject') role = 'subject';
        else if (slotIdx === 1) role = 'first_frame';
        else role = 'scene';
      }

      state.edges.push({
        id: uid('ed'),
        source: sNode.id,
        target: tNode.id,
        role: role,
        slot_index: tNode.type === 'delivery' ? undefined : Math.min(3, slotIdx)
      });

      // Auto-inject upstream @tag into downstream prompt
      if (tNode.type === 'h3_image' || tNode.type === 'h3_video') {
        var tag = nodeShortAtTag(sNode);
        if (tag && String(tNode.raw_prompt || '').indexOf(tag) < 0) {
          tNode.raw_prompt = (tag + ' ' + (tNode.raw_prompt || '')).trim() + ' ';
        }
      }

      renderAllNodesAndEdges();
      scheduleSaveCanvas(false);
      return true;
    }

    function nextShotId() {
      var maxN = 0;
      state.nodes.forEach(function (n) {
        if (n.type === 'h3_video') {
          var m = String(n.shot_id || '').match(/(\d+)/);
          if (m) maxN = Math.max(maxN, parseInt(m[1], 10));
        }
      });
      return 'S' + (maxN + 1);
    }

    function createNodeOnCanvas(nodeType, worldX, worldY, extraProps) {
      var base = normalizeNode(Object.assign({
        id: uid('nd'),
        type: nodeType,
        x: Math.round(worldX),
        y: Math.round(worldY)
      }, extraProps || {}), state.nodes.length);

      if (nodeType === 'subject' && !base.subject_id && state.subjects[0]) {
        base.subject_id = state.subjects[0].subject_id;
        base.subject = state.subjects[0];
        base.title = (state.subjects[0].at_tag || ('@' + state.subjects[0].short_name)) + ' Subject Pack';
      }
      if (nodeType === 'h3_video' && !extraProps) {
        var sid = nextShotId();
        base.shot_id = sid;
        base.title = 'Shot ' + sid;
      }
      state.nodes.push(base);
      state.selectedNodeId = base.id;
      return base;
    }

    function openSpawnMenu(sourceId, worldX, worldY, screenLeft, screenTop) {
      var sNode = findNode(sourceId);
      if (!sNode || !spawnMenuEl) return;
      state.spawnCtx = { sourceId: sourceId, worldX: worldX, worldY: worldY };
      var delivBtn = $('#cv-spawn-delivery-btn');
      if (delivBtn) delivBtn.hidden = (sNode.type !== 'h3_video');
      var sr = stageEl.getBoundingClientRect();
      var left = clamp(screenLeft - sr.left, 12, Math.max(12, sr.width - 244));
      var top = clamp(screenTop - sr.top, 12, Math.max(12, sr.height - 190));
      spawnMenuEl.style.left = left + 'px';
      spawnMenuEl.style.top = top + 'px';
      spawnMenuEl.hidden = false;
    }

    function closeSpawnMenu() {
      if (spawnMenuEl) spawnMenuEl.hidden = true;
      state.spawnCtx = null;
    }

    // ---------------------------------------------------------------- Canvas load & debounced autosave
    function serializeNodesForSave() {
      return state.nodes.map(function (n) {
        return {
          id: n.id,
          type: n.type,
          title: n.title || '',
          x: Math.round(n.x || 0),
          y: Math.round(n.y || 0),
          subject_id: n.subject_id || undefined,
          asset_id: n.asset_id || undefined,
          stack_asset_ids: Array.isArray(n.stack_asset_ids) ? n.stack_asset_ids : [],
          active_asset_id: n.active_asset_id || undefined,
          shot_id: n.shot_id || undefined,
          speaker: n.speaker || undefined,
          frames: n.frames || undefined,
          dialogue_text: n.dialogue_text || undefined,
          raw_prompt: n.raw_prompt || undefined,
          compiled_prompt: n.compiled_prompt || undefined,
          at_refs: Array.isArray(n.at_refs) ? n.at_refs : [],
          width: n.width || undefined,
          height: n.height || undefined,
          encoder_profile: n.encoder_profile || undefined
        };
      });
    }

    function saveCanvasNow() {
      if (!state.canvasId || T.isStub) {
        setSaveStatus('Saved (Local)', 'bg-green-soft');
        return Promise.resolve();
      }
      state.saving = true;
      setSaveStatus('Saving...', 'bg-yellow-soft');
      return T.api('/api/canvases/' + encodeURIComponent(state.canvasId), {
        method: 'PUT',
        body: {
          title: state.title,
          task_id: state.taskId || undefined,
          viewport: state.viewport,
          nodes: serializeNodesForSave(),
          edges: state.edges
        }
      }).then(function (res) {
        state.saving = false;
        setSaveStatus('Autosaved', 'bg-green-soft');
        var c = (res && res.canvas) || res;
        if (c && Array.isArray(c.nodes)) {
          // Merge derived backend preview fields without resetting dragged node coordinates
          var byId = {};
          c.nodes.forEach(function (sn) { byId[String(sn.id || sn.node_id)] = sn; });
          state.nodes.forEach(function (ln) {
            var sn = byId[ln.id];
            if (sn) {
              if (sn.stack_assets) ln.stack_assets = sn.stack_assets;
              if (sn.active_asset) ln.active_asset = sn.active_asset;
              if (sn.subject) ln.subject = sn.subject;
              if (sn.take_preview_url) ln.take_preview_url = sn.take_preview_url;
              if ('has_newer_version' in sn) ln.has_newer_version = sn.has_newer_version;
              if (sn.newer_asset_id) ln.newer_asset_id = sn.newer_asset_id;
            }
          });
        }
      }, function (e) {
        state.saving = false;
        setSaveStatus('Save Failed', 'bg-red-soft');
        showToast('Canvas save failed: ' + (e && e.message ? e.message : String(e)), 'bg-red-soft');
      });
    }

    function scheduleSaveCanvas(viewportOnly) {
      setSaveStatus(viewportOnly ? 'Viewport pending...' : 'Pending save...', 'bg-yellow-soft');
      if (state.saveTimer) clearTimeout(state.saveTimer);
      state.saveTimer = setTimeout(function () {
        state.saveTimer = null;
        saveCanvasNow();
      }, viewportOnly ? 900 : 480);
    }

    function applyCanvasPayload(c) {
      if (!c) return;
      state.canvasId = String(c.canvas_id || c.id || state.canvasId);
      if (c.task_id) state.taskId = String(c.task_id);
      state.title = c.title || 'FrameGrid Node Canvas';
      if ($('#cv-title-input')) $('#cv-title-input').value = state.title;
      var vp = c.viewport || c.viewport_json;
      if (vp && typeof vp === 'object') {
        state.viewport = {
          x: typeof vp.x === 'number' ? vp.x : 76,
          y: typeof vp.y === 'number' ? vp.y : 54,
          zoom: clamp(Number(vp.zoom) || 1.0, MIN_ZOOM, MAX_ZOOM)
        };
      }
      var rawNodes = Array.isArray(c.nodes) ? c.nodes : [];
      var rawEdges = Array.isArray(c.edges) ? c.edges : [];
      state.nodes = rawNodes.map(normalizeNode);
      state.edges = rawEdges.map(normalizeEdge);

      // Seed a starter pipeline topology for a brand-new blank canvas (@Nova -> Image Gen -> S1 Shot -> Delivery)
      if (!state.nodes.length) {
        var nSub = createNodeOnCanvas('subject', 70, 90, { title: '@Nova Subject Pack' });
        var nImg = createNodeOnCanvas('h3_image', 450, 80, {
          title: 'Image Gen · Face-Lock / Outfit Edit',
          raw_prompt: '@Nova wearing a beige casual jacket smiling on a sunny street corner, 9:16 candid portrait',
          width: 1440,
          height: 2560
        });
        var nVid = createNodeOnCanvas('h3_video', 830, 80, {
          shot_id: 'S1',
          title: 'Shot S1 Opening Dialogue',
          frames: 124,
          dialogue_text: 'Hi everyone, today we are taking a quick look at this practical new release.',
          raw_prompt: '@Nova facing the camera naturally with a warm opening smile'
        });
        var nDel = createNodeOnCanvas('delivery', 1210, 110, { title: 'BT.709 Delivery Stitch' });
        state.edges = [
          { id: uid('ed'), source: nSub.id, target: nImg.id, role: 'subject', slot_index: 1 },
          { id: uid('ed'), source: nImg.id, target: nVid.id, role: 'first_frame', slot_index: 1 },
          { id: uid('ed'), source: nVid.id, target: nDel.id, role: 'delivery' }
        ];
        scheduleSaveCanvas(false);
      }

      // If URL carries append_asset_id (e.g. from QC frame extraction), append a continuation node chain
      if (state.appendAssetId) {
        var aidToAppend = state.appendAssetId;
        state.appendAssetId = '';
        var already = state.nodes.some(function (n) { return String(n.asset_id || n.active_asset_id) === String(aidToAppend); });
        if (!already) {
          var maxRight = 80;
          state.nodes.forEach(function (n) { maxRight = Math.max(maxRight, n.x + 360); });
          var frameAst = findAssetObj(aidToAppend);
          var fNode = createNodeOnCanvas('asset', maxRight, 100, {
            title: 'Extracted Continuation Frame',
            asset_id: aidToAppend,
            active_asset_id: aidToAppend,
            active_asset: frameAst || undefined
          });
          var nextSid = nextShotId();
          var nextS = createNodeOnCanvas('h3_video', maxRight + 370, 100, {
            shot_id: nextSid,
            title: 'Continuation Shot ' + nextSid,
            frames: 124
          });
          connectNodes(fNode.id, nextS.id, 'first_frame');
          showToast('Extracted frame added to canvas and wired into a new continuation shot.', 'bg-green-soft');
        }
      }

      applyViewportTransform();
      renderAllNodesAndEdges();
      renderCanvasSelect();
    }

    function renderCanvasSelect() {
      var sel = $('#cv-canvas-select');
      if (!sel) return;
      if (!state.canvases.length) {
        sel.innerHTML = '<option value="' + esc(state.canvasId) + '">' + esc(state.title) + '</option>';
        return;
      }
      sel.innerHTML = state.canvases.map(function (c) {
        var cid = String(c.canvas_id || c.id || '');
        var label = (c.title || ('Canvas #' + cid)) + (c.task_id ? (' [Task #' + c.task_id + ']') : '');
        return '<option value="' + esc(cid) + '">' + esc(label) + '</option>';
      }).join('');
      if (state.canvasId) sel.value = state.canvasId;
    }

    function loadStudioPoolAndCanvases() {
      var pPool = Promise.all([
        T.api('/api/studio/subjects').then(function (d) {
          state.subjects = (d && Array.isArray(d.subjects)) ? d.subjects : [];
        }, function () {}),
        T.api('/api/studio/assets' + (state.taskId ? ('?task_id=' + encodeURIComponent(state.taskId)) : '')).then(function (d) {
          state.studioAssets = (d && Array.isArray(d.assets)) ? d.assets : [];
          if (d && Array.isArray(d.subjects) && d.subjects.length) state.subjects = d.subjects;
        }, function () {})
      ]);

      return pPool.then(function () {
        if (T.isStub) {
          applyCanvasPayload({ canvas_id: 'stub_canvas', title: 'Demo Node Canvas', nodes: [], edges: [] });
          return;
        }
        return T.api('/api/canvases').then(function (res) {
          state.canvases = (res && Array.isArray(res.canvases)) ? res.canvases : (Array.isArray(res) ? res : []);
          var targetId = state.canvasId;
          if (!targetId && state.taskId) {
            for (var i = 0; i < state.canvases.length; i++) {
              if (String(state.canvases[i].task_id) === String(state.taskId)) {
                targetId = String(state.canvases[i].canvas_id || state.canvases[i].id);
                break;
              }
            }
          }
          if (!targetId && state.canvases[0]) {
            targetId = String(state.canvases[0].canvas_id || state.canvases[0].id);
          }
          if (targetId) {
            return T.api('/api/canvases/' + encodeURIComponent(targetId)).then(function (det) {
              applyCanvasPayload((det && det.canvas) || det);
            });
          }
          return T.api('/api/canvases', {
            method: 'POST',
            body: {
              title: state.taskId ? ('Task #' + state.taskId + ' Node Canvas') : 'My Node Canvas',
              task_id: state.taskId || undefined
            }
          }).then(function (created) {
            var c = (created && created.canvas) || created;
            state.canvases.unshift(c);
            if (state.taskId && c && (c.canvas_id || c.id)) {
              var cid = c.canvas_id || c.id;
              return T.api('/api/canvases/' + encodeURIComponent(cid) + '/sync-task', {
                method: 'POST',
                body: { direction: 'task_to_canvas', task_id: state.taskId }
              }).then(function (synced) {
                applyCanvasPayload((synced && synced.canvas) || c);
              }, function () {
                applyCanvasPayload(c);
              });
            }
            applyCanvasPayload(c);
          });
        }, function (e) {
          showToast('Failed to load canvas list: ' + (e && e.message ? e.message : String(e)), 'bg-red-soft');
          applyCanvasPayload({ canvas_id: '', title: 'Local Scratch Canvas', nodes: [], edges: [] });
        });
      });
    }

    function reloadCurrentCanvas() {
      if (!state.canvasId || T.isStub) return Promise.resolve();
      return Promise.all([
        T.api('/api/studio/assets' + (state.taskId ? ('?task_id=' + encodeURIComponent(state.taskId)) : '')).then(function (d) {
          if (d && Array.isArray(d.assets)) state.studioAssets = d.assets;
        }, function () {}),
        T.api('/api/canvases/' + encodeURIComponent(state.canvasId)).then(function (det) {
          applyCanvasPayload((det && det.canvas) || det);
        }, function () {})
      ]);
    }

    // ---------------------------------------------------------------- Pointer Events: pan, drag node, wire from + port
    var dragCtx = null;

    stageEl.addEventListener('wheel', function (ev) {
      ev.preventDefault();
      var factor = ev.deltaY < 0 ? 1.1 : 0.9;
      zoomAtPoint(state.viewport.zoom * factor, ev.clientX, ev.clientY);
    }, { passive: false });

    document.addEventListener('keydown', function (ev) {
      var tag = ev.target && ev.target.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      if (ev.code === 'Space') {
        state.spaceDown = true;
        stageEl.classList.add('is-panning');
      }
    });
    document.addEventListener('keyup', function (ev) {
      if (ev.code === 'Space') {
        state.spaceDown = false;
        if (!dragCtx || dragCtx.kind !== 'pan') stageEl.classList.remove('is-panning');
      }
    });

    stageEl.addEventListener('pointerdown', function (ev) {
      var target = ev.target;
      if (!target || !target.closest) return;

      // Close spawn menu on outside click
      if (!spawnMenuEl.hidden && !spawnMenuEl.contains(target) && !target.closest('[data-cv-port-out]')) {
        closeSpawnMenu();
      }

      // 1. Output + port wire drag or quick click
      var outPort = target.closest('[data-cv-port-out]');
      if (outPort && ev.button === 0) {
        ev.preventDefault();
        ev.stopPropagation();
        var srcId = outPort.getAttribute('data-cv-port-out');
        var srcNode = findNode(srcId);
        if (!srcNode) return;
        dragCtx = {
          kind: 'wire',
          pointerId: ev.pointerId,
          captureEl: outPort,
          sourceId: srcId,
          startX: srcNode.x + NODE_W + 2,
          startY: srcNode.y + PORT_Y_OFFSET,
          startClientX: ev.clientX,
          startClientY: ev.clientY,
          moved: false,
          hoverTargetId: ''
        };
        try { outPort.setPointerCapture(ev.pointerId); } catch (_) {}
        return;
      }

      // 2. Drag node by header handle
      var handle = target.closest('[data-cv-drag-handle]');
      if (handle && ev.button === 0 && !state.spaceDown && !target.closest('button, input, select, textarea, a')) {
        var nid = handle.getAttribute('data-cv-drag-handle');
        var nObj = findNode(nid);
        var nodeEl = handle.closest('.cv-node');
        if (!nObj || !nodeEl) return;
        state.selectedNodeId = nid;
        nodesLayerEl.querySelectorAll('.cv-node').forEach(function (el) {
          el.classList.toggle('is-selected', el.getAttribute('data-cv-node-id') === nid);
        });
        dragCtx = {
          kind: 'node',
          pointerId: ev.pointerId,
          captureEl: handle,
          node: nObj,
          nodeEl: nodeEl,
          origX: nObj.x,
          origY: nObj.y,
          startClientX: ev.clientX,
          startClientY: ev.clientY,
          moved: false
        };
        handle.classList.add('dragging');
        try { handle.setPointerCapture(ev.pointerId); } catch (_) {}
        return;
      }

      // 3. Viewport pan (middle button, Space + left button, or empty canvas drag)
      var onControl = target.closest('.cv-node, .cv-float-dock, .cv-minimap, .cv-spawn-menu, .cv-edge-pill');
      if (ev.button === 1 || (ev.button === 0 && (state.spaceDown || !onControl))) {
        ev.preventDefault();
        dragCtx = {
          kind: 'pan',
          pointerId: ev.pointerId,
          captureEl: stageEl,
          origPanX: state.viewport.x,
          origPanY: state.viewport.y,
          startClientX: ev.clientX,
          startClientY: ev.clientY
        };
        stageEl.classList.add('is-panning');
        try { stageEl.setPointerCapture(ev.pointerId); } catch (_) {}
      }
    });

    stageEl.addEventListener('pointermove', function (ev) {
      if (!dragCtx || ev.pointerId !== dragCtx.pointerId) return;
      var dx = ev.clientX - dragCtx.startClientX;
      var dy = ev.clientY - dragCtx.startClientY;

      if (dragCtx.kind === 'pan') {
        state.viewport.x = dragCtx.origPanX + dx;
        state.viewport.y = dragCtx.origPanY + dy;
        applyViewportTransform();
        return;
      }

      if (dragCtx.kind === 'node') {
        if (!dragCtx.moved && Math.hypot(dx, dy) < 4) return;
        dragCtx.moved = true;
        dragCtx.node.x = Math.round(dragCtx.origX + dx / state.viewport.zoom);
        dragCtx.node.y = Math.round(dragCtx.origY + dy / state.viewport.zoom);
        dragCtx.nodeEl.style.left = dragCtx.node.x + 'px';
        dragCtx.nodeEl.style.top = dragCtx.node.y + 'px';
        renderEdges();
        renderMinimap();
        return;
      }

      if (dragCtx.kind === 'wire') {
        if (Math.hypot(dx, dy) >= 5) dragCtx.moved = true;
        var wp = screenToWorld(ev.clientX, ev.clientY);
        if (draftEdgeEl) {
          draftEdgeEl.setAttribute('d', bezierPathD(dragCtx.startX, dragCtx.startY, wp.x, wp.y));
          draftEdgeEl.hidden = false;
        }
        var hitEl = document.elementFromPoint(ev.clientX, ev.clientY);
        var inPort = hitEl && hitEl.closest ? hitEl.closest('[data-cv-port-in]') : null;
        var candNodeEl = (!inPort && hitEl && hitEl.closest) ? hitEl.closest('.cv-node') : null;
        var hoverId = inPort
          ? inPort.getAttribute('data-cv-port-in')
          : (candNodeEl ? candNodeEl.getAttribute('data-cv-node-id') : '');
        if (hoverId === dragCtx.sourceId) hoverId = '';
        dragCtx.hoverTargetId = hoverId || '';
        nodesLayerEl.querySelectorAll('.cv-port-in').forEach(function (p) {
          p.classList.toggle('is-drop-target', p.getAttribute('data-cv-port-in') === dragCtx.hoverTargetId);
        });
      }
    });

    function finishPointerInteraction(ev) {
      if (!dragCtx || (ev && ev.pointerId !== undefined && ev.pointerId !== dragCtx.pointerId)) return;
      var ctx = dragCtx;
      dragCtx = null;

      if (ctx.captureEl && ctx.pointerId !== undefined) {
        try {
          if (ctx.captureEl.hasPointerCapture(ctx.pointerId)) {
            ctx.captureEl.releasePointerCapture(ctx.pointerId);
          }
        } catch (_) {}
      }

      if (ctx.kind === 'pan') {
        if (!state.spaceDown) stageEl.classList.remove('is-panning');
        scheduleSaveCanvas(true);
        return;
      }

      if (ctx.kind === 'node') {
        ctx.captureEl.classList.remove('dragging');
        if (ctx.moved) {
          // Moving a node only debounces coordinate persistence and never triggers a rerun
          scheduleSaveCanvas(false);
        }
        return;
      }

      if (ctx.kind === 'wire') {
        if (draftEdgeEl) draftEdgeEl.hidden = true;
        nodesLayerEl.querySelectorAll('.cv-port-in').forEach(function (p) {
          p.classList.remove('is-drop-target');
        });
        if (ctx.moved && ctx.hoverTargetId) {
          connectNodes(ctx.sourceId, ctx.hoverTargetId);
          return;
        }
        var sNode = findNode(ctx.sourceId);
        if (!sNode) return;
        if (ctx.moved && ev) {
          var wp = screenToWorld(ev.clientX, ev.clientY);
          openSpawnMenu(ctx.sourceId, wp.x, wp.y - 50, ev.clientX, ev.clientY);
        } else {
          // Quick click on + port: compute default right-side spawn coords and open menu
          var spawnWX = sNode.x + 375;
          var spawnWY = sNode.y;
          var r = stageEl.getBoundingClientRect();
          var sx = r.left + state.viewport.x + (sNode.x + NODE_W + 24) * state.viewport.zoom;
          var sy = r.top + state.viewport.y + (sNode.y + 40) * state.viewport.zoom;
          openSpawnMenu(ctx.sourceId, spawnWX, spawnWY, sx, sy);
        }
      }
    }

    stageEl.addEventListener('pointerup', finishPointerInteraction);
    stageEl.addEventListener('pointercancel', finishPointerInteraction);

    // Minimap click-to-jump viewport
    $('#cv-minimap').addEventListener('click', function (ev) {
      var mm = $('#cv-minimap');
      var mr = mm.getBoundingClientRect();
      var sr = stageEl.getBoundingClientRect();
      var b = computeWorldBounds();
      var scale = Math.min(mr.width / (b.maxX - b.minX), mr.height / (b.maxY - b.minY));
      var targetWX = b.minX + (ev.clientX - mr.left) / scale;
      var targetWY = b.minY + (ev.clientY - mr.top) / scale;
      state.viewport.x = sr.width / 2 - targetWX * state.viewport.zoom;
      state.viewport.y = sr.height / 2 - targetWY * state.viewport.zoom;
      applyViewportTransform();
      scheduleSaveCanvas(true);
    });

    // ---------------------------------------------------------------- Node inner inputs & action delegation
    nodesLayerEl.addEventListener('input', function (ev) {
      var t = ev.target;
      var nodeEl = t && t.closest ? t.closest('.cv-node') : null;
      if (!nodeEl) return;
      var nObj = findNode(nodeEl.getAttribute('data-cv-node-id'));
      if (!nObj) return;

      if (t.classList.contains('cv-node-prompt')) {
        nObj.raw_prompt = t.value;
        scheduleSaveCanvas(false);
      } else if (t.classList.contains('cv-node-dialogue')) {
        nObj.dialogue_text = t.value;
        scheduleSaveCanvas(false);
      } else if (t.classList.contains('cv-node-shotid')) {
        nObj.shot_id = t.value.trim() || 'S1';
        nObj.title = 'Shot ' + nObj.shot_id;
        scheduleSaveCanvas(false);
      }
    });

    nodesLayerEl.addEventListener('change', function (ev) {
      var t = ev.target;
      var nodeEl = t && t.closest ? t.closest('.cv-node') : null;
      if (!nodeEl) return;
      var nObj = findNode(nodeEl.getAttribute('data-cv-node-id'));
      if (!nObj) return;

      if (t.classList.contains('cv-node-size')) {
        var parts = String(t.value || '1440x2560').split('x');
        nObj.width = parseInt(parts[0], 10) || 1440;
        nObj.height = parseInt(parts[1], 10) || 2560;
        renderAllNodesAndEdges();
        scheduleSaveCanvas(false);
      } else if (t.classList.contains('cv-node-encoder')) {
        nObj.encoder_profile = t.value || 'shared_heretic_nvfp4';
        scheduleSaveCanvas(false);
      } else if (t.classList.contains('cv-node-frames')) {
        nObj.frames = parseInt(t.value, 10) || 124;
        renderAllNodesAndEdges();
        scheduleSaveCanvas(false);
      }
    });

    nodesLayerEl.addEventListener('click', function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest('button') : null;
      if (!btn) return;
      var nodeEl = btn.closest('.cv-node');
      var nid = nodeEl ? nodeEl.getAttribute('data-cv-node-id') : '';
      var nObj = nid ? findNode(nid) : null;

      if (btn.hasAttribute('data-cv-del-node') && nObj) {
        state.nodes = state.nodes.filter(function (x) { return x.id !== nObj.id; });
        state.edges = state.edges.filter(function (e) { return e.source !== nObj.id && e.target !== nObj.id; });
        renderAllNodesAndEdges();
        scheduleSaveCanvas(false);
        return;
      }

      if (btn.hasAttribute('data-cv-bind-asset') && nObj) {
        openNodeAssetBindDialog(nObj.id);
        return;
      }

      if (btn.hasAttribute('data-cv-stack-step') && nObj) {
        var stack = resolveNodeStackAssets(nObj);
        if (stack.length > 1) {
          var step = parseInt(btn.getAttribute('data-cv-stack-step'), 10) || 1;
          var curIdx = 0;
          var curAid = nObj.active_asset_id || (stack[stack.length - 1].asset_id || stack[stack.length - 1].id);
          for (var i = 0; i < stack.length; i++) {
            if (String(stack[i].asset_id || stack[i].id) === String(curAid)) { curIdx = i; break; }
          }
          var nextIdx = (curIdx + step + stack.length) % stack.length;
          var picked = stack[nextIdx];
          nObj.active_asset_id = String(picked.asset_id || picked.id);
          nObj.active_asset = picked;
          renderAllNodesAndEdges();
          scheduleSaveCanvas(false);
        }
        return;
      }

      if (btn.hasAttribute('data-cv-star-cur') && nObj && global.FGStudio) {
        var stackSt = resolveNodeStackAssets(nObj);
        var aidSt = nObj.active_asset_id || (stackSt[stackSt.length - 1] && (stackSt[stackSt.length - 1].asset_id || stackSt[stackSt.length - 1].id));
        if (!aidSt) return;
        global.FGStudio.starAsset(aidSt, true).then(function () {
          showToast('Marked active stack candidate as ★ Final.', 'bg-green-soft');
          reloadCurrentCanvas();
        }, function (e) {
          showToast('Failed to mark final: ' + (e.message || String(e)), 'bg-red-soft');
        });
        return;
      }

      if (btn.hasAttribute('data-cv-sync-newer') && nObj && nObj.newer_asset_id) {
        nObj.active_asset_id = nObj.newer_asset_id;
        nObj.asset_id = nObj.newer_asset_id;
        nObj.has_newer_version = false;
        renderAllNodesAndEdges();
        saveCanvasNow().then(function () { reloadCurrentCanvas(); });
        return;
      }

      if (btn.hasAttribute('data-cv-split-node') && nObj) {
        var gridMode = btn.getAttribute('data-grid') || '2x2';
        if (!state.canvasId) return;
        btn.disabled = true;
        saveCanvasNow().then(function () {
          return T.api('/api/canvases/' + encodeURIComponent(state.canvasId) + '/split-node', {
            method: 'POST',
            body: {
              node_id: nObj.id,
              grid: gridMode,
              asset_id: nObj.active_asset_id || nObj.asset_id || undefined
            }
          });
        }).then(function (res) {
          if (res && res.canvas) {
            applyCanvasPayload(res.canvas);
          } else {
            reloadCurrentCanvas();
          }
          var cnt = (res && Array.isArray(res.created_nodes)) ? res.created_nodes.length : (gridMode === '3x3' ? 9 : 4);
          showToast('0-CCU grid split complete. Spawned and wired ' + cnt + ' image nodes to the right.', 'bg-green-soft');
        }, function (e) {
          btn.disabled = false;
          showToast('Grid split failed: ' + (e && e.message ? e.message : String(e)), 'bg-red-soft');
        });
        return;
      }

      if (btn.hasAttribute('data-cv-open-drawer') && nObj && global.FGStudio) {
        var stackDr = resolveNodeStackAssets(nObj);
        var curAidDr = nObj.active_asset_id || nObj.asset_id || (stackDr[0] && (stackDr[0].asset_id || stackDr[0].id)) || '';
        global.FGStudio.openDrawer({
          taskId: state.taskId || 'studio_workspace',
          canvasId: state.canvasId,
          canvasNodeId: nObj.id,
          initialPrompt: nObj.raw_prompt || '',
          initialAssetId: curAidDr,
          useInitialAsRef: !!curAidDr,
          applyLabel: 'Apply to Canvas Node',
          onApplyAsset: function (asset) {
            var aid = String(asset.asset_id || asset.id);
            if (!Array.isArray(nObj.stack_asset_ids)) nObj.stack_asset_ids = [];
            if (nObj.stack_asset_ids.indexOf(aid) < 0) nObj.stack_asset_ids.push(aid);
            nObj.active_asset_id = aid;
            nObj.active_asset = asset;
            nObj.asset_id = aid;
            saveCanvasNow().then(function () { reloadCurrentCanvas(); });
          },
          onAssetsChanged: function () { reloadCurrentCanvas(); }
        });
        return;
      }

      if (btn.hasAttribute('data-cv-run-node') && nObj) {
        openBatchApproveDialog([nObj.id], false);
        return;
      }

      if (btn.hasAttribute('data-cv-extract') && nObj) {
        var pos = btn.getAttribute('data-pos') || 'first';
        var vidEl = nodeEl.querySelector('video');
        var ts = (pos === 'timestamp' && vidEl && !isNaN(vidEl.currentTime)) ? Number(vidEl.currentTime) : 0;
        btn.disabled = true;
        T.api('/api/studio/extract-frame', {
          method: 'POST',
          body: {
            task_id: state.taskId || 'studio_workspace',
            shot_id: nObj.shot_id || undefined,
            position: pos,
            timestamp_sec: ts,
            target_task_id: state.taskId || 'studio_workspace'
          }
        }).then(function (res) {
          btn.disabled = false;
          var newAst = res && res.asset;
          if (newAst && (newAst.asset_id || newAst.id)) {
            state.studioAssets.unshift(newAst);
            var spawned = createNodeOnCanvas('asset', nObj.x + 365, nObj.y, {
              title: (nObj.shot_id || 'Video') + ' Frame',
              asset_id: newAst.asset_id || newAst.id,
              active_asset_id: newAst.asset_id || newAst.id,
              active_asset: newAst
            });
            connectNodes(nObj.id, spawned.id, 'first_frame');
            showToast('0-CCU extracted frame spawned on the right — ready to wire into the next shot.', 'bg-green-soft');
          }
        }, function (e) {
          btn.disabled = false;
          showToast('Frame extraction failed: ' + (e && e.message ? e.message : String(e)), 'bg-red-soft');
        });
        return;
      }

      if (btn.hasAttribute('data-cv-goto-qc')) {
        syncCanvasToTaskAndGo('run');
      }
    });

    // Disconnect edges
    edgeBadgesEl.addEventListener('click', function (ev) {
      var pill = ev.target && ev.target.closest ? ev.target.closest('[data-cv-del-edge]') : null;
      if (!pill) return;
      var eid = pill.getAttribute('data-cv-del-edge');
      state.edges = state.edges.filter(function (e) { return String(e.id) !== String(eid); });
      renderAllNodesAndEdges();
      scheduleSaveCanvas(false);
    });
    edgesGroupEl.addEventListener('dblclick', function (ev) {
      var g = ev.target && ev.target.closest ? ev.target.closest('[data-cv-edge-id]') : null;
      if (!g) return;
      var eid = g.getAttribute('data-cv-edge-id');
      state.edges = state.edges.filter(function (e) { return String(e.id) !== String(eid); });
      renderAllNodesAndEdges();
      scheduleSaveCanvas(false);
    });

    // Spawn menu actions
    $('#cv-spawn-close').addEventListener('click', closeSpawnMenu);
    spawnMenuEl.addEventListener('click', function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest('[data-cv-spawn]') : null;
      if (!btn || !state.spawnCtx) return;
      var targetType = btn.getAttribute('data-cv-spawn');
      var ctx = state.spawnCtx;
      closeSpawnMenu();
      if (targetType === 'delivery') {
        var existingDel = null;
        for (var i = 0; i < state.nodes.length; i++) {
          if (state.nodes[i].type === 'delivery') { existingDel = state.nodes[i]; break; }
        }
        var delNode = existingDel || createNodeOnCanvas('delivery', ctx.worldX, ctx.worldY);
        connectNodes(ctx.sourceId, delNode.id, 'delivery');
        return;
      }
      var newNode = createNodeOnCanvas(targetType, ctx.worldX, ctx.worldY);
      connectNodes(ctx.sourceId, newNode.id);
    });

    // ---------------------------------------------------------------- Bind subject/asset dialog
    function openNodeAssetBindDialog(nodeId) {
      state.assetBindNodeId = nodeId;
      var dlg = $('#cv-node-asset-dialog');
      var subBox = $('#cv-na-subjects');
      var astBox = $('#cv-na-assets');
      if (!dlg || !subBox || !astBox) return;

      var seedBtn = $('#cv-na-seed-demo');
      if (seedBtn) {
        var hasNova = (state.subjects || []).some(function (s) { return s && (s.short_name === 'Nova' || s.at_tag === '@Nova'); });
        seedBtn.textContent = hasNova ? 'Verify @Nova Anchors' : 'Seed @Nova Subject';
      }

      subBox.innerHTML = state.subjects.length ? state.subjects.map(function (s) {
        var tag = s.at_tag || ('@' + s.short_name);
        return '<button type="button" class="sd-subject-card" data-cv-pick-subj="' + esc(s.subject_id) + '">' +
          '<span class="strong">' + esc(tag) + '</span>' +
          '<span class="small sub">Bind as global subject node</span>' +
        '</button>';
      }).join('') : '<span class="small sub">No global subjects yet. Click "Seed @Nova Subject" above.</span>';

      var groups = global.FGStudio ? global.FGStudio.buildVersionGroups(state.studioAssets) : [];
      var heads = groups.length ? groups.map(function (g) { return g.head; }) : state.studioAssets;
      astBox.innerHTML = heads.length ? heads.map(function (a) {
        var aid = String(a.asset_id || a.id || '');
        var u = global.FGStudio ? global.FGStudio.assetThumbUrl(a) : (a.thumb_url || '');
        var nm = a.short_alias || a.filename || aid;
        return '<button type="button" class="picker-card" data-cv-pick-ast="' + esc(aid) + '">' +
          '<div class="picker-card-thumb">' + (u ? '<img src="' + esc(u) + '" alt="">' : esc(nm)) + '</div>' +
          '<span class="small strong path-text">' + esc(nm) + '</span>' +
        '</button>';
      }).join('') : '<div class="empty">No image assets yet. Click "Upload Local Image" above.</div>';

      if (!dlg.open) dlg.showModal();
    }

    var naDlg = $('#cv-node-asset-dialog');
    if (naDlg) {
      $('#cv-na-close').addEventListener('click', function () { naDlg.close(); });
      $('#cv-na-seed-demo').addEventListener('click', function () {
        T.api('/api/studio/subjects/seed-demo', { method: 'POST', body: {} }).then(function (res) {
          return T.api('/api/studio/subjects').then(function (d) {
            state.subjects = (d && Array.isArray(d.subjects)) ? d.subjects : [];
            openNodeAssetBindDialog(state.assetBindNodeId);
            showToast('Global subject @Nova is ready.', 'bg-green-soft');
            return res;
          });
        }, function (e) {
          showToast('Failed to seed @Nova: ' + (e.message || String(e)), 'bg-red-soft');
        });
      });
      $('#cv-na-upload-inp').addEventListener('change', function (ev) {
        var f = ev.target.files && ev.target.files[0];
        ev.target.value = '';
        if (!f) return;
        var fd = new FormData();
        fd.append('file', f);
        fd.append('task_id', state.taskId || 'studio_workspace');
        fd.append('category', 'portrait');
        fetch('/api/studio/assets/upload', {
          method: 'POST',
          headers: { 'Accept': 'application/json', 'X-Colab-Panel': '1' },
          body: fd
        }).then(function (r) { return r.json(); }).then(function (parsed) {
          var ast = (parsed && parsed.asset) || parsed;
          if (ast && (ast.asset_id || ast.id)) {
            state.studioAssets.unshift(ast);
            var targetN = findNode(state.assetBindNodeId);
            if (targetN) {
              targetN.type = 'asset';
              targetN.asset_id = String(ast.asset_id || ast.id);
              targetN.active_asset_id = targetN.asset_id;
              targetN.active_asset = ast;
              targetN.title = ast.short_alias || ast.filename || 'Local Asset';
              renderAllNodesAndEdges();
              scheduleSaveCanvas(false);
            }
            naDlg.close();
          }
        }, function (e) {
          showToast('Upload failed: ' + (e.message || String(e)), 'bg-red-soft');
        });
      });
      naDlg.addEventListener('click', function (ev) {
        var sb = ev.target && ev.target.closest ? ev.target.closest('[data-cv-pick-subj]') : null;
        var nObj = findNode(state.assetBindNodeId);
        if (sb && nObj) {
          var sub = findSubjectObj(sb.getAttribute('data-cv-pick-subj'));
          if (sub) {
            nObj.type = 'subject';
            nObj.subject_id = sub.subject_id;
            nObj.subject = sub;
            nObj.title = (sub.at_tag || ('@' + sub.short_name)) + ' Subject Pack';
            renderAllNodesAndEdges();
            scheduleSaveCanvas(false);
          }
          naDlg.close();
          return;
        }
        var ab = ev.target && ev.target.closest ? ev.target.closest('[data-cv-pick-ast]') : null;
        if (ab && nObj) {
          var ast = findAssetObj(ab.getAttribute('data-cv-pick-ast'));
          if (ast) {
            nObj.type = 'asset';
            nObj.subject_id = undefined;
            nObj.subject = undefined;
            nObj.asset_id = String(ast.asset_id || ast.id);
            nObj.active_asset_id = nObj.asset_id;
            nObj.active_asset = ast;
            nObj.title = ast.short_alias || ast.filename || 'Asset Node';
            renderAllNodesAndEdges();
            scheduleSaveCanvas(false);
          }
          naDlg.close();
        }
      });
    }

    // ---------------------------------------------------------------- Bidirectional task sync & Budget Approval Gate
    function syncCanvasToTaskAndGo(targetMode) {
      if (!state.canvasId) return;
      saveCanvasNow().then(function () {
        if (T.isStub) {
          global.location.href = T.taskUrl(state.taskId || '1', targetMode || 'edit');
          return;
        }
        return T.api('/api/canvases/' + encodeURIComponent(state.canvasId) + '/sync-task', {
          method: 'POST',
          body: {
            direction: 'canvas_to_task',
            task_id: state.taskId || undefined
          }
        }).then(function (res) {
          var tid = (res && res.task_id) || (res && res.canvas && res.canvas.task_id) || state.taskId;
          if (tid) {
            state.taskId = String(tid);
            global.location.href = T.taskUrl(tid, targetMode || 'edit');
          } else {
            global.location.href = '/tasks';
          }
        });
      }).catch(function (e) {
        showToast('Failed to sync back to Shot List: ' + (e && e.message ? e.message : String(e)), 'bg-red-soft');
      });
    }

    function collectUpstreamRefAssetIds(nodeId) {
      var ids = [];
      incomingEdges(nodeId).forEach(function (e) {
        var up = findNode(e.source);
        if (!up) return;
        if (up.type === 'subject') {
          var sub = up.subject || findSubjectObj(up.subject_id);
          if (sub && Array.isArray(sub.anchor_asset_ids)) {
            sub.anchor_asset_ids.slice(0, 2).forEach(function (id) { if (id && ids.indexOf(id) < 0) ids.push(id); });
          }
        } else {
          var aid = up.active_asset_id || up.asset_id;
          if (aid && ids.indexOf(aid) < 0) ids.push(aid);
        }
      });
      return ids.slice(0, 3);
    }

    function openBatchApproveDialog(specificNodeIds, isWholeCanvas) {
      var dlg = $('#cv-batch-dialog');
      if (!dlg) return;
      var imgNodes = [];
      if (Array.isArray(specificNodeIds) && specificNodeIds.length) {
        imgNodes = specificNodeIds.map(findNode).filter(function (n) { return n && n.type === 'h3_image'; });
      } else {
        imgNodes = state.nodes.filter(function (n) {
          return n.type === 'h3_image' && (!n.active_asset_id && (!n.stack_asset_ids || !n.stack_asset_ids.length));
        });
        if (!imgNodes.length) {
          imgNodes = state.nodes.filter(function (n) { return n.type === 'h3_image'; });
        }
      }
      var vidNodes = isWholeCanvas ? state.nodes.filter(function (n) { return n.type === 'h3_video'; }) : [];

      if (!imgNodes.length && !vidNodes.length) {
        showToast('No pending Image Gen or Video Gen nodes on this canvas.', 'bg-yellow-soft');
        return;
      }

      state.batchTargetNodeIds = imgNodes.map(function (n) { return n.id; });
      state.runTaskAfterImages = isWholeCanvas && !imgNodes.length && vidNodes.length > 0;

      // Budget Approval Gate rule: always reset CCU cap input to empty on open
      if ($('#cv-ccu-cap')) $('#cv-ccu-cap').value = '';
      if ($('#cv-over30-chk')) $('#cv-over30-chk').checked = false;
      if ($('#cv-over30-box')) $('#cv-over30-box').hidden = true;
      if ($('#cv-bd-err')) $('#cv-bd-err').hidden = true;

      var estMin = Math.round((2.5 + imgNodes.length * 1.1) * 10) / 10;
      var estCcu = Math.round((estMin / 60 * 10.05) * 100) / 100;
      T.setHTML('#cv-bd-summary',
        '<div class="kv"><span>Stage 1 · Image Gen Nodes</span><strong class="num">' + esc(imgNodes.length) + '</strong></div>' +
        (isWholeCanvas && vidNodes.length
          ? '<div class="kv"><span>Stage 2 · Downstream Video Shots</span><span>' + esc(vidNodes.length) + ' shots (sync to task after finalizing images)</span></div>'
          : '') +
        '<div class="kv"><span>Estimated Time &amp; Spend</span><strong class="num">~' + esc(T.num(estMin, 1)) + T.estTag() + ' min · ~' + esc(T.num(estCcu, 2)) + T.estTag() + ' CCU</strong></div>');

      if (!dlg.open) dlg.showModal();
    }

    var bdDlg = $('#cv-batch-dialog');
    if (bdDlg) {
      $('#cv-bd-cancel').addEventListener('click', function () { bdDlg.close(); });
      $('#cv-ccu-cap').addEventListener('input', function () {
        var v = parseFloat($('#cv-ccu-cap').value);
        var over = !isNaN(v) && v > 30;
        $('#cv-over30-box').hidden = !over;
        if (!over) $('#cv-over30-chk').checked = false;
      });
      bdDlg.addEventListener('click', function (ev) {
        var cb = ev.target && ev.target.closest ? ev.target.closest('[data-cv-cap]') : null;
        if (cb) {
          $('#cv-ccu-cap').value = cb.getAttribute('data-cv-cap');
          $('#cv-ccu-cap').dispatchEvent(new Event('input'));
        }
      });
      $('#cv-batch-form').addEventListener('submit', function (ev) {
        ev.preventDefault();
        var errEl = $('#cv-bd-err');
        errEl.hidden = true;
        var raw = String($('#cv-ccu-cap').value || '').trim();
        var cap = Number(raw);
        if (!raw || isNaN(cap) || cap <= 0) {
          errEl.textContent = 'Enter a CCU cap greater than 0.';
          errEl.hidden = false;
          return;
        }
        var over30 = cap > 30;
        var c30 = !!$('#cv-over30-chk').checked;
        if (over30 && !c30) {
          errEl.textContent = 'CCU cap exceeds 30. Check the confirmation box to proceed.';
          errEl.hidden = false;
          return;
        }

        var targets = state.batchTargetNodeIds.map(findNode).filter(Boolean);
        if (!targets.length) {
          bdDlg.close();
          syncCanvasToTaskAndGo('edit');
          return;
        }

        var subBtn = $('#cv-bd-submit');
        subBtn.disabled = true;
        saveCanvasNow().then(function () {
          var firstNode = targets[0];
          var items = targets.map(function (nd, idx) {
            return {
              item_id: nd.id || ('item_' + (idx + 1)),
              canvas_node_id: nd.id,
              raw_prompt: nd.raw_prompt || nd.title || 'Candid natural portrait',
              at_refs: nd.at_refs || [],
              ref_asset_ids: collectUpstreamRefAssetIds(nd.id),
              width: nd.width || 1440,
              height: nd.height || 2560,
              seeds: [20261118 + idx]
            };
          });
          return T.api('/api/studio/batches', {
            method: 'POST',
            body: {
              title: state.title + ' · Image Gen (' + items.length + ')',
              task_id: state.taskId || 'studio_workspace',
              canvas_id: state.canvasId || undefined,
              canvas_node_id: targets.length === 1 ? firstNode.id : undefined,
              encoder_profile: firstNode.encoder_profile || 'shared_heretic_nvfp4',
              items: items
            }
          });
        }).then(function (cRes) {
          var batch = (cRes && cRes.batch) || cRes;
          var bid = batch && (batch.batch_id || batch.id);
          return T.api('/api/studio/batches/' + encodeURIComponent(bid) + '/approve', {
            method: 'POST',
            body: { ccu_cap: cap, confirmed_over_30: c30 }
          }).then(function () {
            return T.api('/api/studio/batches/' + encodeURIComponent(bid) + '/run', {
              method: 'POST',
              body: { reuse_session: true }
            });
          });
        }).then(function () {
          subBtn.disabled = false;
          bdDlg.close();
          showToast('Canvas Image Gen batch approved and started. Outputs will stack inside each node.', 'bg-green-soft');
          reloadCurrentCanvas();
        }).catch(function (e) {
          subBtn.disabled = false;
          errEl.textContent = 'Batch submission failed: ' + (e && e.message ? e.message : String(e));
          errEl.hidden = false;
        });
      });
    }

    // ---------------------------------------------------------------- Topbar & dock bindings
    $('#cv-btn-immersive').addEventListener('click', function () {
      var sh = $('#cv-shell');
      sh.classList.toggle('is-immersive');
      setTimeout(renderMinimap, 60);
    });

    $('#cv-canvas-select').addEventListener('change', function (ev) {
      var nextCid = ev.target.value;
      if (!nextCid || nextCid === state.canvasId) return;
      state.canvasId = nextCid;
      T.api('/api/canvases/' + encodeURIComponent(nextCid)).then(function (det) {
        applyCanvasPayload((det && det.canvas) || det);
      });
    });

    $('#cv-btn-new-canvas').addEventListener('click', function () {
      if (T.isStub) return;
      T.api('/api/canvases', {
        method: 'POST',
        body: { title: 'Node Canvas ' + (state.canvases.length + 1) }
      }).then(function (res) {
        var c = (res && res.canvas) || res;
        state.canvases.unshift(c);
        state.nodes = [];
        applyCanvasPayload(c);
      });
    });

    $('#cv-title-input').addEventListener('input', function (ev) {
      state.title = ev.target.value || 'Untitled Canvas';
      scheduleSaveCanvas(false);
    });

    $('#cv-btn-power-on').addEventListener('click', function () {
      if (P) P.openPowerDialog('G4');
    });
    $('#cv-btn-stop-machine').addEventListener('click', function () {
      if (primaryStopSession && P) P.triggerStopSession(primaryStopSession, $('#cv-btn-stop-machine'));
    });

    $('#cv-btn-open-drawer').addEventListener('click', function () {
      if (global.FGStudio) {
        global.FGStudio.openDrawer({
          taskId: state.taskId || 'studio_workspace',
          canvasId: state.canvasId,
          onAssetsChanged: function () { reloadCurrentCanvas(); }
        });
      }
    });

    $('#cv-btn-pull-task').addEventListener('click', function () {
      if (!state.canvasId || !state.taskId) {
        showToast('This is a standalone canvas. Click "Back to Shot List" to link or create a task.', 'bg-yellow-soft');
        return;
      }
      T.api('/api/canvases/' + encodeURIComponent(state.canvasId) + '/sync-task', {
        method: 'POST',
        body: { direction: 'task_to_canvas', task_id: state.taskId }
      }).then(function (res) {
        if (res && res.canvas) applyCanvasPayload(res.canvas);
        showToast('Canvas nodes synced from task shot configuration.', 'bg-green-soft');
      }, function (e) {
        showToast('Failed to pull from task: ' + (e.message || String(e)), 'bg-red-soft');
      });
    });

    $('#cv-btn-back-task').addEventListener('click', function () {
      syncCanvasToTaskAndGo('edit');
    });

    $('#cv-btn-batch-run').addEventListener('click', function () {
      openBatchApproveDialog([], true);
    });

    // Bottom-left quick dock
    document.querySelectorAll('[data-cv-add-node]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var tp = btn.getAttribute('data-cv-add-node');
        var sr = stageEl.getBoundingClientRect();
        var centerW = screenToWorld(sr.left + sr.width * 0.42 + (Math.random() * 40 - 20), sr.top + sr.height * 0.32 + (Math.random() * 40 - 20));
        createNodeOnCanvas(tp, centerW.x, centerW.y);
        renderAllNodesAndEdges();
        scheduleSaveCanvas(false);
      });
    });

    $('#cv-zoom-in').addEventListener('click', function () { zoomAtPoint(state.viewport.zoom * 1.2); });
    $('#cv-zoom-out').addEventListener('click', function () { zoomAtPoint(state.viewport.zoom / 1.2); });
    $('#cv-zoom-reset').addEventListener('click', function () { zoomAtPoint(1.0); });
    $('#cv-btn-fit').addEventListener('click', fitView);
    $('#cv-btn-autolayout').addEventListener('click', autoLayout);

    // Boot load & SSE subscription
    loadMachineStatus();
    loadStudioPoolAndCanvases();

    T.subscribe(function (p) {
      if (p.power && P) P.applyPowerPayload(p.power);
      if (p.usage) { state.usage = p.usage; renderSafetyStrip(); }
      if (p.sessions) { state.sessions = p.sessions; renderSafetyStrip(); }
      if (p.studio) {
        reloadCurrentCanvas();
      }
    });
  }

  global.FGCanvas = {
    initCanvasPage: initCanvasPage
  };
})(window);
