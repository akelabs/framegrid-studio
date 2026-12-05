/* =========================================================================
   FrameGrid Studio · Shared Frontend Utilities (Vanilla JS, Zero Build)
   Provides: fetch wrapper (auto-injects X-Colab-Panel: 1 on non-GET/HEAD),
             SSE subscription (exponential backoff reconnect), numeric/time/
             countdown formatters, EST badge, session ownership helpers,
             runtime panel renderer, Cloud Storage dialogs, and stub mode (?stub=1).
   Rules: zero hardcoded color literals (CSS classes only); escape all dynamic
          interpolations with esc().
   ========================================================================= */
(function (global) {
  'use strict';

  // ---------------------------------------------------------------- Dev Stub Switch
  // ?stub=1        loads dev/<name>.json
  // ?stub=<var>    tries dev/<name>.<var>.json first, then falls back to dev/<name>.json
  // Local dev helper only; without ?stub, all requests hit the live backend API.
  var params = new URLSearchParams(location.search);
  var STUB = params.get('stub');
  var isStub = STUB !== null && STUB !== '0';
  var stubVariant = isStub && STUB !== '1' ? STUB : null;

  // API path -> stub fixture filename
  var STUB_MAP = {
    '/api/health': 'health',
    '/api/env': 'env',
    '/api/usage': 'usage',
    '/api/usage/refresh': 'usage_refresh',
    '/api/sessions': 'sessions',
    '/api/sessions/history': 'sessions_history',
    '/api/ledger': 'ledger',
    '/api/timeline': 'timeline',
    '/api/power/state': 'power_state',
    '/api/power/preflight': 'power_preflight',
    '/api/power/on': 'power_on',
    '/api/power/stop': 'power_stop',
    '/api/sessions/orphan/unassign': 'orphan_unassign',
    '/api/tasks': 'tasks',
    '/api/tasks/templates': 'tasks_templates',
    '/api/tasks/reorder': 'tasks_reorder',
    '/api/tasks/estimate-preview': 'estimate_preview',
    '/api/review/overview': 'review_overview',
    '/api/assets': 'assets'
  };

  // Registered stub variants under dev/
  var STUB_VARIANTS = {
    on: ['usage', 'sessions', 'power_state'],
    err: ['env', 'usage_refresh', 'ledger', 'sessions']
  };

  function stubUrl(name, variant) {
    return '/static/dev/' + name + (variant ? '.' + variant : '') + '.json';
  }

  function resolveStubName(clean) {
    if (STUB_MAP[clean]) return STUB_MAP[clean];
    if (/^\/api\/sessions\/[^/]+\/stop$/.test(clean)) return 'power_stop';
    if (/^\/api\/tasks\/[^/]+$/.test(clean)) return 'task_detail';
    if (/^\/api\/tasks\/[^/]+\/config$/.test(clean)) return 'task_detail';
    if (/^\/api\/tasks\/[^/]+\/self-check$/.test(clean)) return 'task_self_check';
    if (/^\/api\/tasks\/[^/]+\/approve$/.test(clean)) return 'task_approve';
    if (/^\/api\/tasks\/[^/]+\/revoke-approval$/.test(clean)) return 'task_revoke';
    if (/^\/api\/tasks\/[^/]+\/(run|pause-after-shot|abort)$/.test(clean)) return 'task_run';
    if (/^\/api\/tasks\/[^/]+\/resume-remaining$/.test(clean)) return 'task_detail';
    if (/^\/api\/tasks\/[^/]+\/qc$/.test(clean)) return 'task_qc';
    if (/^\/api\/tasks\/[^/]+\/deliver$/.test(clean)) return 'task_qc';
    if (/^\/api\/tasks\/[^/]+\/shots\/[^/]+\/(checks|finalize|reroll)$/.test(clean)) return 'task_qc';
    return null;
  }

  async function stubFetch(path) {
    var clean = path.split('?')[0];
    var name = resolveStubName(clean);
    if (!name) throw new Error('No stub fixture registered for ' + clean);
    var res = null;
    if (stubVariant && (STUB_VARIANTS[stubVariant] || []).indexOf(name) >= 0) {
      res = await fetch(stubUrl(name, stubVariant), { cache: 'no-store' });
      if (!res.ok) res = null;
    }
    if (!res) res = await fetch(stubUrl(name, null), { cache: 'no-store' });
    if (!res.ok) throw new Error('Stub fixture load failed: HTTP ' + res.status + ' ' + clean);
    var data = await res.json();
    if (data && typeof data === 'object' && data.error) {
      var e = new Error(String(data.error));
      e.status = 502; e.body = data;
      throw e;
    }
    return data;
  }

  // ---------------------------------------------------------------- Fetch Wrapper
  // Injects X-Colab-Panel: 1 CSRF guard header on all non-GET/HEAD requests.
  // Returns parsed JSON; throws Error containing raw backend error or HTTP status.
  async function api(path, opts) {
    opts = opts || {};
    var method = String(opts.method || 'GET').toUpperCase();
    if (isStub) {
      if (method !== 'GET' && method !== 'HEAD') await sleep(650);
      return stubFetch(path);
    }
    var headers = { 'Accept': 'application/json' };
    if (method !== 'GET' && method !== 'HEAD') {
      headers['X-Colab-Panel'] = '1';
    }
    if (opts.headers) {
      Object.keys(opts.headers).forEach(function (k) { headers[k] = opts.headers[k]; });
    }
    var init = { method: method, headers: headers, cache: 'no-store' };
    if (opts.body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    var res;
    try {
      res = await fetch(path, init);
    } catch (netErr) {
      var ne = new Error('Cannot reach backend server (' + (netErr && netErr.message ? netErr.message : 'network error') + ')');
      ne.status = 0;
      throw ne;
    }
    var text = await res.text();
    var data = null;
    try { data = text ? JSON.parse(text) : null; } catch (_) { data = null; }
    if (!res.ok || (data && typeof data === 'object' && !Array.isArray(data) && 'error' in data && data.error)) {
      var msg;
      if (data && data.error) {
        msg = typeof data.error === 'string'
          ? data.error
          : (data.error.message || JSON.stringify(data.error));
      } else if (data && data.detail) {
        msg = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
      } else {
        msg = 'HTTP ' + res.status + ' ' + res.statusText + (text ? ': ' + text.slice(0, 500) : '');
      }
      var err = new Error(msg);
      err.status = res.status; err.body = data;
      throw err;
    }
    return data;
  }

  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

  // ---------------------------------------------------------------- Connection Bar
  function connBar() {
    var el = document.getElementById('conn-bar');
    if (!el) {
      el = document.createElement('div');
      el.id = 'conn-bar';
      el.className = 'conn-bar';
      el.setAttribute('role', 'status');
      el.hidden = true;
      document.body.insertBefore(el, document.body.firstChild);
    }
    return el;
  }
  function showConn(text, cls) {
    var el = connBar();
    el.className = 'conn-bar ' + (cls || 'bg-red');
    el.textContent = text;
    el.hidden = false;
  }
  function hideConn() { connBar().hidden = true; }

  // ---------------------------------------------------------------- SSE Subscription
  // onStatus(payload): payload = { sessions, usage, power }
  // Exponential backoff reconnect (1s -> 2s -> 4s ... max 15s) with top banner.
  function subscribe(onStatus, onConn) {
    if (isStub) {
      showConn('Dev Stub Mode (?stub=' + STUB + ') · Backend offline, SSE paused', 'bg-pink');
      return { close: function () {} };
    }
    if (!('EventSource' in global)) {
      showConn('This browser does not support EventSource live updates; please refresh manually.', 'bg-red');
      return { close: function () {} };
    }
    var es = null, timer = null, delay = 1000, closed = false, lostAt = null;
    function open() {
      if (closed) return;
      es = new EventSource('/api/stream');
      es.addEventListener('open', function () {
        delay = 1000; lostAt = null; hideConn();
        if (onConn) onConn(true);
      });
      es.addEventListener('status', function (ev) {
        var data;
        try { data = JSON.parse(ev.data); } catch (e) {
          console.warn('SSE payload parse failed', e); return;
        }
        onStatus(data);
      });
      es.addEventListener('error', function () {
        if (closed) return;
        es.close();
        if (!lostAt) lostAt = new Date();
        var sec = Math.round(delay / 1000);
        showConn('Connection lost · Reconnecting in ' + sec + 's (dropped at ' + clock(lostAt.toISOString()) + ')', 'bg-red');
        if (onConn) onConn(false);
        timer = setTimeout(open, delay);
        delay = Math.min(delay * 2, 15000);
      });
    }
    open();
    return { close: function () { closed = true; clearTimeout(timer); if (es) es.close(); } };
  }

  // ---------------------------------------------------------------- Formatters
  var DASH = '—';

  // Thousands separator + fixed decimals (default 2). null/undefined/NaN -> "—"
  function num(v, digits) {
    if (v === null || v === undefined || v === '' || isNaN(Number(v))) return DASH;
    var d = digits === undefined ? 2 : digits;
    return Number(v).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  }
  function int(v) { return num(v, 0); }

  function esc(s) {
    if (s === null || s === undefined) return '';
    return String(s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function toDate(iso) {
    if (!iso) return null;
    var d = new Date(iso);
    return isNaN(d.getTime()) ? null : d;
  }
  function pad(n) { return (n < 10 ? '0' : '') + n; }

  // "14:32" today, or "11-10 14:32" on other dates
  function clock(iso) {
    var d = toDate(iso); if (!d) return DASH;
    var now = new Date();
    var hm = pad(d.getHours()) + ':' + pad(d.getMinutes());
    if (d.toDateString() === now.toDateString()) return hm;
    return pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + hm;
  }
  // Exact seconds: "14:32:05" today, or "11-10 14:32:05"
  function hms(iso) {
    var d = toDate(iso); if (!d) return DASH;
    var now = new Date();
    var t = pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
    if (d.toDateString() === now.toDateString()) return t;
    return pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + t;
  }
  // Full timestamp "2026-11-12 14:32:05"
  function fullTime(iso) {
    var d = toDate(iso); if (!d) return DASH;
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' +
      pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
  }

  // Relative time: "Just now", "3m ago", "2h ago", "3d ago" (+ optional suffix label)
  function relTime(iso, suffix) {
    var d = toDate(iso);
    var sf = suffix ? String(suffix).trim() : '';
    if (!d) return sf ? ('No ' + sf + ' record') : 'No record';
    var s = Math.round((Date.now() - d.getTime()) / 1000);
    var tail = sf ? (' · ' + sf) : '';
    if (s < -60) return clock(iso) + tail;
    if (s < 45) return 'Just now' + tail;
    if (s < 3600) return Math.max(1, Math.round(s / 60)) + 'm ago' + tail;
    if (s < 86400) return Math.floor(s / 3600) + 'h ago' + tail;
    return Math.floor(s / 86400) + 'd ago' + tail;
  }

  // Uptime duration: "23m", "1h 05m"
  function since(iso) {
    var d = toDate(iso); if (!d) return DASH;
    var m = Math.max(0, Math.floor((Date.now() - d.getTime()) / 60000));
    if (m < 60) return m + 'm';
    return Math.floor(m / 60) + 'h ' + pad(m % 60) + 'm';
  }

  // Live remaining seconds: prefer ISO deadline, fallback to snapshot remaining seconds
  function calcRemainingSec(targetIso, fallbackSec, receivedAtMs) {
    var d = toDate(targetIso);
    if (d) {
      return Math.max(0, Math.ceil((d.getTime() - Date.now()) / 1000));
    }
    if (fallbackSec !== null && fallbackSec !== undefined && !isNaN(Number(fallbackSec))) {
      var elapsed = receivedAtMs ? Math.max(0, Math.floor((Date.now() - receivedAtMs) / 1000)) : 0;
      return Math.max(0, Math.round(Number(fallbackSec)) - elapsed);
    }
    return null;
  }

  // Remaining seconds formatted for display: "42s", "28m 15s", "1h 05m 10s"
  function countdownText(sec) {
    if (sec === null || sec === undefined || isNaN(Number(sec))) return DASH;
    var s = Math.max(0, Math.floor(Number(sec)));
    if (s <= 0) return '0s (imminent)';
    if (s < 60) return s + 's';
    if (s < 3600) return Math.floor(s / 60) + 'm ' + pad(s % 60) + 's';
    return Math.floor(s / 3600) + 'h ' + pad(Math.floor((s % 3600) / 60)) + 'm ' + pad(s % 60) + 's';
  }

  // ---------------------------------------------------------------- EST Badge
  var EST_HTML = '<span class="est" title="Estimated value, not measured from live usage">EST</span>';
  function estTag() { return EST_HTML; }
  // Number + optional EST badge; returns HTML
  function numEst(v, isEstimate, digits) {
    var s = esc(num(v, digits));
    if (s === DASH) return s;
    return s + (isEstimate ? EST_HTML : '');
  }

  // ---------------------------------------------------------------- DOM Helpers
  function $(sel, root) { return (root || document).querySelector(sel); }
  function setHTML(sel, html) { var el = typeof sel === 'string' ? $(sel) : sel; if (el) el.innerHTML = html; }
  function setText(sel, text) { var el = typeof sel === 'string' ? $(sel) : sel; if (el) el.textContent = text; }

  // ---------------------------------------------------------------- Runtime Info
  // env = /api/env; health = /api/health (nullable)
  function envHTML(env, health, err) {
    if (err) {
      return '<span class="lab">Runtime</span>' +
        '<span class="strong">Failed to load /api/env</span>' +
        '<span class="mono flat bg-red-soft">' + esc(err.message || String(err)) + '</span>';
    }
    if (!env) return '<span class="lab">Runtime</span><span>Loading...</span>';
    var c = env.colab || {};
    var colabLine = c.available
      ? '<span>GPU CLI ' + esc(c.version || 'unknown') + ' · Ready</span>'
      : (c.blocked ? '<span class="strong">GPU CLI blocked by policy</span>' : '<span class="strong">GPU CLI unavailable</span>');
    var errBox = c.error ? '<span class="mono flat bg-red-soft">' + esc(c.error) + '</span>' : '';
    var mode = health && health.mode
      ? '<span>Mode: ' + (health.mode === 'mock' ? '<b>Mock (Demo)</b>' : 'Live') + (health.version ? ' · v' + esc(health.version) : '') + '</span>' +
        (health.mode_reason ? '<span class="sub">' + esc(health.mode_reason) + '</span>' : '')
      : '';
    return '<span class="lab">Host: ' + esc(env.host || 'local') + '</span>' +
      colabLine + errBox +
      '<span>Scripts ' + esc(env.scripts_rev || DASH) + ' · ffmpeg ' + (env.ffmpeg ? 'OK' : 'N/A') + '</span>' +
      mode;
  }

  // Page header mode badge: prominent banner for mock mode
  function modePill(health) {
    if (!health) return '';
    var why = esc(health.mode_reason || '');
    if (health.mode === 'mock') return '<span class="mock-flag" title="Mock mode — simulated runtime data. ' + why + '">MOCK MODE</span>';
    return '<span class="pill bg-green" title="' + why + '">LIVE MODE</span>';
  }

  // ---------------------------------------------------------------- Session Ownership
  // Four ownership states:
  // - "panel"        : Managed named session (stoppable)
  // - "panel_orphan" : Unnamed late orphan spawned during this boot (unassignable only)
  // - "external"     : Session discovered from external colab_sessions.json (read-only alert)
  // - "unknown"      : Pre-existing or unrecognized [?] instance (read-only alert)
  function isUnknown(s) {
    if (!s) return false;
    if (s.owner) return s.owner !== 'panel';
    if (s.unknown_to_panel !== undefined) return !!s.unknown_to_panel;
    if (s.unknown !== undefined) return !!s.unknown;
    return !!s.orphan;
  }
  function sessOwner(s) {
    if (!s) return 'unknown';
    if (s.owner) return String(s.owner);
    if (s.panel_orphan === true) return 'panel_orphan';
    if (s.external === true) return 'external';
    if (s.panel_managed === true) return 'panel';
    return isUnknown(s) ? 'unknown' : 'panel';
  }
  function isPanelManaged(s) { return sessOwner(s) === 'panel'; }
  function isPanelOrphan(s) { return sessOwner(s) === 'panel_orphan' || !!(s && s.panel_orphan === true); }
  function isExternal(s) { return sessOwner(s) === 'external' || !!(s && s.external === true); }
  function canStop(s) {
    if (!s) return false;
    if (s.can_stop !== undefined) return !!s.can_stop && !!s.name;
    return isPanelManaged(s) && !!s.name;
  }
  function canUnassignOrphan(s) {
    if (!s) return false;
    if (s.can_unassign_orphan !== undefined) return !!s.can_unassign_orphan && !!s.endpoint;
    return isPanelOrphan(s) && !!s.endpoint;
  }

  // Ledger sort: newest date first, then descending natural ID (e.g. "L025")
  function byNewest(a, b) {
    return String(b.date || '').localeCompare(String(a.date || '')) || String(b.id).localeCompare(String(a.id), 'en', { numeric: true });
  }

  // ---------------------------------------------------------------- Route Builders
  function taskUrl(taskId, mode) {
    var idStr = (taskId === null || taskId === undefined) ? '' : String(taskId);
    if (isStub) {
      var file = mode === 'edit' ? 'task_edit.html' : 'task_run.html';
      return file + '?stub=' + encodeURIComponent(STUB) + (idStr ? '&task_id=' + encodeURIComponent(idStr) : '');
    }
    if (!idStr) return '/tasks';
    return '/tasks/' + encodeURIComponent(idStr) + (mode === 'edit' ? '/edit' : '');
  }

  function assetsUrl(taskId) {
    var idStr = (taskId === null || taskId === undefined) ? '' : String(taskId);
    if (isStub) {
      return 'assets.html?stub=' + encodeURIComponent(STUB) + (idStr ? '&task_id=' + encodeURIComponent(idStr) : '');
    }
    return idStr ? ('/assets?task_id=' + encodeURIComponent(idStr)) : '/assets';
  }

  function canvasUrl(opts) {
    var cid = '', tid = '', appendAid = '';
    if (typeof opts === 'string') {
      cid = opts;
    } else if (opts && typeof opts === 'object') {
      cid = opts.canvasId ? String(opts.canvasId) : '';
      tid = opts.taskId ? String(opts.taskId) : '';
      appendAid = opts.appendAssetId ? String(opts.appendAssetId) : '';
    }
    var q = [];
    if (isStub) q.push('stub=' + encodeURIComponent(STUB));
    if (cid) q.push('canvas_id=' + encodeURIComponent(cid));
    if (tid) q.push('task_id=' + encodeURIComponent(tid));
    if (appendAid) q.push('append_asset_id=' + encodeURIComponent(appendAid));
    var base = isStub ? 'canvas.html' : '/canvas';
    return q.length ? (base + '?' + q.join('&')) : base;
  }

  function phoneHomeUrl(powerOpen) {
    if (isStub) {
      return 'phone_home.html?stub=' + encodeURIComponent(STUB) + (powerOpen ? '&power=1' : '');
    }
    return powerOpen ? '/m/power' : '/m';
  }

  function phoneApproveUrl(taskId) {
    var idStr = (taskId === null || taskId === undefined) ? '' : String(taskId);
    if (isStub) {
      return 'phone_approve.html?stub=' + encodeURIComponent(STUB) + (idStr ? '&task_id=' + encodeURIComponent(idStr) : '');
    }
    if (!idStr) return '/m/approve';
    return '/m/tasks/' + encodeURIComponent(idStr) + '/approve';
  }

  function phoneReviewUrl(taskId) {
    var idStr = (taskId === null || taskId === undefined) ? '' : String(taskId);
    if (isStub) {
      return 'phone_review.html?stub=' + encodeURIComponent(STUB) + (idStr ? '&task_id=' + encodeURIComponent(idStr) : '');
    }
    if (!idStr) return '/m/review';
    return '/m/tasks/' + encodeURIComponent(idStr) + '/review';
  }

  function parseTaskId() {
    var qid = params.get('task_id') || params.get('id');
    if (qid) return qid;
    var m = location.pathname.match(/\/tasks\/([^/]+?)(?:\/(?:edit|approve|review))?\/?$/);
    if (m && m[1] && m[1] !== 'templates' && m[1] !== 'reorder' && m[1] !== 'estimate-preview') {
      try { return decodeURIComponent(m[1]); } catch (_) { return m[1]; }
    }
    return null;
  }

  function fixLinks() {
    if (!isStub) return;
    var map = {
      overview: 'overview.html',
      canvas: 'canvas.html',
      ledger: 'ledger.html',
      tasks: 'tasks.html',
      task_edit: 'task_edit.html',
      task_run: 'task_run.html',
      review: 'review.html',
      assets: 'assets.html',
      phone_home: 'phone_home.html',
      phone_approve: 'phone_approve.html',
      phone_review: 'phone_review.html'
    };
    document.querySelectorAll('a[data-page]').forEach(function (a) {
      var page = a.getAttribute('data-page');
      var f = map[page];
      if (!f) return;
      var tid = a.getAttribute('data-task-id');
      var rawHref = a.getAttribute('href') || '';
      var hashIdx = rawHref.indexOf('#');
      var hash = hashIdx >= 0 ? rawHref.slice(hashIdx) : '';
      var powerFlag = (page === 'phone_home' && (a.getAttribute('data-power') === '1' || /\/m\/power|[?&]power=1/.test(rawHref))) ? '&power=1' : '';
      var qs = '?stub=' + encodeURIComponent(STUB) + (tid ? '&task_id=' + encodeURIComponent(tid) : '') + powerFlag;
      a.setAttribute('href', f + qs + hash);
    });
  }
  fixLinks();

  function sessName(s) {
    if (!s) return 'Unnamed [?]';
    if (s.name) return s.name;
    if (isExternal(s) && s.external_name) return s.external_name + ' (External)';
    if (isPanelOrphan(s)) return 'Unnamed Orphan [?]';
    return 'Unnamed [?]';
  }
  function tail6(str) { if (!str) return DASH; str = String(str); return str.length > 6 ? '…' + str.slice(-6) : str; }
  // Session metadata summary: Hardware · Shape · endpoint tail
  function sessMeta(s) {
    var parts = [s.accelerator || 'Unknown GPU'];
    if (s.shape) parts.push(s.shape);
    parts.push('endpoint ' + tail6(s.endpoint));
    return parts.join(' · ');
  }

  // ---------------------------------------------------------------- Cloud Storage Helpers & Dialogs
  function fmtBytes(n) {
    if (n === null || n === undefined || isNaN(Number(n))) return DASH;
    var v = Number(n);
    if (v < 1024) return v + ' B';
    if (v < 1048576) return (v / 1024).toFixed(1) + ' KB';
    if (v < 1073741824) return (v / 1048576).toFixed(2) + ' MB';
    return (v / 1073741824).toFixed(2) + ' GB';
  }

  function isSafeDriveUrl(url) {
    if (!url || typeof url !== 'string') return false;
    return /^https:\/\/drive\.google\.com\//i.test(url.trim());
  }

  function fallbackCopy(text, cb) {
    try {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.className = 'sr-only-copy';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
      if (cb) cb();
    } catch (_) {}
  }

  function copyText(text, btnEl) {
    if (!text) return;
    function done() {
      if (!btnEl) return;
      var old = btnEl.textContent;
      btnEl.textContent = 'Copied';
      btnEl.disabled = true;
      setTimeout(function () {
        btnEl.textContent = old;
        btnEl.disabled = false;
      }, 1400);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, function () { fallbackCopy(text, done); });
    } else {
      fallbackCopy(text, done);
    }
  }

  function syncBadgeMeta(syncStatus, checksumAlgo) {
    var st = String(syncStatus || 'local_only').toLowerCase();
    var algo = checksumAlgo ? (' ' + String(checksumAlgo).toLowerCase()) : '';
    var map = {
      local_only: { text: 'Local Only', cls: 'bg-white' },
      pending: { text: 'Queued', cls: 'bg-blue-soft' },
      queued: { text: 'Queued', cls: 'bg-blue-soft' },
      uploading: { text: 'Uploading', cls: 'bg-yellow' },
      paused: { text: 'Paused', cls: 'bg-pink-soft' },
      verifying: { text: 'Verifying', cls: 'bg-yellow-soft' },
      synced: { text: 'Verified' + algo, cls: 'bg-green-soft' },
      verified: { text: 'Verified' + algo, cls: 'bg-green-soft' },
      unverified: { text: 'Unverified', cls: 'bg-pink' },
      mismatch: { text: 'Checksum Mismatch', cls: 'bg-red' },
      failed: { text: 'Upload Failed', cls: 'bg-red-soft' }
    };
    return map[st] || { text: syncStatus || 'Local Only', cls: 'bg-white' };
  }

  var driveDlgState = {
    pendingUploadPayload: null,
    pendingBackfillCtx: null,
    activeOpts: null
  };

  function ensureDriveDialogs() {
    if (!global.document || !global.document.body) return;
    if (!$('#as-folder-dialog')) {
      var wrapFd = document.createElement('div');
      wrapFd.innerHTML =
        '<dialog id="as-folder-dialog" class="po-dialog po-confirm" aria-labelledby="as-fd-title">' +
          '<form class="po-body" id="as-folder-form">' +
            '<div class="wrap between g10">' +
              '<h2 class="h2 xl" id="as-fd-title">Confirm Cloud Project Folder</h2>' +
              '<span class="pill bg-yellow">First-Time Link</span>' +
            '</div>' +
            '<span class="small">Before uploading this task for the first time, confirm its unique folder name under <code>Workspace / Video Projects / <span id="as-fd-year"></span></code>. Future uploads reuse this folder.</span>' +
            '<div class="field" id="as-fd-existing-wrap" hidden>' +
              '<label class="lab-sm" for="as-fd-existing">Or bind an existing project folder</label>' +
              '<select class="select" id="as-fd-existing"></select>' +
            '</div>' +
            '<div class="field">' +
              '<label class="lab-sm" for="as-fd-name">New Project Folder Name</label>' +
              '<input class="input" id="as-fd-name" type="text" placeholder="YYYY-MM-DD_project_name" required>' +
            '</div>' +
            '<div class="banner bg-red-soft" id="as-fd-err" hidden></div>' +
            '<div class="po-actions">' +
              '<button type="button" class="btn po-cancel" id="as-fd-cancel">Cancel</button>' +
              '<button type="submit" class="btn bg-green po-submit" id="as-fd-submit">Confirm Folder &amp; Upload</button>' +
            '</div>' +
          '</form>' +
        '</dialog>';
      document.body.appendChild(wrapFd.firstElementChild);
    }
    if (!$('#as-conflict-dialog')) {
      var wrapCf = document.createElement('div');
      wrapCf.innerHTML =
        '<dialog id="as-conflict-dialog" class="po-dialog" aria-labelledby="as-cf-title">' +
          '<form class="po-body" id="as-conflict-form">' +
            '<div class="wrap between g10">' +
              '<h2 class="h2 xl" id="as-cf-title">Remote Filename Conflict</h2>' +
              '<span class="pill bg-red">Overwrite Blocked</span>' +
            '</div>' +
            '<div class="banner bg-red-soft">' +
              '<span>A file with the same name and different checksum already exists in cloud storage. Overwriting is blocked. Choose a new filename or bump the version folder.</span>' +
            '</div>' +
            '<div class="conflict-grid">' +
              '<div class="flat col g4">' +
                '<span class="lab-sm">Local File</span>' +
                '<span class="small path-text" id="as-cf-local-name"></span>' +
                '<span class="mono small" id="as-cf-local-meta"></span>' +
              '</div>' +
              '<div class="flat col g4 bg-yellow-soft">' +
                '<span class="lab-sm">Existing Remote File</span>' +
                '<span class="small path-text" id="as-cf-remote-name"></span>' +
                '<span class="mono small" id="as-cf-remote-meta"></span>' +
              '</div>' +
            '</div>' +
            '<div class="po-fields">' +
              '<div class="field">' +
                '<label class="lab-sm" for="as-cf-new-name">Option 1: Enter New Filename</label>' +
                '<input class="input" id="as-cf-new-name" type="text" placeholder="Unique filename">' +
              '</div>' +
              '<div class="field">' +
                '<label class="lab-sm" for="as-cf-ver">Option 2: Target Version Folder</label>' +
                '<input class="input" id="as-cf-ver" type="text" placeholder="e.g. v002">' +
              '</div>' +
            '</div>' +
            '<div class="banner bg-red-soft" id="as-cf-err" hidden></div>' +
            '<div class="po-actions">' +
              '<button type="button" class="btn po-cancel" id="as-cf-cancel">Abort Retry</button>' +
              '<button type="submit" class="btn bg-yellow po-submit" id="as-cf-submit">Retry with New Target</button>' +
            '</div>' +
          '</form>' +
        '</dialog>';
      document.body.appendChild(wrapCf.firstElementChild);
    }
    if (!$('#as-backfill-dialog')) {
      var wrapBf = document.createElement('div');
      wrapBf.innerHTML =
        '<dialog id="as-backfill-dialog" class="po-dialog po-confirm" aria-labelledby="as-bf-title">' +
          '<div class="po-body">' +
            '<div class="wrap between g10">' +
              '<h2 class="h2 xl" id="as-bf-title">Backfill Will Invalidate Approval</h2>' +
              '<span class="pill bg-pink">Re-Approval Required</span>' +
            '</div>' +
            '<p id="as-bf-msg">Files uploaded and checksum-verified, but this task is currently Approved. Writing remote file IDs back into the task config changes its config hash, invalidating approval until you re-run self-check and approve.</p>' +
            '<div class="banner bg-red-soft" id="as-bf-err" hidden></div>' +
            '<div class="po-actions">' +
              '<button type="button" class="btn po-cancel" id="as-bf-cancel">Cancel (Keep Index Only)</button>' +
              '<button type="button" class="btn bg-yellow po-submit" id="as-bf-confirm">Confirm Backfill &amp; Invalidate</button>' +
            '</div>' +
          '</div>' +
        '</dialog>';
      document.body.appendChild(wrapBf.firstElementChild);
    }

    var fdDlg = $('#as-folder-dialog');
    if (fdDlg && !fdDlg.getAttribute('data-fg-drive-bound')) {
      fdDlg.setAttribute('data-fg-drive-bound', '1');
      var exSel = $('#as-fd-existing');
      if (exSel) {
        exSel.addEventListener('change', function () {
          var nameInp = $('#as-fd-name');
          if (exSel.value) {
            nameInp.required = false;
            nameInp.disabled = true;
          } else {
            nameInp.disabled = false;
            nameInp.required = true;
          }
        });
      }
      $('#as-fd-cancel').addEventListener('click', function () {
        var opts = driveDlgState.activeOpts || {};
        driveDlgState.pendingUploadPayload = null;
        driveDlgState.activeOpts = null;
        fdDlg.close();
        if (opts.onCancel) opts.onCancel();
      });
      $('#as-folder-form').addEventListener('submit', function (ev) {
        ev.preventDefault();
        var errBox = $('#as-fd-err');
        errBox.hidden = true;
        var payload = driveDlgState.pendingUploadPayload || {};
        var opts = driveDlgState.activeOpts || {};
        var tid = payload.task_id || opts.taskId || '';
        var exId = exSel ? exSel.value : '';
        var folderName = $('#as-fd-name').value.trim();
        var year = $('#as-fd-year').textContent.trim();
        if (!exId && !folderName) {
          errBox.textContent = 'Enter a project folder name or select an existing folder.';
          errBox.hidden = false;
          return;
        }
        var btn = $('#as-fd-submit');
        btn.disabled = true;
        var reqBody = exId
          ? { task_id: tid, drive_folder_id: exId }
          : { task_id: tid, folder_name: folderName, year: year };
        api('/api/drive/project-folder/confirm', { method: 'POST', body: reqBody }).then(function () {
          btn.disabled = false;
          fdDlg.close();
          var nextUpload = driveDlgState.pendingUploadPayload;
          driveDlgState.pendingUploadPayload = null;
          driveDlgState.activeOpts = null;
          if (nextUpload) performDriveUpload(nextUpload, opts);
          else if (opts.onRefresh) opts.onRefresh();
        }, function (e) {
          btn.disabled = false;
          errBox.textContent = 'Failed to confirm project folder: ' + (e.message || String(e));
          errBox.hidden = false;
        });
      });
    }

    var cfDlg = $('#as-conflict-dialog');
    if (cfDlg && !cfDlg.getAttribute('data-fg-drive-bound')) {
      cfDlg.setAttribute('data-fg-drive-bound', '1');
      $('#as-cf-cancel').addEventListener('click', function () {
        var opts = driveDlgState.activeOpts || {};
        driveDlgState.pendingUploadPayload = null;
        driveDlgState.activeOpts = null;
        cfDlg.close();
        if (opts.onCancel) opts.onCancel();
      });
      $('#as-conflict-form').addEventListener('submit', function (ev) {
        ev.preventDefault();
        var errBox = $('#as-cf-err');
        errBox.hidden = true;
        var newName = $('#as-cf-new-name').value.trim();
        var ver = $('#as-cf-ver').value.trim();
        if (!newName && !ver) {
          errBox.textContent = 'Provide a new filename or choose another version folder (e.g. v002).';
          errBox.hidden = false;
          return;
        }
        var retryPayload = Object.assign({}, driveDlgState.pendingUploadPayload || {});
        var opts = driveDlgState.activeOpts || {};
        if (newName) retryPayload.target_filename = newName;
        if (ver) retryPayload.version = ver;
        driveDlgState.pendingUploadPayload = null;
        driveDlgState.activeOpts = null;
        cfDlg.close();
        performDriveUpload(retryPayload, opts);
      });
    }

    var bfDlg = $('#as-backfill-dialog');
    if (bfDlg && !bfDlg.getAttribute('data-fg-drive-bound')) {
      bfDlg.setAttribute('data-fg-drive-bound', '1');
      $('#as-bf-cancel').addEventListener('click', function () {
        var opts = driveDlgState.activeOpts || {};
        driveDlgState.pendingBackfillCtx = null;
        driveDlgState.activeOpts = null;
        bfDlg.close();
        if (opts.onInfo) opts.onInfo('Backfill skipped: remote asset index saved while approved task config remains untouched.');
        if (opts.onRefresh) opts.onRefresh();
      });
      $('#as-bf-confirm').addEventListener('click', function () {
        var ctx = driveDlgState.pendingBackfillCtx || {};
        var opts = driveDlgState.activeOpts || {};
        var errBox = $('#as-bf-err');
        errBox.hidden = true;
        var btn = $('#as-bf-confirm');
        btn.disabled = true;
        api('/api/drive/backfill-confirm', {
          method: 'POST',
          body: {
            task_id: ctx.task_id,
            confirm_invalidate_approval: true,
            project_drive_folder_id: ctx.project_drive_folder_id,
            asset_updates: ctx.asset_updates
          }
        }).then(function () {
          btn.disabled = false;
          driveDlgState.pendingBackfillCtx = null;
          driveDlgState.activeOpts = null;
          bfDlg.close();
          if (opts.onInfo) opts.onInfo('Cloud links backfilled into task config; previous approval was invalidated by policy — please re-run self-check and approve.');
          if (opts.onRefresh) opts.onRefresh();
        }, function (e) {
          btn.disabled = false;
          errBox.textContent = 'Backfill confirmation failed: ' + (e.message || String(e));
          errBox.hidden = false;
        });
      });
    }
  }

  function openDriveFolderDialog(body, uploadPayload, opts) {
    ensureDriveDialogs();
    var dlg = $('#as-folder-dialog');
    if (!dlg) return;
    driveDlgState.pendingUploadPayload = uploadPayload;
    driveDlgState.activeOpts = opts || {};
    var det = (body && body.detail && typeof body.detail === 'object') ? body.detail : (body || {});
    var suggestedYear = det.suggested_year || String(new Date().getFullYear());
    var suggestedName = det.suggested_name || '';
    var existing = Array.isArray(det.existing_folders) ? det.existing_folders : [];

    setText('#as-fd-year', suggestedYear);
    var fdNameInp = $('#as-fd-name');
    fdNameInp.value = suggestedName;
    fdNameInp.disabled = false;
    fdNameInp.required = true;
    $('#as-fd-err').hidden = true;

    var exWrap = $('#as-fd-existing-wrap');
    var exSel = $('#as-fd-existing');
    if (existing.length && exWrap && exSel) {
      exSel.innerHTML = '<option value="">Create new project folder entered below</option>' + existing.map(function (f) {
        var label = (f.year ? (f.year + ' / ') : '') + (f.name || f.id);
        return '<option value="' + esc(f.id) + '">' + esc(label) + '</option>';
      }).join('');
      exSel.value = '';
      exWrap.hidden = false;
    } else if (exWrap) {
      exWrap.hidden = true;
    }
    if (!dlg.open) dlg.showModal();
  }

  function openDriveConflictDialog(body, uploadPayload, opts) {
    ensureDriveDialogs();
    var dlg = $('#as-conflict-dialog');
    if (!dlg) return;
    driveDlgState.pendingUploadPayload = uploadPayload;
    driveDlgState.activeOpts = opts || {};
    var det = (body && body.detail && typeof body.detail === 'object') ? body.detail : (body || {});
    var fname = det.target_filename || uploadPayload.target_filename || 'conflicting_file';
    setText('#as-cf-local-name', fname + (det.target_subfolder_path ? (' (' + det.target_subfolder_path + ')') : ''));
    setText('#as-cf-local-meta', 'Size: ' + fmtBytes(det.local_size) + ' (' + (det.local_size !== undefined ? det.local_size + ' B' : DASH) + ')\nSHA-256: ' + (det.local_sha256 || DASH));
    setText('#as-cf-remote-name', fname);
    setText('#as-cf-remote-meta', 'Size: ' + fmtBytes(det.remote_size) + ' (' + (det.remote_size !== undefined ? det.remote_size + ' B' : DASH) + ')\nSHA-256: ' + (det.remote_sha256 || DASH));

    var dotIdx = fname.lastIndexOf('.');
    var suggestNew = dotIdx > 0 ? (fname.slice(0, dotIdx) + '_v2' + fname.slice(dotIdx)) : (fname + '_v2');
    $('#as-cf-new-name').value = suggestNew;
    $('#as-cf-ver').value = uploadPayload.version === 'v002' ? 'v003' : 'v002';
    $('#as-cf-err').hidden = true;
    if (!dlg.open) dlg.showModal();
  }

  function openDriveBackfillDialog(res, uploadPayload, opts) {
    ensureDriveDialogs();
    var dlg = $('#as-backfill-dialog');
    if (!dlg) return;
    var bf = (res && res.backfill) || {};
    driveDlgState.activeOpts = opts || {};
    driveDlgState.pendingBackfillCtx = {
      task_id: bf.task_id || (uploadPayload && uploadPayload.task_id) || (opts && opts.taskId) || '',
      project_drive_folder_id: bf.project_drive_folder_id || null,
      asset_updates: bf.asset_updates || null
    };
    if (bf.message) setText('#as-bf-msg', bf.message);
    $('#as-bf-err').hidden = true;
    if (!dlg.open) dlg.showModal();
  }

  function handleDrive409(err, fallbackPayload, opts) {
    var body = err && err.body;
    var reason = (body && body.reason) || (body && body.detail && body.detail.reason);
    if (err && err.status === 409 && reason === 'project_folder_unconfirmed') {
      openDriveFolderDialog(body, fallbackPayload, opts);
      return true;
    }
    if (err && err.status === 409 && reason === 'remote_name_conflict') {
      openDriveConflictDialog(body, fallbackPayload, opts);
      return true;
    }
    return false;
  }

  function performDriveUpload(payload, opts) {
    opts = opts || {};
    var triggerBtn = opts.button || null;
    if (opts.onError) opts.onError('');
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.classList.add('busy');
    }
    if (isStub) {
      if (triggerBtn) { triggerBtn.disabled = false; triggerBtn.classList.remove('busy'); }
      if (opts.onInfo) opts.onInfo('Stub mode: simulated cloud upload request (' + JSON.stringify(payload) + ').');
      if (opts.onRefresh) opts.onRefresh();
      return Promise.resolve();
    }
    return api('/api/drive/upload', { method: 'POST', body: payload }).then(function (res) {
      if (triggerBtn) { triggerBtn.disabled = false; triggerBtn.classList.remove('busy'); }
      if (res && res.backfill && res.backfill.requires_confirmation === true) {
        openDriveBackfillDialog(res, payload, opts);
      } else {
        var upCnt = ((res && Array.isArray(res.uploaded)) ? res.uploaded.length : 0) +
          ((res && Array.isArray(res.reused)) ? res.reused.length : 0);
        if (!upCnt) upCnt = (res && res.count) ? res.count : 1;
        var bfNote = (res && res.backfill && res.backfill.recheck_required && res.backfill.message)
          ? (' (' + res.backfill.message + ')')
          : '';
        if (opts.onInfo) opts.onInfo('Cloud upload and checksum verification complete (' + upCnt + ' item' + (upCnt === 1 ? '' : 's') + ' synced)' + bfNote + '.', res);
      }
      if (opts.onRefresh) opts.onRefresh(res);
      return res;
    }, function (err) {
      if (triggerBtn) { triggerBtn.disabled = false; triggerBtn.classList.remove('busy'); }
      if (handleDrive409(err, payload, opts)) {
        return;
      }
      if (opts.onError) opts.onError('Cloud upload failed: ' + (err.message || String(err)), err);
    });
  }

  function resumeDriveJobs(body, opts) {
    opts = opts || {};
    var btn = opts.button || null;
    var reqBody = body || {};
    if (opts.onError) opts.onError('');
    if (btn) {
      btn.disabled = true;
      btn.classList.add('busy');
    }
    if (isStub) {
      if (btn) { btn.disabled = false; btn.classList.remove('busy'); }
      if (opts.onInfo) opts.onInfo('Stub mode: simulated resuming paused upload jobs.');
      if (opts.onRefresh) opts.onRefresh();
      return Promise.resolve();
    }
    return api('/api/drive/jobs/resume', { method: 'POST', body: reqBody }).then(function (res) {
      if (btn) { btn.disabled = false; btn.classList.remove('busy'); }
      if (res && res.backfill && res.backfill.requires_confirmation === true) {
        openDriveBackfillDialog(res, reqBody, opts);
      } else if (opts.onInfo) {
        opts.onInfo('Resumed paused upload queue.', res);
      }
      if (opts.onRefresh) opts.onRefresh(res);
      return res;
    }, function (err) {
      if (btn) { btn.disabled = false; btn.classList.remove('busy'); }
      if (handleDrive409(err, { task_id: reqBody.task_id || opts.taskId, scope: 'outputs' }, opts)) {
        return;
      }
      if (opts.onError) opts.onError('Resume failed: ' + (err.message || String(err)), err);
    });
  }

  global.FG = {
    isStub: isStub, stubName: STUB,
    api: api, subscribe: subscribe, showConn: showConn, hideConn: hideConn,
    num: num, int: int, esc: esc, clock: clock, hms: hms, fullTime: fullTime, relTime: relTime, since: since,
    calcRemainingSec: calcRemainingSec, countdownText: countdownText,
    estTag: estTag, numEst: numEst, DASH: DASH,
    $: $, setHTML: setHTML, setText: setText,
    envHTML: envHTML, modePill: modePill, sleep: sleep,
    sessOwner: sessOwner, isPanelManaged: isPanelManaged, isUnknown: isUnknown,
    isPanelOrphan: isPanelOrphan, isExternal: isExternal, canStop: canStop, canUnassignOrphan: canUnassignOrphan,
    byNewest: byNewest, sessName: sessName, tail6: tail6, sessMeta: sessMeta,
    fixLinks: fixLinks, parseTaskId: parseTaskId, taskUrl: taskUrl, assetsUrl: assetsUrl, canvasUrl: canvasUrl,
    phoneHomeUrl: phoneHomeUrl, phoneApproveUrl: phoneApproveUrl, phoneReviewUrl: phoneReviewUrl,
    drive: {
      fmtBytes: fmtBytes,
      isSafeDriveUrl: isSafeDriveUrl,
      copyText: copyText,
      syncBadgeMeta: syncBadgeMeta,
      assetsUrl: assetsUrl,
      upload: performDriveUpload,
      resume: resumeDriveJobs
    }
  };
})(window);
