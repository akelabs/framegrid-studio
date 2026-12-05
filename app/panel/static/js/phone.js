/* =========================================================================
   FrameGrid Studio - Mobile Pages Controller (Vanilla JS, zero dependencies)
   Pages:
   - phone_home.html    (/m, /m/power)
   - phone_approve.html (/m/approve, /m/tasks/{id}/approve)
   - phone_review.html  (/m/review, /m/tasks/{id}/review)
   Rules: zero hardcoded color literals (use pop.css classes only); escape all
          dynamic text via FG.esc(); tag estimated numbers with FG.estTag();
          never emit a checked HTML attribute on inputs.
   ========================================================================= */
(function (global) {
  'use strict';

  var T = global.FG;
  if (!T) return;
  var $ = T.$, esc = T.esc, D = T.DASH;

  var PROFILE_NAME = {
    speed: 'Speed',
    standard: 'Standard',
    quality: 'Quality'
  };

  var TASK_STATUS_META = {
    draft: { label: 'Needs Check', cls: 'bg-white' },
    self_check_failed: { label: 'Check Failed', cls: 'bg-red-soft' },
    pending_approval: { label: 'Needs Approval', cls: 'bg-pink-soft' },
    approved: { label: 'Approved · Queued', cls: 'bg-yellow' },
    queued: { label: 'Queued', cls: 'bg-yellow' },
    running: { label: 'Running', cls: 'bg-yellow' },
    paused: { label: 'Paused', cls: 'bg-blue-soft' },
    interrupted: { label: 'Interrupted', cls: 'bg-red-soft' },
    completed: { label: 'Completed', cls: 'bg-green' },
    aborted: { label: 'Aborted', cls: 'bg-red-soft' },
    failed: { label: 'Failed', cls: 'bg-red-soft' }
  };

  function profileLabel(prof) {
    return PROFILE_NAME[String(prof || 'speed').toLowerCase()] || (prof || 'Speed');
  }

  function taskStatusInfo(st) {
    return TASK_STATUS_META[st] || { label: st || 'Unknown', cls: 'bg-white' };
  }

  function fmtDur(sec) {
    if (sec === null || sec === undefined || isNaN(Number(sec))) return D;
    var s = Math.max(0, Math.round(Number(sec)));
    if (s < 60) return s + 's';
    return Math.floor(s / 60) + 'm ' + (s % 60) + 's';
  }

  function pickEstimate(obj) {
    if (!obj || typeof obj !== 'object') return null;
    var e = obj.estimate || obj.estimates || null;
    if (e && typeof e === 'object') return e;
    if (obj.est_ccu !== undefined || obj.est_minutes !== undefined || obj.shot_count !== undefined) {
      return {
        shot_count: obj.selected_shot_count || obj.shot_count || 0,
        seed_runs: obj.seed_runs !== undefined ? obj.seed_runs : (obj.selected_shot_count || obj.shot_count || 0),
        total_frames: obj.total_frames || 0,
        est_minutes: obj.est_minutes,
        est_ccu: obj.est_ccu,
        is_estimate: true
      };
    }
    return null;
  }

  function computeCapPresets(estCcu, fallback1, fallback2) {
    var f1 = fallback1 || 8;
    var f2 = fallback2 || 15;
    var n = Number(estCcu);
    if (!isNaN(n) && n > 0) {
      var capA = Math.max(2, Math.ceil(n * 1.5));
      var capB = Math.max(capA + 4, Math.ceil(n * 3));
      return [capA, capB];
    }
    return [f1, f2];
  }

  // Light-dismiss dialog only when both pointerdown and pointerup occur outside bounds
  function enableDialogLightDismiss(dlg) {
    if (!dlg) return;
    var pressedOutside = false;
    function isOutside(ev) {
      var r = dlg.getBoundingClientRect();
      return ev.clientX < r.left || ev.clientX > r.right || ev.clientY < r.top || ev.clientY > r.bottom;
    }
    dlg.addEventListener('pointerdown', function (ev) {
      pressedOutside = isOutside(ev);
    });
    dlg.addEventListener('pointerup', function (ev) {
      if (pressedOutside && isOutside(ev) && dlg.open) {
        dlg.close();
      }
      pressedOutside = false;
    });
  }

  function initHeaderMeta(hostSel, modeSel) {
    var env = null, health = null, envErr = null;
    function render() {
      if (modeSel) T.setHTML(modeSel, T.modePill(health));
      if (hostSel) {
        if (envErr) {
          T.setText(hostSel, 'Runtime unreachable');
        } else if (!env) {
          T.setText(hostSel, 'Loading runtime...');
        } else {
          var c = env.colab || {};
          var colabTxt = c.available ? 'Colab ready' : (c.blocked ? 'Colab blocked' : 'Colab offline');
          T.setText(hostSel, (env.host || 'Local') + ' online · ' + colabTxt);
        }
      }
    }
    T.api('/api/health').then(function (h) { health = h; render(); }, function () {});
    T.api('/api/env').then(function (e) { env = e; render(); }, function (e) { envErr = e; render(); });
    T.fixLinks();
  }

  // =========================================================================
  // Page 1: Mobile Hub & Built-in Power Sheet (phone_home.html)
  // =========================================================================
  function initHomePage() {
    initHeaderMeta('#ph-host', '#ph-mode-pill');

    var state = {
      usage: null,
      sessions: null,
      ledger: null,
      tasks: [],
      tasksSummary: null,
      reviewItems: [],
      sessionsReceivedAtMs: Date.now(),
      loadErrors: {},
      balRefreshing: false,
      powerAutoOpened: false
    };
    var primaryStopTarget = null;

    function showLoadErrors() {
      var keys = Object.keys(state.loadErrors);
      var box = $('#ph-load-error');
      if (!box) return;
      if (!keys.length) {
        box.hidden = true;
        box.innerHTML = '';
        return;
      }
      box.innerHTML = '<span class="strong">API load failed (raw):</span>' +
        keys.map(function (k) {
          return '<span class="mono">' + esc(k) + ' -> ' + esc(state.loadErrors[k]) + '</span>';
        }).join('');
      box.hidden = false;
    }

    function track(name, p) {
      return p.then(function (d) {
        delete state.loadErrors[name];
        showLoadErrors();
        return d;
      }, function (e) {
        state.loadErrors[name] = e && e.message ? e.message : String(e);
        showLoadErrors();
        throw e;
      });
    }

    function showActionError(label, msg) {
      var box = $('#ph-action-error');
      if (!box) return;
      T.setText('#ph-action-error-label', label || 'Action failed (raw):');
      T.setText('#ph-action-error-text', msg || '');
      box.hidden = false;
    }

    var P = global.FGPower ? global.FGPower.create({
      getInitialUsage: function () { return state.usage; },
      getInitialSessions: function () { return state.sessions; },
      onPreflightUsage: function (u) { state.usage = u; renderUsage(); },
      onPreflightSessions: function (s) {
        state.sessions = s;
        state.sessionsReceivedAtMs = Date.now();
        renderMachineAndSessions();
      },
      onSessionsChanged: function () {
        loadSessions();
        loadTasks();
      },
      onLedgerUpdated: function () {
        loadUsage();
        loadLedger();
        loadTasks();
      },
      onPowerStateRender: function () {
        renderUsage();
        renderMachineAndSessions();
      },
      onActionError: function (msg) {
        showActionError('Runtime action failed (raw):', msg);
      }
    }) : null;

    enableDialogLightDismiss($('#power-dialog'));
    enableDialogLightDismiss($('#orphan-dialog'));

    var poDlg = $('#power-dialog');
    if (poDlg) {
      poDlg.addEventListener('close', function () {
        if (/\/m\/power\/?$/.test(location.pathname)) {
          try { history.replaceState(null, '', '/m'); } catch (_) {}
        } else if (new URLSearchParams(location.search).get('power') === '1') {
          try {
            var sp = new URLSearchParams(location.search);
            sp.delete('power');
            var qs = sp.toString();
            history.replaceState(null, '', location.pathname + (qs ? '?' + qs : ''));
          } catch (_) {}
        }
      });
    }

    function renderUsage() {
      var u = state.usage;
      if (!u) return;
      T.setText('#ph-bal-num', T.num(u.balance_ccu));
      var parts = [];
      parts.push(u.measured_at ? T.relTime(u.measured_at, 'Measured') : 'Unmeasured · Tap to refresh');
      if (u.source === 'mock') parts.push('Mock');
      if (u.stale) parts.push('May be stale');
      T.setText('#ph-bal-when', parts.join(' · '));
    }

    function renderLedger() {
      var L = state.ledger;
      if (!L) return;
      var used = L.month_total_ccu;
      var quota = (L.monthly_quota_ccu === null || L.monthly_quota_ccu === undefined) ? 2500 : L.monthly_quota_ccu;
      T.setText('#ph-mon-quota', T.int(quota));
      T.setText('#ph-mon-num', (used === null || used === undefined) ? D : T.num(used, 1));
      T.setText('#ph-mon-sub', (used === null || used === undefined) ? 'No measured usage yet' : 'Measured usage only');
    }

    function findRunningTask() {
      var list = state.tasks || [];
      for (var i = 0; i < list.length; i++) {
        if (list[i] && list[i].status === 'running') return list[i];
      }
      return null;
    }

    function renderMachineAndSessions() {
      var S = state.sessions;
      if (!S) return;

      var card = $('#ph-machine-card');
      var badge = $('#ph-m-badge');
      var progWrap = $('#ph-m-progress-wrap');
      var progBar = $('#ph-m-prog-bar');
      var btnPower = $('#ph-btn-power');
      var btnSec = $('#ph-btn-secondary');
      var sessCard = $('#ph-sessions-card');
      var sessList = $('#ph-sessions-list');
      var ob = $('#orphan-banner');

      primaryStopTarget = null;
      progWrap.hidden = true;

      // 1. Sessions error state
      if (S.error || !Array.isArray(S.sessions)) {
        card.className = 'card phone-machine bg-red';
        T.setText('#ph-m-title', 'Sessions Unavailable');
        badge.className = 'pill bg-white';
        badge.textContent = 'Unknown';
        T.setHTML('#ph-m-detail', '<span class="strong">Error: </span><span class="mono">' + esc(S.error || 'Backend did not return a session list') + '</span><br><span>Status unknown; a runtime may still be active.</span>');
        btnPower.textContent = 'Start GPU';
        btnPower.className = 'btn-big bg-green';
        btnPower.disabled = false;
        btnPower.hidden = false;
        btnSec.textContent = 'Start CPU (0 CCU)';
        btnSec.className = 'btn bg-white';
        btnSec.hidden = false;
        btnSec.disabled = false;
        btnSec.onclick = function () { if (P) P.openPowerDialog('CPU'); };
        T.setText('#ph-m-foot', 'Last checked ' + T.clock(S.measured_at));
        if (ob) ob.hidden = true;
        if (sessCard) sessCard.hidden = true;
        return;
      }

      var list = S.sessions;
      var panelList = list.filter(T.isPanelManaged);
      var panelOrphans = list.filter(T.isPanelOrphan);
      var externals = list.filter(T.isExternal);
      var unknowns = list.filter(function (s) { return T.sessOwner(s) === 'unknown'; });
      var nonPanelCount = list.length - panelList.length;

      var rate = S.rate_ccu_per_hour;
      var rateIsEst = S.rate_is_estimate !== false;
      var ps = P ? P.getState() : {};
      var activePo = ps.active_power_on && ps.active_power_on.status === 'running' ? ps.active_power_on : null;
      var runningTask = findRunningTask();

      // Orphan / external / unknown notice banner
      if (ob) {
        if (panelOrphans.length) {
          ob.className = 'banner bg-red-soft';
          ob.innerHTML = '<span class="h3">Late Orphan Detected · ' + panelOrphans.length + ' (still billing)</span>' +
            '<span class="small">Created by this panel boot without a local session name (' +
              panelOrphans.map(function (o) { return esc(o.accelerator || '?') + ' · ' + esc(T.tail6(o.endpoint)); }).join('; ') +
            ').</span>' +
            '<button type="button" class="btn bg-red phone-btn-full" data-unassign-orphan="' + esc(panelOrphans[0].endpoint) + '">Unassign Only This</button>';
          ob.hidden = false;
        } else if (externals.length || unknowns.length) {
          ob.className = 'banner ' + (unknowns.length ? 'bg-pink-soft' : 'bg-blue-soft');
          var obParts = [];
          if (externals.length) {
            obParts.push('External ' + externals.length + ' (' + externals.map(function (o) { return esc(T.sessName(o)) + ' · ' + esc(T.tail6(o.endpoint)); }).join('; ') + ')');
          }
          if (unknowns.length) {
            obParts.push('Unknown [?] ' + unknowns.length + ' (' + unknowns.map(function (o) { return esc(o.accelerator || '?') + ' · ' + esc(T.tail6(o.endpoint)); }).join('; ') + ')');
          }
          ob.innerHTML = '<span class="h3">Non-Panel Runtimes · ' + (externals.length + unknowns.length) + '</span>' +
            '<span class="small">' + obParts.join('; ') + '. Reported only; never auto-stopped.</span>';
          ob.hidden = false;
        } else {
          ob.hidden = true;
        }
      }

      // Main machine status card
      if (panelList.length > 0) {
        var s = panelList[0];
        primaryStopTarget = T.canStop(s) ? s.name : null;
        var stopping = !!(primaryStopTarget && P && P.isStoppingSession(primaryStopTarget));
        card.className = 'card phone-machine ' + (stopping ? 'bg-yellow' : 'bg-blue');
        T.setText('#ph-m-title', stopping ? 'Stopping & Verifying...' : 'Runtime Active');

        var rateStr = (rate !== null && rate !== undefined)
          ? (T.numEst(rate, rateIsEst) + '/hr')
          : 'Rate unknown';
        badge.className = 'pill bg-yellow';
        badge.innerHTML = '<span class="num" data-since="' + esc(s.first_seen || '') + '">' + esc(T.since(s.first_seen)) + '</span> · ' + rateStr;

        var detailParts = [esc(T.sessName(s)) + ' · ' + esc(s.accelerator || 'G4')];
        if (runningTask) {
          var rShots = runningTask.total_shots || (runningTask.estimate && runningTask.estimate.shot_count) || (Array.isArray(runningTask.shots) ? runningTask.shots.length : null);
          var rDone = Number(runningTask.completed_shots_count || runningTask.finished_shots || 0);
          var shotProg = rShots ? ('Shot ' + Math.min(rShots, rDone + 1) + '/' + rShots) : 'Running';
          detailParts.push(esc(runningTask.title || ('Task #' + runningTask.id)) + ' · ' + shotProg);
        } else if (panelList.length > 1) {
          detailParts.push(panelList.length + ' panel runtimes');
        }
        T.setHTML('#ph-m-detail', detailParts.join(' · ') + '<br><span class="small">' + (P ? P.sessionProtectionHTML(s, state.sessionsReceivedAtMs) : '') + '</span>');

        // Spent / Cap progress bar (all estimated numbers tagged with estTag)
        var spentVal = null;
        var capVal = null;
        var spentLabel = 'Spent / Cap';
        if (runningTask && runningTask.approval && runningTask.approval.ccu_cap) {
          capVal = Number(runningTask.approval.ccu_cap);
          var lr = runningTask.active_run || runningTask.last_run || {};
          var rawSpent = lr.estimated_spent_ccu !== undefined && lr.estimated_spent_ccu !== null
            ? lr.estimated_spent_ccu
            : (lr.est_spent_ccu !== undefined && lr.est_spent_ccu !== null ? lr.est_spent_ccu : lr.est_used_ccu);
          if (rawSpent !== undefined && rawSpent !== null && !isNaN(Number(rawSpent))) {
            spentVal = Number(rawSpent);
          } else if (rate > 0 && s.first_seen) {
            var elMin = Math.max(0, (Date.now() - Date.parse(s.first_seen)) / 60000);
            spentVal = elMin / 60 * Number(rate);
          }
        } else if (rate > 0 && s.max_minutes) {
          var elapsedM = s.first_seen ? Math.max(0, (Date.now() - Date.parse(s.first_seen)) / 60000) : 0;
          spentVal = elapsedM / 60 * Number(rate);
          capVal = Number(s.max_minutes) / 60 * Number(rate);
          spentLabel = 'Time Est. / Max Est.';
        }
        if (spentVal !== null && capVal !== null && capVal > 0) {
          var pct = Math.max(0, Math.min(100, (spentVal / capVal) * 100));
          T.setText('#ph-m-prog-label', spentLabel);
          if (runningTask && runningTask.approval && runningTask.approval.ccu_cap) {
            T.setHTML('#ph-m-prog-nums', T.numEst(spentVal, true, 1) + ' / ' + esc(T.num(capVal, 1)));
          } else {
            T.setHTML('#ph-m-prog-nums', T.numEst(spentVal, true, 1) + ' / ' + T.numEst(capVal, true, 1));
          }
          progBar.style.width = pct.toFixed(1) + '%';
          progWrap.hidden = false;
        }

        btnPower.textContent = stopping ? 'Stopping...' : 'Stop';
        btnPower.className = 'btn-big bg-red';
        btnPower.disabled = stopping || !primaryStopTarget;
        btnPower.hidden = false;

        btnSec.textContent = 'Progress';
        btnSec.className = 'btn bg-white';
        btnSec.hidden = false;
        btnSec.disabled = false;
        btnSec.onclick = function () {
          if (runningTask) {
            var hasFin = Number(runningTask.finished_shots || runningTask.completed_shots_count || 0) > 0;
            global.location.href = hasFin ? T.phoneReviewUrl(runningTask.id) : T.taskUrl(runningTask.id, 'run');
          } else {
            global.location.href = T.phoneReviewUrl();
          }
        };
        T.setText('#ph-m-foot', 'Checked ' + T.clock(S.measured_at) + (S.running_basis ? ' · ' + S.running_basis : ''));
      } else if (panelOrphans.length > 0) {
        var orp = panelOrphans[0];
        card.className = 'card phone-machine bg-red';
        T.setText('#ph-m-title', 'Late Orphan Found');
        badge.className = 'pill bg-yellow';
        badge.innerHTML = esc(panelOrphans.length) + ' billing';
        T.setHTML('#ph-m-detail', 'Unnamed orphan from this panel boot (endpoint ' + esc(T.tail6(orp.endpoint)) + '). Please unassign promptly.');
        btnPower.textContent = 'Start GPU';
        btnPower.className = 'btn-big bg-green';
        btnPower.disabled = !!activePo;
        btnSec.textContent = 'Start CPU (0 CCU)';
        btnSec.className = 'btn bg-white';
        btnSec.hidden = false;
        btnSec.disabled = !!activePo;
        btnSec.onclick = function () { if (P) P.openPowerDialog('CPU'); };
        T.setText('#ph-m-foot', 'Checked ' + T.clock(S.measured_at));
      } else if (activePo) {
        card.className = 'card phone-machine bg-yellow';
        T.setText('#ph-m-title', 'Starting...');
        badge.className = 'pill bg-white';
        badge.textContent = activePo.accelerator || 'G4';
        T.setText('#ph-m-detail', activePo.message || 'Allocating runtime and initializing environment...');
        btnPower.textContent = 'Boot Status';
        btnPower.className = 'btn-big bg-white';
        btnPower.disabled = false;
        btnSec.hidden = true;
        T.setText('#ph-m-foot', 'Checked ' + T.clock(S.measured_at));
      } else if (S.running) {
        card.className = 'card phone-machine bg-blue';
        T.setText('#ph-m-title', 'Panel Runtime Off');
        badge.className = 'pill bg-yellow';
        badge.innerHTML = 'External ' + esc(nonPanelCount);
        T.setText('#ph-m-detail', 'External or unknown account runtimes are active. This panel reports them only and never stops them.');
        btnPower.textContent = 'Start GPU';
        btnPower.className = 'btn-big bg-green';
        btnPower.disabled = false;
        btnSec.textContent = 'Start CPU (0 CCU)';
        btnSec.className = 'btn bg-white';
        btnSec.hidden = false;
        btnSec.disabled = false;
        btnSec.onclick = function () { if (P) P.openPowerDialog('CPU'); };
        T.setText('#ph-m-foot', 'Checked ' + T.clock(S.measured_at));
      } else {
        card.className = 'card phone-machine bg-blue';
        T.setText('#ph-m-title', 'Runtime Off');
        badge.className = 'pill bg-white';
        badge.textContent = '0 CCU/hr';
        var recSh = ps.recent_shutdown;
        var lastTxt = 'Direct start boots a runtime without binding tasks; auto-stops at the time limit.';
        if (recSh && recSh.overall_status === 'completed' && recSh.steps && recSh.steps.step3_usage_ledger && recSh.steps.step3_usage_ledger.status === 'done') {
          var s3 = recSh.steps.step3_usage_ledger;
          lastTxt = 'Stopped ' + esc(T.clock(recSh.completed_at)) + ' · zero sessions verified · ' +
            (s3.ccu_is_estimate ? 'Est. ' + T.numEst(s3.delta_ccu, true) + ' CCU' : 'Measured ' + esc(T.num(s3.delta_ccu)) + ' CCU');
        }
        T.setHTML('#ph-m-detail', lastTxt);
        btnPower.textContent = 'Start GPU';
        btnPower.className = 'btn-big bg-green';
        btnPower.disabled = false;
        btnSec.textContent = 'Start CPU (0 CCU)';
        btnSec.className = 'btn bg-white';
        btnSec.hidden = false;
        btnSec.disabled = false;
        btnSec.onclick = function () { if (P) P.openPowerDialog('CPU'); };
        T.setText('#ph-m-foot', 'Checked ' + T.clock(S.measured_at));
      }

      // Extra sessions card (shown only when non-panel or >1 managed sessions exist)
      if (sessCard && sessList) {
        if (nonPanelCount > 0 || panelList.length > 1) {
          T.setText('#ph-sess-measured', T.clock(S.measured_at));
          sessList.innerHTML = list.map(function (item) {
            var owner = T.sessOwner(item);
            var rowBg = owner === 'panel_orphan' ? 'bg-red-soft'
              : (owner === 'external' ? 'bg-blue-soft'
              : (owner === 'unknown' ? 'bg-pink-soft' : 'bg-yellow-soft'));
            return '<div class="flat item ' + rowBg + '">' +
              '<div class="col grow g4">' +
                '<div class="wrap g8"><span class="num">' + esc(T.sessName(item)) + '</span>' + (P ? P.sessionBadgesHTML(item) : '') + '</div>' +
                '<span class="sub small">' + esc(T.sessMeta(item)) + '</span>' +
                '<span class="small">' + (P ? P.sessionProtectionHTML(item, state.sessionsReceivedAtMs) : '') + '</span>' +
              '</div>' +
              '<div>' + (P ? P.sessionActionHTML(item) : '') + '</div>' +
            '</div>';
          }).join('');
          sessCard.hidden = false;
        } else {
          sessCard.hidden = true;
          sessList.innerHTML = '';
        }
      }
    }

    function renderPendingAndQuickList() {
      var list = state.tasks || [];
      var pendingTasks = list.filter(function (t) { return t && t.status === 'pending_approval'; });
      var focusCard = $('#ph-pending-card');
      var focusId = null;

      if (focusCard) {
        if (pendingTasks.length > 0) {
          var pt = pendingTasks[0];
          focusId = pt.id;
          var est = pickEstimate(pt);
          var shotsCnt = (est && est.shot_count) || pt.selected_shot_count || pt.shot_count || (Array.isArray(pt.shots) ? pt.shots.length : null);
          var metaParts = [esc(profileLabel(pt.profile)) + (shotsCnt ? (' · ' + esc(shotsCnt) + ' shots') : '')];
          if (est && est.est_minutes !== undefined && est.est_minutes !== null) {
            metaParts.push('~<span class="num">' + esc(T.num(est.est_minutes, 1)) + '</span>' + T.estTag() + ' min');
          }
          if (est && est.est_ccu !== undefined && est.est_ccu !== null) {
            metaParts.push('<span class="num">' + esc(T.num(est.est_ccu)) + '</span>' + T.estTag() + ' CCU');
          }
          T.setText('#ph-pending-title', pt.title || ('#' + pt.id));
          T.setHTML('#ph-pending-meta', metaParts.join(' · '));
          var pBtn = $('#ph-pending-btn');
          if (pBtn) {
            pBtn.setAttribute('href', T.phoneApproveUrl(pt.id));
            pBtn.setAttribute('data-task-id', String(pt.id));
          }
          var extraEl = $('#ph-pending-extra');
          if (extraEl) {
            if (pendingTasks.length > 1) {
              extraEl.textContent = (pendingTasks.length - 1) + ' more task(s) awaiting approval';
              extraEl.hidden = false;
            } else {
              extraEl.hidden = true;
            }
          }
          focusCard.hidden = false;
        } else {
          focusCard.hidden = true;
        }
      }

      var qBox = $('#ph-quick-list');
      if (!qBox) return;
      var rows = [];

      // Review entry row
      var rvItems = state.reviewItems || [];
      var rvPending = rvItems.filter(function (x) { return !x.delivered; });
      var rvClips = rvPending.reduce(function (acc, x) { return acc + Number(x.finished_shots || 0); }, 0);
      var rvFirst = rvPending[0] || rvItems[0] || null;
      if (rvItems.length > 0) {
        var rvLabel = rvClips > 0 ? ('Review ' + rvClips + ' clip(s)') : ('Review ' + rvItems.length + ' rendered task(s)');
        rows.push(
          '<a class="phone-quick-row" href="' + esc(T.phoneReviewUrl(rvFirst ? rvFirst.task_id : '')) + '" data-page="phone_review"' + (rvFirst ? (' data-task-id="' + esc(rvFirst.task_id) + '"') : '') + '>' +
            '<span class="phone-quick-title">' + esc(rvLabel) + '</span>' +
            '<span class="pill bg-blue-soft">Review</span>' +
          '</a>'
        );
      } else {
        rows.push(
          '<a class="phone-quick-row" href="' + esc(T.phoneReviewUrl()) + '" data-page="phone_review">' +
            '<span class="phone-quick-title">Renders &amp; QC (no clips yet)</span>' +
            '<span class="pill bg-white">Open</span>' +
          '</a>'
        );
      }

      // Other active tasks (excluding featured pending card)
      var priority = {
        running: 1,
        interrupted: 2,
        self_check_failed: 3,
        approved: 4,
        paused: 5,
        draft: 6,
        pending_approval: 7
      };
      var rest = list.filter(function (t) {
        return t && t.id !== focusId && t.status !== 'completed' && t.status !== 'aborted' && t.status !== 'failed';
      }).slice().sort(function (a, b) {
        return (priority[a.status] || 99) - (priority[b.status] || 99);
      }).slice(0, 4);

      rest.forEach(function (t) {
        var stInfo = taskStatusInfo(t.status);
        var toRun = t.status === 'running' || t.status === 'paused' || t.status === 'interrupted';
        var href = toRun ? T.taskUrl(t.id, 'run') : T.phoneApproveUrl(t.id);
        var pageAttr = toRun ? 'task_run' : 'phone_approve';
        rows.push(
          '<a class="phone-quick-row" href="' + esc(href) + '" data-page="' + pageAttr + '" data-task-id="' + esc(t.id) + '">' +
            '<span class="phone-quick-title">' + esc(t.title || ('#' + t.id)) + '</span>' +
            '<span class="pill ' + stInfo.cls + '">' + esc(stInfo.label) + '</span>' +
          '</a>'
        );
      });

      qBox.innerHTML = rows.join('');
      T.fixLinks();
    }

    function loadUsage() {
      return track('/api/usage', T.api('/api/usage')).then(function (u) {
        state.usage = u;
        renderUsage();
      }, function () {});
    }

    function loadLedger() {
      return track('/api/ledger', T.api('/api/ledger')).then(function (l) {
        state.ledger = l;
        renderLedger();
      }, function () {});
    }

    function loadSessions() {
      return track('/api/sessions', T.api('/api/sessions')).then(function (s) {
        state.sessions = s;
        state.sessionsReceivedAtMs = Date.now();
        renderMachineAndSessions();
      }, function (e) {
        if (e && e.body && typeof e.body === 'object' && 'sessions' in e.body) {
          state.sessions = e.body;
          state.sessionsReceivedAtMs = Date.now();
          renderMachineAndSessions();
        }
      });
    }

    function loadTasks() {
      return track('/api/tasks', T.api('/api/tasks')).then(function (d) {
        state.tasks = Array.isArray(d) ? d : ((d && Array.isArray(d.tasks)) ? d.tasks : []);
        state.tasksSummary = (d && d.summary) || null;
        renderMachineAndSessions();
        renderPendingAndQuickList();
      }, function () {
        if (T.isStub) {
          state.tasks = [];
          renderPendingAndQuickList();
        }
      });
    }

    function loadReviewOverview() {
      return T.api('/api/review/overview').then(function (d) {
        state.reviewItems = (d && Array.isArray(d.items)) ? d.items : (Array.isArray(d) ? d : []);
        renderPendingAndQuickList();
      }, function () {
        state.reviewItems = [];
        renderPendingAndQuickList();
      });
    }

    // Button bindings
    var balCard = $('#ph-bal-card');
    if (balCard) {
      balCard.addEventListener('click', function () {
        if (state.balRefreshing) return;
        state.balRefreshing = true;
        var sp = $('#ph-bal-spin');
        if (sp) sp.hidden = false;
        $('#ph-action-error').hidden = true;
        T.api('/api/usage/refresh', { method: 'POST' }).then(function (u) {
          state.usage = u;
          renderUsage();
        }, function (e) {
          showActionError('Balance refresh failed (raw):', e && e.message ? e.message : String(e));
        }).then(function () {
          state.balRefreshing = false;
          if (sp) sp.hidden = true;
        });
      });
    }

    var errClose = $('#ph-action-error-close');
    if (errClose) errClose.addEventListener('click', function () { $('#ph-action-error').hidden = true; });

    var btnPower = $('#ph-btn-power');
    if (btnPower) {
      btnPower.addEventListener('click', function () {
        if (primaryStopTarget && P) {
          P.triggerStopSession(primaryStopTarget, btnPower);
        } else if (P) {
          P.openPowerDialog('G4');
        }
      });
    }

    // Initial load
    loadUsage();
    loadLedger();
    loadSessions();
    loadTasks();
    loadReviewOverview();

    var wantPower = /\/m\/power\/?$/.test(location.pathname) || new URLSearchParams(location.search).get('power') === '1';
    if (P) {
      P.loadPowerState().then(function () {
        if (wantPower && !state.powerAutoOpened) {
          state.powerAutoOpened = true;
          P.openPowerDialog('G4');
        }
      });
    }

    T.subscribe(function (p) {
      if (p.power && P) P.applyPowerPayload(p.power);
      if (p.usage) { state.usage = p.usage; renderUsage(); }
      if (p.sessions) {
        state.sessions = p.sessions;
        state.sessionsReceivedAtMs = Date.now();
        renderMachineAndSessions();
      }
      if (p.tasks_summary) {
        if (Array.isArray(p.tasks_summary.items)) {
          state.tasks = p.tasks_summary.items;
          renderMachineAndSessions();
          renderPendingAndQuickList();
        } else {
          loadTasks();
        }
        loadReviewOverview();
      }
    });

    setInterval(function () {
      renderUsage();
      document.querySelectorAll('[data-since]').forEach(function (el) {
        var iso = el.getAttribute('data-since');
        if (iso) el.textContent = T.since(iso);
      });
    }, 30000);
  }

  // =========================================================================
  // Page 2: Mobile Approval & Launch (phone_approve.html)
  // =========================================================================
  function initApprovePage() {
    initHeaderMeta(null, '#pa-mode-pill');

    var state = {
      tasks: [],
      selectedId: T.parseTaskId(),
      detail: null,
      task: null,
      shots: [],
      selfCheck: null,
      approval: null,
      usage: null,
      powerState: null,
      scBusy: false,
      submitting: false
    };

    function showErr(msg) {
      var box = $('#pa-error');
      if (!box) return;
      if (!msg) { box.hidden = true; return; }
      T.setText('#pa-error-text', msg);
      box.hidden = false;
    }

    function showInfo(msg, cls) {
      var box = $('#pa-info');
      if (!box) return;
      if (!msg) { box.hidden = true; return; }
      box.className = 'banner ' + (cls || 'bg-green-soft');
      T.setText('#pa-info-text', msg);
      box.hidden = false;
    }

    function pickInitialTaskId(list) {
      if (state.selectedId) {
        for (var i = 0; i < list.length; i++) {
          if (list[i] && String(list[i].id) === String(state.selectedId)) return String(list[i].id);
        }
      }
      var order = ['pending_approval', 'draft', 'self_check_failed', 'approved'];
      for (var p = 0; p < order.length; p++) {
        for (var j = 0; j < list.length; j++) {
          if (list[j] && list[j].status === order[p]) return String(list[j].id);
        }
      }
      return list[0] ? String(list[0].id) : null;
    }

    function renderSelector() {
      var sel = $('#pa-task-select');
      var selCard = $('#pa-selector-card');
      var emptyCard = $('#pa-empty-card');
      if (!sel) return;
      if (!state.tasks.length) {
        if (selCard) selCard.hidden = true;
        if (emptyCard) emptyCard.hidden = false;
        $('#pa-task-card').hidden = true;
        $('#pa-approve-card').hidden = true;
        T.setText('#pa-head-sub', 'No tasks');
        return;
      }
      if (selCard) selCard.hidden = false;
      if (emptyCard) emptyCard.hidden = true;
      sel.innerHTML = state.tasks.map(function (t) {
        var meta = taskStatusInfo(t.status);
        return '<option value="' + esc(t.id) + '">' +
          esc((t.title || ('Task #' + t.id)) + ' · ' + meta.label) +
        '</option>';
      }).join('');
      if (state.selectedId) sel.value = String(state.selectedId);
    }

    function renderSelfCheckPills(sc) {
      var box = $('#pa-sc-pills');
      var detailBox = $('#pa-sc-detail');
      if (!box) return;
      var items = (sc && (sc.checks || sc.items)) || null;

      function itemState(c) {
        if (!c) return 'none';
        var st = String(c.status || (c.passed ? 'pass' : 'fail')).toLowerCase();
        if (st === 'pass' || st === 'ok' || st === 'passed') return 'pass';
        if (st === 'warn' || st === 'warning') return 'warn';
        return 'fail';
      }

      if (!items) {
        box.innerHTML =
          '<span class="tag bg-white">Config Pending</span>' +
          '<span class="tag bg-white">Dry Run Pending</span>' +
          '<span class="tag bg-white">Assets Pending</span>';
        if (detailBox) { detailBox.hidden = true; detailBox.innerHTML = ''; }
        return;
      }

      var vcSt = itemState(items.verify_config);
      var sbSt = items.storyboard ? itemState(items.storyboard) : 'pass';
      var cfgSt = (vcSt === 'fail' || sbSt === 'fail') ? 'fail' : ((vcSt === 'pass' && sbSt === 'pass') ? 'pass' : 'none');
      var drySt = itemState(items.dry_run);
      var astSt = itemState(items.assets);

      function tagHtml(name, st, warnText) {
        if (st === 'pass') return '<span class="tag bg-green-soft">' + esc(name) + ' OK</span>';
        if (st === 'warn') return '<span class="tag bg-yellow-soft">' + esc(warnText || (name + ' Warn')) + '</span>';
        if (st === 'fail') return '<span class="tag bg-red-soft">' + esc(name) + ' Fail</span>';
        return '<span class="tag bg-white">' + esc(name) + ' Pending</span>';
      }

      box.innerHTML =
        tagHtml('Config', cfgSt) +
        tagHtml('Dry Run', drySt) +
        tagHtml('Assets', astSt, 'Assets Missing Local');

      if (detailBox) {
        var issues = [];
        ['verify_config', 'dry_run', 'storyboard', 'assets'].forEach(function (k) {
          var it = items[k];
          if (it && (it.status === 'fail' || it.status === 'warn') && (it.detail || it.message)) {
            issues.push('<div><span class="strong">' + esc(k) + ': </span>' + esc(it.detail || it.message) + '</div>');
          }
        });
        var raw = sc.raw_output || sc.log || '';
        if (issues.length || !sc.passed) {
          detailBox.innerHTML =
            '<div class="flat bg-red-soft col g6 small">' +
              issues.join('') +
              (raw ? '<details' + (sc.passed ? '' : ' open') + '><summary>View raw self-check output</summary><div class="mono">' + esc(raw) + '</div></details>' : '') +
            '</div>';
          detailBox.hidden = false;
        } else {
          detailBox.hidden = true;
          detailBox.innerHTML = '';
        }
      }
    }

    function renderTaskDetail() {
      var t = state.task;
      if (!t) return;

      $('#pa-task-card').hidden = false;
      $('#pa-approve-card').hidden = false;

      var stInfo = taskStatusInfo(t.status);
      var pcUrl = T.taskUrl(t.id, 'edit');
      ['#pa-pc-link', '#pa-wide-pc-link'].forEach(function (sel) {
        var a = $(sel);
        if (a) {
          a.setAttribute('href', pcUrl);
          a.setAttribute('data-page', 'task_edit');
          a.setAttribute('data-task-id', String(t.id));
        }
      });

      var sc = state.selfCheck;
      var shaMatch = !!(sc && sc.passed && t.self_check_passed && (!sc.config_sha256 || !t.config_sha256 || sc.config_sha256 === t.config_sha256));
      T.setText('#pa-head-sub', (t.title ? (t.title + ' · ') : ('#' + t.id + ' · ')) + (shaMatch ? 'Self-check passed' : stInfo.label));

      T.setText('#pa-task-title', t.title || ('Task #' + t.id));
      var pill = $('#pa-task-status');
      if (pill) {
        pill.className = 'pill ' + stInfo.cls;
        pill.textContent = stInfo.label;
      }

      var scBtn = $('#pa-btn-selfcheck');
      if (scBtn) {
        scBtn.disabled = state.scBusy || t.status === 'running';
        scBtn.innerHTML = state.scBusy ? '<span class="spin" aria-hidden="true"></span>Running 0-CCU Self-Check...' : 'Run 0-CCU Self-Check';
      }
      renderSelfCheckPills(sc);

      // Shot summary list
      var shotsBox = $('#pa-shots-list');
      if (shotsBox) {
        if (!state.shots.length) {
          shotsBox.innerHTML = '<span class="small sub">No shots</span>';
        } else {
          shotsBox.innerHTML = state.shots.map(function (s, idx) {
            var fr = Number(s.frames || 124);
            var sec = (fr / 24).toFixed(2);
            var dlg = s.dialogue_text || '';
            var desc = s.description || s.shot_id || ('Shot ' + (idx + 1));
            return '<div class="phone-shot-row">' +
              '<div class="col g4 grow">' +
                '<span class="strong">Shot ' + (idx + 1) + ' ' + esc(desc) + '</span>' +
                (dlg ? '<span class="small sub">' + esc(dlg) + '</span>' : '<span class="small sub">(Silent / B-roll)</span>') +
              '</div>' +
              '<span class="tag num">' + esc(fr) + 'f · ' + esc(sec) + 's</span>' +
            '</div>';
          }).join('');
        }
      }

      // Summary box
      var est = pickEstimate(state.detail) || pickEstimate(t) || {};
      var shotCount = est.shot_count || state.shots.length || t.shot_count || 0;
      T.setText('#pa-kv-task', (t.id ? ('#' + t.id + ' · ') : '') + profileLabel(t.profile) + ' · ' + shotCount + ' shots');

      var pTk = (state.powerState && state.powerState.takeover) || null;
      var tTk = (t && t.machine_keepalive) || (state.detail && state.detail.machine_keepalive) || null;
      var tk = (pTk && pTk.takeover_active) ? pTk : ((tTk && tTk.takeover_active) ? tTk : null);
      if (tk) {
        var hhmm = tk.keep_alive_hhmm ? (' (auto-stop at ' + tk.keep_alive_hhmm + ')') : '';
        T.setText('#pa-kv-machine', 'Reuse ' + (tk.session_name || 'current G4') + ', no new boot' + hhmm);
        T.setText('#pa-stop-note', 'Runtime is in keep-alive mode and stays up until its scheduled stop time.');
      } else {
        T.setText('#pa-kv-machine', 'Auto-boot a new G4 runtime');
        T.setText('#pa-stop-note', 'Auto-stops after task completes and verifies zero active sessions.');
      }

      var estMinHtml = est.est_minutes !== undefined && est.est_minutes !== null
        ? (esc(T.num(est.est_minutes, 1)) + T.estTag() + ' min')
        : ('TBD' + T.estTag());
      var estCcuHtml = est.est_ccu !== undefined && est.est_ccu !== null
        ? ('~' + esc(T.num(est.est_ccu)) + T.estTag() + ' CCU')
        : ('TBD' + T.estTag());
      T.setHTML('#pa-kv-est', estMinHtml + ' · ' + estCcuHtml);

      var u = state.usage;
      T.setText('#pa-kv-bal', (u && u.balance_ccu !== null && u.balance_ccu !== undefined) ? (T.num(u.balance_ccu) + ' CCU') : D);

      // Quick cap preset buttons (never pre-fill input!)
      var presets = computeCapPresets(est.est_ccu, 8, 15);
      var btnCapA = $('#pa-cap-p1'), btnCapB = $('#pa-cap-p2');
      if (btnCapA) { btnCapA.textContent = String(presets[0]); btnCapA.setAttribute('data-cap-val', String(presets[0])); }
      if (btnCapB) { btnCapB.textContent = String(presets[1]); btnCapB.setAttribute('data-cap-val', String(presets[1])); }
      T.setText('#pa-cap-hint', 'Suggested ' + presets[0] + '. Caps over 30 ask again. Stops after current shot if reached.');
      T.setText('#pa-footer-note', 'Valid for ' + (t.title || ('#' + t.id)) + ' only, single-use; config edits require re-approval.');

      // Form vs Approved vs Running branch
      var isRunning = t.status === 'running';
      var isApproved = !!(state.approval && !state.approval.consumed && t.status === 'approved');
      var lockBanner = $('#pa-lock-banner');
      var formEl = $('#pa-form');
      var appBox = $('#pa-already-approved');
      var runBox = $('#pa-running-box');

      if (isRunning) {
        if (lockBanner) lockBanner.hidden = true;
        if (formEl) formEl.hidden = true;
        if (appBox) appBox.hidden = true;
        if (runBox) {
          runBox.hidden = false;
          var rvA = $('#pa-go-review-link');
          if (rvA) {
            rvA.setAttribute('href', T.phoneReviewUrl(t.id));
            rvA.setAttribute('data-task-id', String(t.id));
          }
        }
      } else if (isApproved) {
        if (lockBanner) lockBanner.hidden = true;
        if (formEl) formEl.hidden = true;
        if (runBox) runBox.hidden = true;
        if (appBox) {
          appBox.hidden = false;
          T.setHTML('#pa-approved-meta',
            '<div class="kv"><span>Approved Cap</span><span class="num strong">' + esc(T.num(state.approval.ccu_cap)) + ' CCU</span></div>' +
            '<div class="kv"><span>Approved At</span><span class="num">' + esc(T.fullTime(state.approval.approved_at)) + '</span></div>' +
            (state.approval.confirmed_over_30 ? '<div class="small strong">Second confirmation recorded: cap exceeds 30 CCU</div>' : ''));
          var rBtn = $('#pa-btn-run-approved');
          if (rBtn) {
            rBtn.textContent = 'Run Now (Cap ' + T.num(state.approval.ccu_cap) + ')';
            rBtn.disabled = state.submitting;
          }
        }
      } else {
        if (appBox) appBox.hidden = true;
        if (runBox) runBox.hidden = true;
        if (formEl) formEl.hidden = false;
        if (lockBanner) {
          if (!shaMatch) {
            lockBanner.textContent = 'Run and pass "0-CCU Self-Check" above before setting a CCU cap.';
            lockBanner.hidden = false;
          } else {
            lockBanner.hidden = true;
          }
        }
      }

      updateApproveFormState();
      T.fixLinks();
    }

    function updateApproveFormState() {
      var t = state.task;
      var sc = state.selfCheck;
      var shaMatch = !!(t && sc && sc.passed && t.self_check_passed && (!sc.config_sha256 || !t.config_sha256 || sc.config_sha256 === t.config_sha256));

      var capInp = $('#pa-cap');
      var o30Box = $('#pa-over30-box');
      var o30Chk = $('#pa-over30-chk');
      var runBtn = $('#pa-btn-approve-run');
      var onlyBtn = $('#pa-btn-approve-only');
      if (!capInp || !runBtn || !onlyBtn) return;

      var raw = String(capInp.value || '').trim();
      var cap = Number(raw);
      var over30 = !isNaN(cap) && cap > 30;
      if (o30Box) o30Box.hidden = !over30;
      if (!over30 && o30Chk) o30Chk.checked = false;

      // Highlight matching quick cap preset button
      ['#pa-cap-p1', '#pa-cap-p2'].forEach(function (sel) {
        var b = $(sel);
        if (!b) return;
        var pv = b.getAttribute('data-cap-val');
        b.className = 'btn phone-cap-preset' + (raw !== '' && pv === raw ? ' active' : '');
      });

      var capOk = raw !== '' && !isNaN(cap) && cap > 0;
      var over30Ok = !over30 || !!(o30Chk && o30Chk.checked);
      var ready = shaMatch && capOk && over30Ok && !state.submitting;

      capInp.disabled = !shaMatch || state.submitting;
      ['#pa-cap-p1', '#pa-cap-p2'].forEach(function (sel) {
        var b = $(sel);
        if (b) b.disabled = !shaMatch || state.submitting;
      });

      runBtn.disabled = !ready;
      onlyBtn.disabled = !ready;

      if (state.submitting) {
        runBtn.innerHTML = '<span class="spin" aria-hidden="true"></span>Submitting...';
      } else if (!shaMatch) {
        runBtn.textContent = 'Pass 0-CCU Self-Check First';
      } else if (!capOk) {
        runBtn.textContent = 'Enter CCU Cap First';
      } else if (!over30Ok) {
        runBtn.textContent = 'Confirm >30 CCU Cap First';
      } else {
        runBtn.textContent = 'Approve & Run (Cap ' + raw + ')';
      }
    }

    function loadTaskDetail(tid) {
      if (!tid) return Promise.resolve();
      state.selectedId = String(tid);
      return T.api('/api/tasks/' + encodeURIComponent(tid)).then(function (d) {
        showErr('');
        state.detail = d;
        state.task = d.task || d;
        state.shots = d.shots || [];
        state.selfCheck = d.self_check || (state.task && state.task.self_check) || null;
        state.approval = d.approval || (state.task && state.task.approval) || null;
        // Always reset CCU cap and >30 confirmation when switching tasks
        var capInp = $('#pa-cap');
        if (capInp) capInp.value = '';
        var o30Chk = $('#pa-over30-chk');
        if (o30Chk) o30Chk.checked = false;
        renderSelector();
        renderTaskDetail();
      }, function (e) {
        showErr('Failed to load task details (raw): ' + (e && e.message ? e.message : String(e)));
      });
    }

    function submitApproval(alsoRun) {
      if (!state.task || state.submitting) return;
      var raw = String(($('#pa-cap') && $('#pa-cap').value) || '').trim();
      var cap = Number(raw);
      if (!raw || isNaN(cap) || cap <= 0) {
        showErr('Please enter a CCU cap greater than 0.');
        return;
      }
      var over30 = cap > 30;
      var chk = $('#pa-over30-chk');
      var confirmed30 = !!(chk && chk.checked);
      if (over30 && !confirmed30) {
        showErr('Cap exceeds 30 CCU; please check the second confirmation box.');
        return;
      }

      showErr('');
      showInfo('');
      state.submitting = true;
      updateApproveFormState();

      var tid = state.task.id;
      T.api('/api/tasks/' + encodeURIComponent(tid) + '/approve', {
        method: 'POST',
        body: { ccu_cap: cap, confirmed_over_30: confirmed30 }
      }).then(function (res) {
        if (res.task) state.task = res.task;
        state.approval = res.approval || (res.task && res.task.approval) || { ccu_cap: cap, confirmed_over_30: confirmed30 };
        if (!alsoRun) {
          state.submitting = false;
          showInfo('Approved and queued (Cap ' + T.num(cap) + ' CCU). Run it later or on boot.', 'bg-green-soft');
          loadAll();
          return;
        }
        return T.api('/api/tasks/' + encodeURIComponent(tid) + '/run', {
          method: 'POST',
          body: {}
        }).then(function () {
          state.submitting = false;
          showInfo('Approved (Cap ' + T.num(cap) + ' CCU) and run started!', 'bg-green-soft');
          loadAll();
        });
      }).catch(function (e) {
        state.submitting = false;
        showErr((alsoRun ? 'Approve or run failed (raw): ' : 'Approval failed (raw): ') + (e && e.message ? e.message : String(e)));
        updateApproveFormState();
      });
    }

    function loadAll() {
      var pTasks = T.api('/api/tasks').then(function (d) {
        state.tasks = Array.isArray(d) ? d : ((d && Array.isArray(d.tasks)) ? d.tasks : []);
        state.selectedId = pickInitialTaskId(state.tasks);
        renderSelector();
        if (state.selectedId) return loadTaskDetail(state.selectedId);
      }, function (e) {
        showErr('Failed to load task list (raw): ' + (e && e.message ? e.message : String(e)));
      });
      T.api('/api/usage').then(function (u) { state.usage = u; renderTaskDetail(); }, function () {});
      T.api('/api/power/state').then(function (p) { state.powerState = p; renderTaskDetail(); }, function () {});
      return pTasks;
    }

    // Event bindings
    var errClose = $('#pa-error-close');
    if (errClose) errClose.addEventListener('click', function () { showErr(''); });

    var sel = $('#pa-task-select');
    if (sel) {
      sel.addEventListener('change', function () {
        var nextId = sel.value;
        if (!nextId) return;
        showErr('');
        showInfo('');
        if (!T.isStub) {
          try { history.replaceState(null, '', T.phoneApproveUrl(nextId)); } catch (_) {}
        }
        loadTaskDetail(nextId);
      });
    }

    var scBtn = $('#pa-btn-selfcheck');
    if (scBtn) {
      scBtn.addEventListener('click', function () {
        if (!state.task || state.scBusy) return;
        showErr('');
        showInfo('');
        state.scBusy = true;
        renderTaskDetail();
        T.api('/api/tasks/' + encodeURIComponent(state.task.id) + '/self-check', {
          method: 'POST',
          body: {}
        }).then(function (res) {
          state.scBusy = false;
          state.selfCheck = res.self_check || res;
          if (res.task) state.task = res.task;
          if (state.selfCheck && state.selfCheck.passed) {
            showInfo('0-CCU self-check passed! Enter a CCU cap to launch.', 'bg-green-soft');
          } else {
            showErr('0-CCU self-check failed. Review error details below.');
          }
          renderTaskDetail();
        }, function (e) {
          state.scBusy = false;
          showErr('Self-check failed (raw): ' + (e && e.message ? e.message : String(e)));
          renderTaskDetail();
        });
      });
    }

    var capInp = $('#pa-cap');
    if (capInp) {
      capInp.value = '';
      capInp.addEventListener('input', updateApproveFormState);
    }
    var o30Chk = $('#pa-over30-chk');
    if (o30Chk) {
      o30Chk.checked = false;
      o30Chk.addEventListener('change', updateApproveFormState);
    }
    ['#pa-cap-p1', '#pa-cap-p2'].forEach(function (selBtn) {
      var b = $(selBtn);
      if (b) {
        b.addEventListener('click', function () {
          var v = b.getAttribute('data-cap-val');
          if (capInp && v) {
            capInp.value = v;
            updateApproveFormState();
          }
        });
      }
    });

    var formEl = $('#pa-form');
    if (formEl) {
      formEl.addEventListener('submit', function (ev) {
        ev.preventDefault();
        submitApproval(true);
      });
    }
    var onlyBtn = $('#pa-btn-approve-only');
    if (onlyBtn) {
      onlyBtn.addEventListener('click', function () { submitApproval(false); });
    }

    var runAppBtn = $('#pa-btn-run-approved');
    if (runAppBtn) {
      runAppBtn.addEventListener('click', function () {
        if (!state.task || state.submitting) return;
        showErr('');
        showInfo('');
        state.submitting = true;
        renderTaskDetail();
        T.api('/api/tasks/' + encodeURIComponent(state.task.id) + '/run', {
          method: 'POST',
          body: {}
        }).then(function () {
          state.submitting = false;
          showInfo('Run started!', 'bg-green-soft');
          loadAll();
        }, function (e) {
          state.submitting = false;
          showErr('Failed to start run (raw): ' + (e && e.message ? e.message : String(e)));
          renderTaskDetail();
        });
      });
    }

    var revBtn = $('#pa-btn-revoke');
    if (revBtn) {
      revBtn.addEventListener('click', function () {
        if (!state.task || state.submitting) return;
        showErr('');
        showInfo('');
        state.submitting = true;
        renderTaskDetail();
        T.api('/api/tasks/' + encodeURIComponent(state.task.id) + '/revoke-approval', {
          method: 'POST',
          body: {}
        }).then(function () {
          state.submitting = false;
          showInfo('Approval revoked. You can set a new CCU cap.', 'bg-yellow-soft');
          loadTaskDetail(state.task.id);
        }, function (e) {
          state.submitting = false;
          showErr('Revoke failed (raw): ' + (e && e.message ? e.message : String(e)));
          renderTaskDetail();
        });
      });
    }

    // ---------------- Mobile Image Gen Batch Budget Approval & Launch
    var batchState = {
      mode: (location.hash === '#batches' || new URLSearchParams(location.search).get('tab') === 'batches') ? 'batches' : 'tasks',
      batches: [],
      capByBatch: {},
      over30ByBatch: {},
      busyBatchId: ''
    };

    function syncApproveModeUI() {
      document.querySelectorAll('[data-pa-mode]').forEach(function (b) {
        b.className = 'pm-mode-btn' + (b.getAttribute('data-pa-mode') === batchState.mode ? ' active' : '');
      });
      var tWrap = $('#pa-tasks-mode-wrap');
      var bWrap = $('#pa-batches-mode-wrap');
      if (tWrap) tWrap.hidden = (batchState.mode !== 'tasks');
      if (bWrap) bWrap.hidden = (batchState.mode !== 'batches');
    }

    function renderStudioBatches() {
      var listBox = $('#pa-batches-list');
      var cntSpan = $('#pa-batch-cnt');
      var actionable = (batchState.batches || []).filter(function (b) {
        var st = String((b && b.status) || '').toLowerCase();
        return st !== 'completed' && st !== 'cancelled';
      });
      if (cntSpan) cntSpan.textContent = actionable.length ? ('(' + actionable.length + ')') : '';
      if (!listBox) return;

      if (!batchState.batches.length) {
        listBox.innerHTML =
          '<span class="strong">No pending Image Gen batches</span>' +
          '<span class="small sub">Create an Image Gen batch in Assets &amp; Cloud Storage or 2D Canvas on desktop.</span>' +
          '<a class="btn bg-yellow phone-btn-full" href="/assets" data-page="assets">Open Assets &amp; Studio</a>';
        T.fixLinks();
        return;
      }

      listBox.innerHTML = batchState.batches.slice(0, 12).map(function (b) {
        var bid = String(b.batch_id || b.id || '');
        var st = String(b.status || 'draft').toLowerCase();
        var items = Array.isArray(b.items) ? b.items : [];
        var firstIt = items[0] || {};
        var sizeStr = (firstIt.width && firstIt.height) ? (firstIt.width + '×' + firstIt.height) : '1440×2560';
        var est = b.estimate || {};
        var estMin = est.est_minutes !== undefined ? est.est_minutes : 3.5;
        var estCcu = est.est_ccu !== undefined ? est.est_ccu : 0.65;
        var curCap = batchState.capByBatch[bid] || '';
        var over30 = Number(curCap) > 30;
        var isBusy = batchState.busyBatchId === bid;

        var actionBlock = '';
        if (st === 'running') {
          actionBlock = '<div class="banner bg-yellow-soft small"><span class="spin" aria-hidden="true"></span>Generating... Open "Review -> Images ★" to view outputs.</div>';
        } else if (st === 'completed') {
          actionBlock = '<a class="btn bg-green-soft phone-btn-full" href="/m/review#studio" data-page="phone_review">Completed · Pick Final ★</a>';
        } else if (st === 'approved') {
          actionBlock = '<button type="button" class="btn bg-green phone-btn-hero" data-pa-b-run="' + esc(bid) + '"' + (isBusy ? ' disabled' : '') + '>' +
            (isBusy ? 'Starting...' : 'Approved · Run Batch Now') + '</button>';
        } else {
          actionBlock =
            '<div class="col g6">' +
              '<label class="lab-sm" for="pa-bcap-' + esc(bid) + '">Batch CCU cap (required, empty by default)</label>' +
              '<div class="phone-cap-row">' +
                '<input id="pa-bcap-' + esc(bid) + '" class="input pa-batch-cap-inp" data-bid="' + esc(bid) + '" type="number" min="0.1" step="0.1" value="' + esc(curCap) + '" placeholder="Enter cap">' +
                '<button type="button" class="btn phone-cap-preset" data-pa-bpreset="1.5" data-bid="' + esc(bid) + '">1.5</button>' +
                '<button type="button" class="btn phone-cap-preset" data-pa-bpreset="3.0" data-bid="' + esc(bid) + '">3.0</button>' +
              '</div>' +
              '<div class="cap-warn-box"' + (over30 ? '' : ' hidden') + '>' +
                '<span class="strong small">Cap exceeds 30 CCU — please confirm:</span>' +
                '<label class="phone-check-row"><input type="checkbox" class="pa-batch-o30-chk" data-bid="' + esc(bid) + '"><span>Confirm &gt;30 CCU</span></label>' +
              '</div>' +
              '<button type="button" class="btn bg-green phone-btn-hero" data-pa-b-approve-run="' + esc(bid) + '"' + (isBusy ? ' disabled' : '') + '>' +
                (isBusy ? 'Submitting...' : 'Approve Cap &amp; Run Batch') + '</button>' +
            '</div>';
        }

        return '<article class="flat col g8">' +
          '<div class="wrap between g8">' +
            '<span class="strong">' + esc(b.title || ('Image Batch ' + bid)) + '</span>' +
            '<span class="pill bg-yellow-soft">' + esc(st) + '</span>' +
          '</div>' +
          '<span class="small sub">' + esc(items.length || 1) + ' item(s) · ' + esc(sizeStr) + ' · ~<span class="num">' + esc(T.num(estMin, 1)) + '</span>' + T.estTag() + ' min / <span class="num">' + esc(T.num(estCcu, 2)) + '</span>' + T.estTag() + ' CCU</span>' +
          actionBlock +
        '</article>';
      }).join('');

      listBox.querySelectorAll('.pa-batch-o30-chk').forEach(function (chk) {
        chk.checked = !!batchState.over30ByBatch[chk.getAttribute('data-bid')];
      });
      T.fixLinks();
    }

    function loadStudioBatches() {
      if (T.isStub) { renderStudioBatches(); return Promise.resolve(); }
      return T.api('/api/studio/batches').then(function (d) {
        batchState.batches = (d && Array.isArray(d.batches)) ? d.batches : [];
        renderStudioBatches();
      }, function () {
        renderStudioBatches();
      });
    }

    document.querySelectorAll('[data-pa-mode]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        batchState.mode = btn.getAttribute('data-pa-mode') || 'tasks';
        syncApproveModeUI();
      });
    });

    var batchesListEl = $('#pa-batches-list');
    if (batchesListEl) {
      batchesListEl.addEventListener('input', function (ev) {
        if (ev.target && ev.target.classList.contains('pa-batch-cap-inp')) {
          var bid = ev.target.getAttribute('data-bid');
          batchState.capByBatch[bid] = ev.target.value;
          var art = ev.target.closest('article');
          var warn = art ? art.querySelector('.cap-warn-box') : null;
          if (warn) warn.hidden = !(Number(ev.target.value) > 30);
        }
      });
      batchesListEl.addEventListener('change', function (ev) {
        if (ev.target && ev.target.classList.contains('pa-batch-o30-chk')) {
          batchState.over30ByBatch[ev.target.getAttribute('data-bid')] = !!ev.target.checked;
        }
      });
      batchesListEl.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('button') : null;
        if (!btn) return;
        if (btn.hasAttribute('data-pa-bpreset')) {
          var pBid = btn.getAttribute('data-bid');
          batchState.capByBatch[pBid] = btn.getAttribute('data-pa-bpreset');
          renderStudioBatches();
          return;
        }
        if (btn.hasAttribute('data-pa-b-run')) {
          var rBid = btn.getAttribute('data-pa-b-run');
          batchState.busyBatchId = rBid;
          renderStudioBatches();
          T.api('/api/studio/batches/' + encodeURIComponent(rBid) + '/run', { method: 'POST', body: { reuse_session: true } }).then(function () {
            batchState.busyBatchId = '';
            showInfo('Image batch started!', 'bg-green-soft');
            loadStudioBatches();
          }, function (e) {
            batchState.busyBatchId = '';
            showErr('Failed to start image batch (raw): ' + (e && e.message ? e.message : String(e)));
            renderStudioBatches();
          });
          return;
        }
        if (btn.hasAttribute('data-pa-b-approve-run')) {
          var aBid = btn.getAttribute('data-pa-b-approve-run');
          var rawCap = String(batchState.capByBatch[aBid] || '').trim();
          var numCap = Number(rawCap);
          if (!rawCap || isNaN(numCap) || numCap <= 0) {
            showErr('Please enter a batch CCU cap greater than 0.');
            return;
          }
          var o30 = numCap > 30;
          var c30 = !!batchState.over30ByBatch[aBid];
          if (o30 && !c30) {
            showErr('CCU cap exceeds 30; please check the second confirmation box.');
            return;
          }
          batchState.busyBatchId = aBid;
          renderStudioBatches();
          T.api('/api/studio/batches/' + encodeURIComponent(aBid) + '/approve', {
            method: 'POST',
            body: { ccu_cap: numCap, confirmed_over_30: c30 }
          }).then(function () {
            return T.api('/api/studio/batches/' + encodeURIComponent(aBid) + '/run', {
              method: 'POST',
              body: { reuse_session: true }
            });
          }).then(function () {
            batchState.busyBatchId = '';
            delete batchState.capByBatch[aBid];
            showInfo('Approved (Cap ' + T.num(numCap) + ' CCU) and image batch started!', 'bg-green-soft');
            loadStudioBatches();
          }).catch(function (e) {
            batchState.busyBatchId = '';
            showErr('Batch approve or launch failed (raw): ' + (e && e.message ? e.message : String(e)));
            renderStudioBatches();
          });
        }
      });
    }

    syncApproveModeUI();
    loadAll();
    loadStudioBatches();
    T.subscribe(function (p) {
      if (p.power && p.power.takeover) {
        state.powerState = p.power;
        renderTaskDetail();
      }
      if (p.usage) {
        state.usage = p.usage;
        renderTaskDetail();
      }
      if (p.studio) {
        loadStudioBatches();
      }
    });
  }

  // =========================================================================
  // Page 3: Mobile Shot Review (phone_review.html)
  // =========================================================================
  function initReviewPage() {
    initHeaderMeta(null, '#pr-mode-pill');

    var rrDlg = $('#pr-reroll-dialog');
    var zoomDlg = $('#pr-zoom-dialog');
    enableDialogLightDismiss(rrDlg);
    enableDialogLightDismiss(zoomDlg);

    var state = {
      overviewItems: [],
      taskId: T.parseTaskId(),
      qcData: null,
      shotIdx: 0,
      selectedTakeByShot: {},
      busyChecks: false,
      busyFinalize: false,
      busyDeliver: false,
      shotMsg: null,
      shotMsgCls: 'bg-red-soft',
      rr: {
        shotId: null,
        reasonType: 'seed_only',
        defectClass: 'hard_defect',
        fixNote: '',
        newPrompt: '',
        refImageName: '',
        refImageFile: null,
        submitting: false,
        err: ''
      }
    };

    function showErr(msg) {
      var box = $('#pr-error');
      if (!box) return;
      if (!msg) { box.hidden = true; return; }
      T.setText('#pr-error-text', msg);
      box.hidden = false;
    }

    function showInfo(msg, cls) {
      var box = $('#pr-info');
      if (!box) return;
      if (!msg) { box.hidden = true; return; }
      box.className = 'banner ' + (cls || 'bg-green-soft');
      T.setText('#pr-info-text', msg);
      box.hidden = false;
    }

    function pickInitialReviewTaskId(items) {
      if (state.taskId) return String(state.taskId);
      for (var i = 0; i < items.length; i++) {
        if (items[i] && !items[i].delivered && !items[i].delivery_ready) return String(items[i].task_id);
      }
      for (var j = 0; j < items.length; j++) {
        if (items[j] && !items[j].delivered) return String(items[j].task_id);
      }
      return items[0] ? String(items[0].task_id) : null;
    }

    function pickFirstPendingShotIdx(shots) {
      for (var i = 0; i < shots.length; i++) {
        if (shots[i] && !shots[i].finalized && shots[i].in_target_scope !== false) return i;
      }
      return 0;
    }

    function currentShot() {
      var shots = (state.qcData && Array.isArray(state.qcData.shots)) ? state.qcData.shots : [];
      if (!shots.length) return null;
      if (state.shotIdx < 0 || state.shotIdx >= shots.length) state.shotIdx = 0;
      return shots[state.shotIdx];
    }

    function pickActiveTake(shot) {
      if (!shot) return null;
      var takes = Array.isArray(shot.takes) ? shot.takes : [];
      if (!takes.length) return null;
      var targetId = state.selectedTakeByShot[shot.shot_id] || shot.selected_shot_run_id;
      if (targetId) {
        for (var i = 0; i < takes.length; i++) {
          if (takes[i] && String(takes[i].shot_run_id) === String(targetId)) return takes[i];
        }
      }
      for (var j = 0; j < takes.length; j++) {
        if (takes[j] && (takes[j].is_selected || takes[j].is_current || takes[j].is_latest)) return takes[j];
      }
      return takes[0];
    }

    function badgeInfo(checkObj, okText, warnText, isColorDrift) {
      if (!checkObj || checkObj.status === 'na' || checkObj.status === 'skipped' || checkObj.status === 'unknown') {
        return { cls: 'is-na', text: (checkObj && checkObj.label) || (okText + ' (N/A)') };
      }
      var st = String(checkObj.status || '').toLowerCase();
      var warnFlag = !!checkObj.drift_warn || st === 'warn' || st === 'warning';
      var failFlag = checkObj.ok === false || st === 'fail' || st === 'failed' || st === 'error';
      if (isColorDrift && (warnFlag || failFlag)) {
        return { cls: 'is-warn', text: checkObj.label || 'Color drift' };
      }
      if (failFlag) return { cls: 'is-fail', text: checkObj.label || warnText };
      if (warnFlag) return { cls: 'is-warn', text: checkObj.label || warnText };
      return { cls: 'is-ok', text: checkObj.label || okText };
    }

    function renderTaskBar() {
      var bar = $('#pr-task-bar');
      var sel = $('#pr-task-select');
      if (!bar || !sel) return;
      var items = state.overviewItems || [];
      if (!items.length) {
        bar.hidden = true;
        return;
      }
      sel.innerHTML = items.map(function (it) {
        var tag = it.delivered ? 'Delivered' : (it.delivery_ready ? 'Ready' : ('Final ' + (it.finalized_shots || 0) + '/' + (it.total_shots || 0)));
        return '<option value="' + esc(it.task_id) + '">' + esc((it.title || ('#' + it.task_id)) + ' · ' + tag) + '</option>';
      }).join('');
      if (state.taskId) sel.value = String(state.taskId);
      bar.hidden = items.length <= 1;
    }

    function renderReviewPage() {
      var d = state.qcData;
      var pcHref = state.taskId ? T.taskUrl(state.taskId, 'run') : '/review';
      var pcPage = state.taskId ? 'task_run' : 'review';
      ['#pr-pc-link', '#pr-wide-pc-link'].forEach(function (sel) {
        var a = $(sel);
        if (a) {
          a.setAttribute('href', pcHref);
          a.setAttribute('data-page', pcPage);
          if (state.taskId) a.setAttribute('data-task-id', String(state.taskId));
        }
      });

      if (!d || !Array.isArray(d.shots) || !d.shots.length) {
        $('#pr-empty').hidden = false;
        $('#pr-shot-stage').hidden = true;
        $('#pr-delivery-card').hidden = true;
        $('#pr-bill-card').hidden = true;
        T.setText('#pr-head-title', (d && d.title) || 'Shot Review');
        T.setText('#pr-head-sub', 'No rendered shots');
        T.fixLinks();
        return;
      }

      $('#pr-empty').hidden = true;
      $('#pr-shot-stage').hidden = false;

      var shots = d.shots;
      var s = currentShot();
      var take = pickActiveTake(s);

      // Header copy
      T.setText('#pr-head-title', d.title || ('Task #' + d.task_id));
      var runningShot = null;
      for (var ri = 0; ri < shots.length; ri++) {
        if (shots[ri] && (shots[ri].status === 'running' || shots[ri].status === 'downloading')) {
          runningShot = shots[ri];
          break;
        }
      }
      var subTxt = 'Shot ' + (state.shotIdx + 1) + ' of ' + shots.length;
      if (runningShot) subTxt += ' · Running Shot ' + (runningShot.shot_index || (shots.indexOf(runningShot) + 1));
      T.setText('#pr-head-sub', subTxt);

      // Left: video player
      var vBox = $('#pr-video-box');
      if (vBox) {
        var videoUrl = take ? (take.media_9x16_url || take.raw_url || (take.shot_run_id ? ('/api/tasks/' + encodeURIComponent(state.taskId) + '/media/' + encodeURIComponent(take.shot_run_id) + '/9x16') : '')) : '';
        if (videoUrl) {
          var existingVid = vBox.querySelector('video');
          if (!existingVid || existingVid.getAttribute('src') !== videoUrl) {
            vBox.innerHTML = '<video controls playsinline preload="metadata" src="' + esc(videoUrl) + '"></video>';
          }
        } else {
          var isGen = s.status === 'running' || s.status === 'downloading';
          vBox.innerHTML = '<div class="video-placeholder">' +
            (isGen ? '<span class="spin" aria-hidden="true"></span><span>Generating...</span>' : '<span>No clip yet</span>') +
          '</div>';
        }
      }

      // Media metadata
      if (take) {
        var sec = take.duration_sec || (take.frames ? take.frames / (take.fps || 24) : null);
        var metaParts = ['Shot ' + (state.shotIdx + 1)];
        if (sec) metaParts.push(Number(sec).toFixed(2) + 's');
        if (take.frames) metaParts.push(take.frames + 'f');
        T.setText('#pr-media-meta', metaParts.join(' · '));
      } else {
        T.setText('#pr-media-meta', 'Shot ' + (state.shotIdx + 1) + ' · Pending');
      }

      // Multi-take switch pills
      var takes = Array.isArray(s.takes) ? s.takes : [];
      var takeTabs = $('#pr-take-tabs');
      if (takeTabs) {
        if (takes.length > 0) {
          takeTabs.innerHTML = takes.map(function (tk, i) {
            var isAct = take && String(take.shot_run_id) === String(tk.shot_run_id);
            var ver = tk.version !== undefined && tk.version !== null ? tk.version : (takes.length - i);
            var label = 'v' + ver + (tk.is_selected ? ' Final' : (tk.is_latest && takes.length > 1 ? ' New' : ''));
            return '<button type="button" class="take-tab' + (isAct ? ' active' : '') + '" data-take-id="' + esc(tk.shot_run_id) + '">' + esc(label) + '</button>';
          }).join('');
        } else {
          takeTabs.innerHTML = '';
        }
      }

      // Raw download link
      var dlA = $('#pr-dl-link');
      if (dlA) {
        var dlUrl = '';
        if (take) {
          if (take.has_raw && take.raw_url) dlUrl = take.raw_url + (take.raw_url.indexOf('?') >= 0 ? '&' : '?') + 'download=1';
          else if (take.download_9x16_url) dlUrl = take.download_9x16_url;
          else if (take.media_9x16_url) dlUrl = take.media_9x16_url + (take.media_9x16_url.indexOf('?') >= 0 ? '&' : '?') + 'download=1';
        }
        if (dlUrl) {
          dlA.setAttribute('href', dlUrl);
          dlA.hidden = false;
        } else {
          dlA.hidden = true;
        }
      }

      // Right: shot info & 4 automated QC badges
      T.setText('#pr-shot-title', s.title || ('Shot ' + (s.shot_id || (state.shotIdx + 1))));
      var stBadge = $('#pr-shot-status');
      if (stBadge) {
        if (s.finalized || s.status === 'finalized') {
          stBadge.className = 'pill bg-green';
          stBadge.textContent = 'Finalized';
        } else if (s.status === 'running' || s.status === 'downloading') {
          stBadge.className = 'pill bg-yellow';
          stBadge.textContent = 'Rendering';
        } else if (s.status === 'failed' || s.status === 'qc_failed') {
          stBadge.className = 'pill bg-red';
          stBadge.textContent = 'Failed';
        } else if (take) {
          var checks = take.qc_checks || {};
          var okCore = checks.frames_res && checks.frames_res.ok !== false && checks.subtitle && checks.subtitle.ok !== false && checks.audio_truncation && checks.audio_truncation.ok !== false;
          stBadge.className = 'pill ' + (okCore ? 'bg-green' : 'bg-pink');
          stBadge.textContent = okCore ? 'QC Pass' : 'Needs Review';
        } else {
          stBadge.className = 'pill bg-white';
          stBadge.textContent = 'Queued';
        }
      }
      T.setText('#pr-shot-dialogue', s.dialogue || '(Silent shot, no dialogue)');

      var qBadges = $('#pr-qc-badges');
      if (qBadges) {
        if (!take) {
          qBadges.innerHTML = '<span class="qc-badge is-na">Auto QC pending render</span>';
        } else {
          var ck = take.qc_checks || {};
          var bs = [
            badgeInfo(ck.frames_res, 'Frames & Res OK', 'Frames/Res Issue', false),
            badgeInfo(ck.subtitle, 'No Burned Subs', 'Possible Burned Subs', false),
            badgeInfo(ck.audio_truncation, 'Audio Intact', 'Audio Truncated', false),
            badgeInfo(take.color_drift || ck.color_drift, 'Color OK', 'Color Drift', true)
          ];
          qBadges.innerHTML = bs.map(function (b) {
            return '<span class="qc-badge ' + b.cls + '">' + esc(b.text) + '</span>';
          }).join('');
        }
      }

      // Human verification checkboxes (controlled via DOM .checked only)
      var hc = s.human_checks || {};
      var lipEl = $('#pr-lip'), toneEl = $('#pr-tone'), moveEl = $('#pr-move');
      var hasTake = !!take;
      if (lipEl) { lipEl.checked = !!hc.lip_sync; lipEl.disabled = !hasTake; }
      if (toneEl) { toneEl.checked = !!hc.tone_emotion; toneEl.disabled = !hasTake; }
      if (moveEl) { moveEl.checked = !!hc.motion_feel; moveEl.disabled = !hasTake; }
      var allChecked = !!(hc.lip_sync && hc.tone_emotion && hc.motion_feel);
      T.setText('#pr-hc-hint', state.busyChecks ? 'Saving...' : (allChecked ? 'All 3 checked' : 'Check all to finalize'));

      // Per-shot message banner
      var msgBox = $('#pr-shot-msg');
      if (msgBox) {
        if (state.shotMsg) {
          msgBox.className = 'banner ' + (state.shotMsgCls || 'bg-red-soft');
          msgBox.textContent = state.shotMsg;
          msgBox.hidden = false;
        } else {
          msgBox.hidden = true;
        }
      }

      // Finalize & Reroll buttons
      var finBtn = $('#pr-btn-finalize');
      var rrBtn = $('#pr-btn-reroll');
      var rem = (s.rerolls_remaining !== undefined && s.rerolls_remaining !== null) ? Number(s.rerolls_remaining) : 0;
      var isFinalCurrent = !!(s.finalized && take && String(s.selected_shot_run_id) === String(take.shot_run_id));
      if (finBtn) {
        finBtn.disabled = !hasTake || state.busyFinalize;
        finBtn.innerHTML = state.busyFinalize
          ? '<span class="spin" aria-hidden="true"></span>Finalizing...'
          : (isFinalCurrent ? 'Finalized (Current)' : 'Finalize');
      }
      if (rrBtn) {
        var canReroll = rem > 0 && s.status !== 'running' && s.status !== 'downloading';
        rrBtn.disabled = !canReroll;
        rrBtn.textContent = rem <= 0 ? 'Limit Reached' : 'Reroll';
      }

      // Prev / Next shot navigation
      var prevBtn = $('#pr-btn-prev');
      var nextBtn = $('#pr-btn-next');
      if (prevBtn) prevBtn.disabled = state.shotIdx <= 0;
      if (nextBtn) {
        var nextPendingIdx = -1;
        for (var ni = state.shotIdx + 1; ni < shots.length; ni++) {
          if (shots[ni] && !shots[ni].finalized) { nextPendingIdx = ni; break; }
        }
        if (nextPendingIdx < 0) {
          for (var nj = 0; nj < state.shotIdx; nj++) {
            if (shots[nj] && !shots[nj].finalized) { nextPendingIdx = nj; break; }
          }
        }
        if (state.shotIdx < shots.length - 1) {
          nextBtn.disabled = false;
          if (nextPendingIdx === state.shotIdx + 1) {
            nextBtn.textContent = 'Next (Shot ' + (state.shotIdx + 2) + ' pending)';
          } else if (nextPendingIdx >= 0) {
            nextBtn.textContent = 'Next (Shot ' + (nextPendingIdx + 1) + ' pending)';
          } else {
            nextBtn.textContent = 'Next (Shot ' + (state.shotIdx + 2) + ')';
          }
          nextBtn.setAttribute('data-jump-idx', String(state.shotIdx + 1));
        } else if (nextPendingIdx >= 0) {
          nextBtn.disabled = false;
          nextBtn.textContent = 'Jump Shot ' + (nextPendingIdx + 1);
          nextBtn.setAttribute('data-jump-idx', String(nextPendingIdx));
        } else {
          nextBtn.disabled = true;
          nextBtn.textContent = 'All Reviewed';
        }
      }

      T.setText('#pr-reroll-hint', 'Reroll asks for a reason: edit prompt, swap ref, or new seed. ' + rem + ' reroll(s) left.');

      renderDeliveryAndBill();
      T.fixLinks();
    }

    function renderDeliveryAndBill() {
      var d = state.qcData;
      var delCard = $('#pr-delivery-card');
      var delBtn = $('#pr-btn-deliver');
      var delHint = $('#pr-deliver-hint');
      var btBadge = $('#pr-bt709-badge');
      var delRes = $('#pr-delivery-result');
      var billCard = $('#pr-bill-card');
      if (!d) return;

      var sum = d.summary || {};
      var del = d.delivery || {};
      var allFin = !!(sum.all_finalized || del.can_deliver);
      var pendingCnt = Number(sum.pending_review_shots || 0);

      if (delCard && delBtn) {
        delCard.hidden = false;
        delBtn.disabled = state.busyDeliver || !allFin;
        if (state.busyDeliver) {
          delBtn.innerHTML = '<span class="spin" aria-hidden="true"></span>Assembling &amp; transcoding BT.709...';
        } else {
          delBtn.textContent = del.delivered
            ? 'Re-Assemble & Deliver (BT.709)'
            : (allFin ? 'All Finalized · Assemble & Deliver (BT.709)' : ((pendingCnt > 0 ? pendingCnt : 'Some') + ' shot(s) left to finalize'));
        }
        if (btBadge) btBadge.hidden = !(del.delivered && del.bt709_verified);
        if (delHint) {
          if (del.delivered) {
            delHint.textContent = 'Delivery master generated' + (del.created_at ? (' · ' + T.fullTime(del.created_at)) : '') + '.';
          } else if (allFin) {
            delHint.textContent = 'All target shots finalized! Tap below to assemble & deliver BT.709 master.';
          } else {
            delHint.textContent = 'Finalize all target shots to unlock assembly and delivery.';
          }
        }
        if (delRes) {
          if (!del.delivered) {
            delRes.hidden = true;
            delRes.innerHTML = '';
          } else {
            var dlHref = del.final_9x16_download_url || (del.final_9x16_url ? (del.final_9x16_url + (del.final_9x16_url.indexOf('?') >= 0 ? '&' : '?') + 'download=1') : '');
            delRes.innerHTML = '<div class="delivery-media-grid">' +
              (del.final_9x16_url
                ? '<div class="delivery-player-card">' +
                    '<div class="wrap between g8"><span class="strong">9:16 Delivery Master</span>' +
                      (del.bt709_verified ? '<span class="pill bg-green">BT.709</span>' : '') +
                    '</div>' +
                    '<div class="delivery-video-wrap"><video controls preload="metadata" playsinline src="' + esc(del.final_9x16_url) + '"></video></div>' +
                    (dlHref ? '<a class="btn bg-green phone-btn-full" href="' + esc(dlHref) + '" download>Download 9:16 Master</a>' : '') +
                  '</div>'
                : '') +
              (del.preview_url
                ? '<div class="delivery-player-card">' +
                    '<div class="wrap between g8"><span class="strong">Full Preview</span><span class="tag">Draft</span></div>' +
                    '<div class="delivery-video-wrap"><video controls preload="metadata" playsinline src="' + esc(del.preview_url) + '"></video></div>' +
                  '</div>'
                : '') +
              (del.contact_sheet_url
                ? '<div class="delivery-player-card">' +
                    '<div class="wrap between g8"><span class="strong">Contact Sheet</span><span class="tag">Tap to zoom</span></div>' +
                    '<button type="button" class="contact-sheet-btn" data-zoom-cs="' + esc(del.contact_sheet_url) + '">' +
                      '<img src="' + esc(del.contact_sheet_url) + '" alt="Contact sheet" loading="lazy">' +
                    '</button>' +
                  '</div>'
                : '') +
            '</div>';
            delRes.hidden = false;
          }
        }
      }

      // Task bill summary
      var b = d.bill || null;
      if (billCard) {
        if (!b) {
          billCard.hidden = true;
        } else {
          billCard.hidden = false;
          var bTag = $('#pr-bill-tag');
          if (bTag) {
            bTag.className = 'tag ' + (b.bill_pending_stop ? 'bg-yellow' : (b.actual_ccu_is_estimate ? 'bg-pink-soft' : 'bg-green-soft'));
            bTag.textContent = b.bill_pending_stop ? 'Pending Stop' : (b.actual_ccu_is_estimate ? 'Keep-Alive Est.' : 'Measured');
          }
          var capTxt = (b.ccu_cap !== null && b.ccu_cap !== undefined) ? (T.num(b.ccu_cap) + ' CCU') : 'Unset';
          var estHtml = (b.estimated_ccu !== null && b.estimated_ccu !== undefined)
            ? (T.numEst(b.estimated_ccu, b.estimated_is_estimate !== false) + ' CCU')
            : D;
          var actualHtml = (b.bill_pending_stop || b.actual_ccu === null || b.actual_ccu === undefined)
            ? '<span class="pill bg-yellow">After stop</span>'
            : (T.numEst(b.actual_ccu, !!b.actual_ccu_is_estimate) + ' CCU');
          var unitHtml = b.bill_pending_stop
            ? 'After stop'
            : ((b.unit_cost_per_shot !== null && b.unit_cost_per_shot !== undefined) ? (T.numEst(b.unit_cost_per_shot, !!b.unit_cost_is_estimate) + ' CCU/shot') : D);

          T.setHTML('#pr-bill-body',
            '<div class="kv"><span>Cap / Est.</span><span><strong class="num">' + esc(capTxt) + '</strong> / ' + estHtml + '</span></div>' +
            '<div class="kv"><span>Boot Prep Time</span><span class="num">' + esc(fmtDur(b.prep_duration_sec)) + '</span></div>' +
            '<div class="kv"><span>Rerolls: Defect / False Pos.</span><span class="num">' + esc(b.rerolls_hard_defect || 0) + ' / ' + esc(b.rerolls_qc_false_positive || 0) + '</span></div>' +
            '<div class="bill-total-box">' +
              '<div class="kv"><span class="strong">Actual CCU Spent</span><strong class="num">' + actualHtml + '</strong></div>' +
              '<div class="kv"><span class="strong">Unit Cost (' + esc(b.finalized_shot_count || 0) + ' final)</span><strong class="num">' + unitHtml + '</strong></div>' +
            '</div>');
        }
      }
    }

    // ---------------- Reroll Bottom Sheet Logic
    function openRerollDrawer() {
      var s = currentShot();
      if (!s || !rrDlg) return;
      state.rr.shotId = s.shot_id;
      state.rr.reasonType = 'seed_only';
      state.rr.defectClass = 'hard_defect';
      state.rr.fixNote = '';
      state.rr.newPrompt = s.prompt || '';
      var availImgs = Array.isArray(s.available_ref_images) ? s.available_ref_images : [];
      var curRefs = Array.isArray(s.ref_images) ? s.ref_images : [];
      var firstImg = availImgs[0];
      state.rr.refImageName = curRefs[0] || (firstImg ? (typeof firstImg === 'string' ? firstImg : (firstImg.filename || firstImg.name || '')) : '');
      state.rr.refImageFile = null;
      state.rr.submitting = false;
      state.rr.err = '';

      // Force empty CCU cap and reset >30 confirmation
      var capInp = $('#pr-rr-cap');
      if (capInp) capInp.value = '';
      var o30Chk = $('#pr-rr-over30-chk');
      if (o30Chk) o30Chk.checked = false;

      renderRerollDrawer();
      if (!rrDlg.open) rrDlg.showModal();
    }

    function renderRerollDrawer() {
      var s = currentShot();
      if (!s || !rrDlg) return;
      var rem = (s.rerolls_remaining !== undefined && s.rerolls_remaining !== null) ? Number(s.rerolls_remaining) : 0;
      T.setText('#pr-rr-rem-pill', rem + ' left');

      // Highlight reason button
      rrDlg.querySelectorAll('[data-rr-reason]').forEach(function (btn) {
        var act = btn.getAttribute('data-rr-reason') === state.rr.reasonType;
        btn.className = 'choice-btn' + (act ? ' active' : '');
      });

      // Reason subpanel
      var subEl = $('#pr-rr-subpanel');
      if (subEl) {
        if (state.rr.reasonType === 'prompt_ambiguity') {
          subEl.innerHTML =
            '<div class="field"><label class="lab-sm" for="pr-rr-note">Change note</label>' +
            '<input id="pr-rr-note" type="text" class="input" value="' + esc(state.rr.fixNote) + '" placeholder="e.g., clarify camera motion and pacing"></div>' +
            '<div class="field"><label class="lab-sm" for="pr-rr-prompt">Full prompt</label>' +
            '<textarea id="pr-rr-prompt" class="textarea" rows="4">' + esc(state.rr.newPrompt) + '</textarea></div>';
          subEl.hidden = false;
          var noteInp = $('#pr-rr-note', subEl);
          var prmInp = $('#pr-rr-prompt', subEl);
          if (noteInp) noteInp.addEventListener('input', function () { state.rr.fixNote = noteInp.value; });
          if (prmInp) prmInp.addEventListener('input', function () { state.rr.newPrompt = prmInp.value; });
        } else if (state.rr.reasonType === 'bad_ref_image') {
          var availImgs = Array.isArray(s.available_ref_images) ? s.available_ref_images : [];
          var opts = availImgs.map(function (im) {
            var name = typeof im === 'string' ? im : (im.filename || im.name || '');
            var role = (im && im.role) ? (' · ' + im.role) : '';
            return '<option value="' + esc(name) + '">' + esc(name + role) + '</option>';
          }).join('');
          subEl.innerHTML =
            (availImgs.length ? '<div class="field"><label class="lab-sm" for="pr-rr-refsel">Select existing ref image</label><select id="pr-rr-refsel" class="select">' + opts + '</select></div>' : '') +
            '<div class="field"><label class="lab-sm" for="pr-rr-reffile">Or upload a new ref image</label><input id="pr-rr-reffile" type="file" accept="image/*" class="file-pick"></div>';
          subEl.hidden = false;
          var refSel = $('#pr-rr-refsel', subEl);
          var refFile = $('#pr-rr-reffile', subEl);
          if (refSel) {
            if (state.rr.refImageName) refSel.value = state.rr.refImageName;
            refSel.addEventListener('change', function () { state.rr.refImageName = refSel.value; });
          }
          if (refFile) {
            refFile.addEventListener('change', function () {
              state.rr.refImageFile = (refFile.files && refFile.files[0]) ? refFile.files[0] : null;
            });
          }
        } else {
          subEl.hidden = true;
          subEl.innerHTML = '';
        }
      }

      // Billing category (speed profile locks to hard_defect)
      var isSpeed = String((state.qcData && state.qcData.profile) || 'speed').toLowerCase() === 'speed';
      if (isSpeed) state.rr.defectClass = 'hard_defect';
      var pBanner = $('#pr-rr-policy-banner');
      if (pBanner) pBanner.hidden = !isSpeed;
      rrDlg.querySelectorAll('[data-rr-defect]').forEach(function (btn) {
        var key = btn.getAttribute('data-rr-defect');
        var isFp = key === 'qc_false_positive';
        if (isSpeed && isFp) {
          btn.disabled = true;
          btn.className = 'choice-btn btn-disabled-phase';
        } else {
          btn.disabled = false;
          btn.className = 'choice-btn' + (state.rr.defectClass === key ? ' active' : '');
        }
      });

      // Reference estimate and quick cap presets
      var est = s.reroll_estimate || {};
      var estMinTxt = (est.est_minutes !== undefined && est.est_minutes !== null) ? ('~' + esc(T.num(est.est_minutes, 1)) + T.estTag() + ' min') : ('TBD' + T.estTag());
      var estCcuTxt = (est.est_ccu !== undefined && est.est_ccu !== null) ? ('~' + esc(T.num(est.est_ccu)) + T.estTag() + ' CCU') : ('TBD' + T.estTag());
      T.setHTML('#pr-rr-est-ref', 'Ref: ' + estMinTxt + ' · ' + estCcuTxt);

      var presets = computeCapPresets(est.est_ccu, 3, 6);
      var btnCapA = $('#pr-rr-cap-p1'), btnCapB = $('#pr-rr-cap-p2');
      if (btnCapA) { btnCapA.textContent = String(presets[0]); btnCapA.setAttribute('data-cap-val', String(presets[0])); }
      if (btnCapB) { btnCapB.textContent = String(presets[1]); btnCapB.setAttribute('data-cap-val', String(presets[1])); }

      var errEl = $('#pr-rr-err');
      if (errEl) {
        errEl.textContent = state.rr.err || '';
        errEl.hidden = !state.rr.err;
      }

      updateRerollSubmitState();
    }

    function updateRerollSubmitState() {
      var s = currentShot();
      var capInp = $('#pr-rr-cap');
      var o30Box = $('#pr-rr-over30-box');
      var o30Chk = $('#pr-rr-over30-chk');
      var subBtn = $('#pr-rr-submit');
      if (!capInp || !subBtn || !s) return;

      var raw = String(capInp.value || '').trim();
      var cap = Number(raw);
      var over30 = !isNaN(cap) && cap > 30;
      if (o30Box) o30Box.hidden = !over30;
      if (!over30 && o30Chk) o30Chk.checked = false;

      ['#pr-rr-cap-p1', '#pr-rr-cap-p2'].forEach(function (sel) {
        var b = $(sel);
        if (!b) return;
        b.className = 'btn phone-cap-preset' + (raw !== '' && b.getAttribute('data-cap-val') === raw ? ' active' : '');
      });

      var rem = (s.rerolls_remaining !== undefined && s.rerolls_remaining !== null) ? Number(s.rerolls_remaining) : 0;
      var capOk = raw !== '' && !isNaN(cap) && cap > 0;
      var overOk = !over30 || !!(o30Chk && o30Chk.checked);
      subBtn.disabled = rem <= 0 || !capOk || !overOk || state.rr.submitting;

      if (state.rr.submitting) {
        subBtn.innerHTML = '<span class="spin" aria-hidden="true"></span>Submitting reroll...';
      } else if (rem <= 0) {
        subBtn.textContent = 'Reroll Limit Reached';
      } else if (!capOk) {
        subBtn.textContent = 'Enter CCU Cap First';
      } else if (!overOk) {
        subBtn.textContent = 'Confirm >30 CCU Cap First';
      } else {
        var ms = (state.qcData && state.qcData.machine_status) || {};
        var reuse = !!(ms.can_reuse_machine || ms.takeover_active);
        subBtn.textContent = reuse ? ('Reroll on Active (Cap ' + raw + ')') : ('Boot & Reroll (Cap ' + raw + ')');
      }
    }

    function sendReroll(shotId, payload, isMultipart) {
      var url = '/api/tasks/' + encodeURIComponent(state.taskId) + '/shots/' + encodeURIComponent(shotId) + '/reroll';
      if (!isMultipart || T.isStub) {
        return T.api(url, { method: 'POST', body: isMultipart ? {} : payload });
      }
      return fetch(url, {
        method: 'POST',
        headers: { 'X-Colab-Panel': '1' },
        body: payload
      }).then(function (r) {
        return r.text().then(function (txt) {
          var parsed = null;
          try { parsed = txt ? JSON.parse(txt) : {}; } catch (_) {}
          if (!r.ok || (parsed && typeof parsed === 'object' && !Array.isArray(parsed) && parsed.error)) {
            var msg = (parsed && (parsed.error || parsed.detail || parsed.message)) || txt || ('HTTP ' + r.status);
            if (typeof msg !== 'string') msg = JSON.stringify(msg);
            throw new Error(msg);
          }
          return parsed || {};
        });
      });
    }

    function submitReroll() {
      var s = currentShot();
      if (!s || state.rr.submitting) return;
      var raw = String(($('#pr-rr-cap') && $('#pr-rr-cap').value) || '').trim();
      var cap = Number(raw);
      if (!raw || isNaN(cap) || cap <= 0) {
        state.rr.err = 'Please enter a CCU cap greater than 0.';
        renderRerollDrawer();
        return;
      }
      var over30 = cap > 30;
      var chk = $('#pr-rr-over30-chk');
      var confirmed30 = !!(chk && chk.checked);
      if (over30 && !confirmed30) {
        state.rr.err = 'Cap exceeds 30 CCU; please check the second confirmation box.';
        renderRerollDrawer();
        return;
      }
      if (state.rr.reasonType === 'prompt_ambiguity' && !(state.rr.newPrompt || '').trim()) {
        state.rr.err = 'Please enter the revised prompt.';
        renderRerollDrawer();
        return;
      }

      state.rr.err = '';
      state.rr.submitting = true;
      renderRerollDrawer();

      var useMultipart = state.rr.reasonType === 'bad_ref_image' && !!state.rr.refImageFile;
      var payload;
      if (useMultipart) {
        payload = new FormData();
        payload.append('reason_type', state.rr.reasonType);
        payload.append('defect_class', state.rr.defectClass);
        payload.append('ccu_cap', String(cap));
        payload.append('confirmed_over_30', confirmed30 ? 'true' : 'false');
        if (state.rr.refImageName) payload.append('ref_image_name', state.rr.refImageName);
        payload.append('ref_image_file', state.rr.refImageFile);
      } else {
        payload = {
          reason_type: state.rr.reasonType,
          defect_class: state.rr.defectClass,
          ccu_cap: cap,
          confirmed_over_30: confirmed30
        };
        if (state.rr.reasonType === 'prompt_ambiguity') {
          payload.fix_note = state.rr.fixNote || '';
          payload.new_prompt = state.rr.newPrompt || '';
        } else if (state.rr.reasonType === 'bad_ref_image') {
          payload.ref_image_name = state.rr.refImageName || '';
        }
      }

      sendReroll(s.shot_id, payload, useMultipart).then(function (res) {
        state.rr.submitting = false;
        if (rrDlg && rrDlg.open) rrDlg.close();
        state.shotMsg = 'Reroll started! ' + (res && res.new_seed ? ('New seed ' + res.new_seed + ' · ') : '') + 'Previous takes are kept until finalized.';
        state.shotMsgCls = 'bg-yellow-soft';
        loadQC(true);
      }, function (e) {
        state.rr.submitting = false;
        state.rr.err = 'Reroll submission failed (raw): ' + (e && e.message ? e.message : String(e));
        renderRerollDrawer();
      });
    }

    function loadQC(keepShotIdx) {
      if (!state.taskId) {
        state.qcData = null;
        renderReviewPage();
        return Promise.resolve();
      }
      return T.api('/api/tasks/' + encodeURIComponent(state.taskId) + '/qc').then(function (d) {
        showErr('');
        state.qcData = d;
        var shots = Array.isArray(d.shots) ? d.shots : [];
        if (!keepShotIdx) {
          state.shotIdx = pickFirstPendingShotIdx(shots);
        } else if (state.shotIdx >= shots.length) {
          state.shotIdx = Math.max(0, shots.length - 1);
        }
        renderReviewPage();
      }, function (e) {
        showErr('Failed to load shot QC data (raw): ' + (e && e.message ? e.message : String(e)));
        renderReviewPage();
      });
    }

    function loadOverviewAndInit() {
      return T.api('/api/review/overview').then(function (d) {
        showErr('');
        state.overviewItems = (d && Array.isArray(d.items)) ? d.items : (Array.isArray(d) ? d : []);
        state.taskId = pickInitialReviewTaskId(state.overviewItems);
        renderTaskBar();
        return loadQC(false);
      }, function (e) {
        showErr('Failed to load rendered tasks (raw): ' + (e && e.message ? e.message : String(e)));
        if (state.taskId) return loadQC(false);
        renderReviewPage();
      });
    }

    // ---------------- Event Bindings
    var errClose = $('#pr-error-close');
    if (errClose) errClose.addEventListener('click', function () { showErr(''); });

    var tSel = $('#pr-task-select');
    if (tSel) {
      tSel.addEventListener('change', function () {
        if (!tSel.value) return;
        state.taskId = tSel.value;
        state.shotMsg = null;
        if (!T.isStub) {
          try { history.replaceState(null, '', T.phoneReviewUrl(state.taskId)); } catch (_) {}
        }
        loadQC(false);
      });
    }

    var takeTabs = $('#pr-take-tabs');
    if (takeTabs) {
      takeTabs.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-take-id]') : null;
        var s = currentShot();
        if (!btn || !s) return;
        state.selectedTakeByShot[s.shot_id] = btn.getAttribute('data-take-id');
        state.shotMsg = null;
        renderReviewPage();
      });
    }

    ['#pr-lip', '#pr-tone', '#pr-move'].forEach(function (sel) {
      var chk = $(sel);
      if (!chk) return;
      chk.addEventListener('change', function () {
        var s = currentShot();
        if (!s || !state.taskId) return;
        var take = pickActiveTake(s);
        var lip = !!($('#pr-lip') && $('#pr-lip').checked);
        var tone = !!($('#pr-tone') && $('#pr-tone').checked);
        var motion = !!($('#pr-move') && $('#pr-move').checked);
        s.human_checks = {
          lip_sync: lip,
          tone_emotion: tone,
          motion_feel: motion,
          all_checked: lip && tone && motion
        };
        state.busyChecks = true;
        state.shotMsg = null;
        renderReviewPage();

        T.api('/api/tasks/' + encodeURIComponent(state.taskId) + '/shots/' + encodeURIComponent(s.shot_id) + '/checks', {
          method: 'PUT',
          body: {
            selected_shot_run_id: take ? take.shot_run_id : undefined,
            lip_sync: lip,
            tone_emotion: tone,
            motion_feel: motion
          }
        }).then(function (res) {
          state.busyChecks = false;
          if (res && res.human_checks) s.human_checks = res.human_checks;
          if (res && res.finalized !== undefined) s.finalized = !!res.finalized;
          renderReviewPage();
        }, function (e) {
          state.busyChecks = false;
          state.shotMsg = 'Failed to save checks (raw): ' + (e && e.message ? e.message : String(e));
          state.shotMsgCls = 'bg-red-soft';
          renderReviewPage();
        });
      });
    });

    var finBtn = $('#pr-btn-finalize');
    if (finBtn) {
      finBtn.addEventListener('click', function () {
        var s = currentShot();
        if (!s || !state.taskId || state.busyFinalize) return;
        var take = pickActiveTake(s);
        if (!take) return;
        var lip = !!($('#pr-lip') && $('#pr-lip').checked);
        var tone = !!($('#pr-tone') && $('#pr-tone').checked);
        var motion = !!($('#pr-move') && $('#pr-move').checked);
        if (!lip || !tone || !motion) {
          var miss = [];
          if (!lip) miss.push('Lip sync');
          if (!tone) miss.push('Tone, emphasis & emotion');
          if (!motion) miss.push('Motion feel');
          state.shotMsg = 'Please check ' + miss.join(', ') + ' before finalizing.';
          state.shotMsgCls = 'bg-yellow-soft';
          renderReviewPage();
          return;
        }
        state.busyFinalize = true;
        state.shotMsg = null;
        renderReviewPage();

        T.api('/api/tasks/' + encodeURIComponent(state.taskId) + '/shots/' + encodeURIComponent(s.shot_id) + '/finalize', {
          method: 'POST',
          body: { selected_shot_run_id: take.shot_run_id }
        }).then(function (res) {
          state.busyFinalize = false;
          var pruned = res && Array.isArray(res.pruned_run_ids) ? res.pruned_run_ids.length : 0;
          state.shotMsg = 'Shot finalized!' + (pruned ? (' Pruned ' + pruned + ' old take(s).') : '');
          state.shotMsgCls = 'bg-green-soft';
          loadQC(true);
        }, function (e) {
          state.busyFinalize = false;
          state.shotMsg = 'Finalize failed (raw): ' + (e && e.message ? e.message : String(e));
          state.shotMsgCls = 'bg-red-soft';
          renderReviewPage();
        });
      });
    }

    var rrOpenBtn = $('#pr-btn-reroll');
    if (rrOpenBtn) rrOpenBtn.addEventListener('click', openRerollDrawer);

    var prevBtn = $('#pr-btn-prev');
    if (prevBtn) {
      prevBtn.addEventListener('click', function () {
        if (state.shotIdx > 0) {
          state.shotIdx -= 1;
          state.shotMsg = null;
          renderReviewPage();
        }
      });
    }

    var nextBtn = $('#pr-btn-next');
    if (nextBtn) {
      nextBtn.addEventListener('click', function () {
        var idx = parseInt(nextBtn.getAttribute('data-jump-idx') || '', 10);
        if (!isNaN(idx)) {
          state.shotIdx = idx;
          state.shotMsg = null;
          renderReviewPage();
        }
      });
    }

    if (rrDlg) {
      rrDlg.addEventListener('click', function (ev) {
        var rBtn = ev.target && ev.target.closest ? ev.target.closest('[data-rr-reason]') : null;
        if (rBtn) {
          state.rr.reasonType = rBtn.getAttribute('data-rr-reason') || 'seed_only';
          renderRerollDrawer();
          return;
        }
        var dBtn = ev.target && ev.target.closest ? ev.target.closest('[data-rr-defect]') : null;
        if (dBtn && !dBtn.disabled) {
          state.rr.defectClass = dBtn.getAttribute('data-rr-defect') || 'hard_defect';
          renderRerollDrawer();
        }
      });
      var rrCap = $('#pr-rr-cap');
      if (rrCap) {
        rrCap.value = '';
        rrCap.addEventListener('input', updateRerollSubmitState);
      }
      var rrO30 = $('#pr-rr-over30-chk');
      if (rrO30) {
        rrO30.checked = false;
        rrO30.addEventListener('change', updateRerollSubmitState);
      }
      ['#pr-rr-cap-p1', '#pr-rr-cap-p2'].forEach(function (sel) {
        var b = $(sel);
        if (b) {
          b.addEventListener('click', function () {
            var v = b.getAttribute('data-cap-val');
            if (rrCap && v) {
              rrCap.value = v;
              updateRerollSubmitState();
            }
          });
        }
      });
      var rrSubmit = $('#pr-rr-submit');
      if (rrSubmit) rrSubmit.addEventListener('click', submitReroll);
      var rrCancel = $('#pr-rr-cancel');
      if (rrCancel) rrCancel.addEventListener('click', function () { rrDlg.close(); });
    }

    var delBtn = $('#pr-btn-deliver');
    if (delBtn) {
      delBtn.addEventListener('click', function () {
        if (!state.taskId || state.busyDeliver || delBtn.disabled) return;
        var errBox = $('#pr-deliver-err');
        if (errBox) { errBox.hidden = true; errBox.textContent = ''; }
        state.busyDeliver = true;
        renderDeliveryAndBill();
        T.api('/api/tasks/' + encodeURIComponent(state.taskId) + '/deliver', {
          method: 'POST',
          body: {}
        }).then(function () {
          state.busyDeliver = false;
          showInfo('Assembly & BT.709 delivery completed!', 'bg-green-soft');
          loadQC(true);
        }, function (e) {
          state.busyDeliver = false;
          if (errBox) {
            errBox.textContent = 'Delivery failed (raw): ' + (e && e.message ? e.message : String(e));
            errBox.hidden = false;
          }
          renderDeliveryAndBill();
        });
      });
    }

    if (zoomDlg) {
      var zClose = $('#pr-zoom-close');
      var zImg = $('#pr-zoom-img');
      if (zClose) zClose.addEventListener('click', function () { zoomDlg.close(); });
      zoomDlg.addEventListener('close', function () {
        if (zImg) zImg.removeAttribute('src');
      });
      document.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-zoom-cs]') : null;
        if (btn) {
          var srcVal = btn.getAttribute('data-zoom-cs') || '';
          if (zImg && srcVal) {
            zImg.setAttribute('src', srcVal);
            if (!zoomDlg.open) zoomDlg.showModal();
          }
        }
      });
    }

    // ---------------- Mobile Image Gen Picks & Linked Canvas Flow
    var prSubMode = location.hash === '#studio' ? 'studio' : (location.hash === '#canvas' ? 'canvas' : 'video');
    var prStudio = {
      assets: [],
      selectedAssetId: '',
      canvases: [],
      selectedCanvasId: '',
      canvasDetail: null,
      starring: false
    };

    function syncReviewSubModeUI() {
      document.querySelectorAll('[data-pr-mode]').forEach(function (b) {
        b.className = 'pm-mode-btn' + (b.getAttribute('data-pr-mode') === prSubMode ? ' active' : '');
      });
      if ($('#pr-video-mode-wrap')) $('#pr-video-mode-wrap').hidden = (prSubMode !== 'video');
      if ($('#pr-studio-mode-wrap')) $('#pr-studio-mode-wrap').hidden = (prSubMode !== 'studio');
      if ($('#pr-canvas-mode-wrap')) $('#pr-canvas-mode-wrap').hidden = (prSubMode !== 'canvas');
    }

    function thumbForPhoneAsset(a) {
      if (!a) return '';
      if (global.FGStudio && global.FGStudio.assetThumbUrl) return global.FGStudio.assetThumbUrl(a);
      if (a.thumb_url && /^\/[^/]/.test(a.thumb_url)) return a.thumb_url;
      if (a.file_url && /^\/[^/]/.test(a.file_url)) return a.file_url;
      if (a.asset_id && !T.isStub) return '/api/studio/assets/' + encodeURIComponent(a.asset_id) + '/file';
      return '';
    }

    function renderPhoneStudioGallery() {
      var groups = global.FGStudio ? global.FGStudio.buildVersionGroups(prStudio.assets) : [];
      var cur = null;
      for (var i = 0; i < prStudio.assets.length; i++) {
        if (String(prStudio.assets[i].asset_id || prStudio.assets[i].id) === String(prStudio.selectedAssetId)) {
          cur = prStudio.assets[i];
          break;
        }
      }
      if (!cur && groups[0] && groups[0].head) {
        cur = groups[0].head;
        prStudio.selectedAssetId = String(cur.asset_id || cur.id);
      }

      var verBar = $('#pr-st-ver-bar');
      var stage = $('#pr-st-stage');
      var meta = $('#pr-st-meta');
      var starBtn = $('#pr-st-star-btn');
      var zoomBtn = $('#pr-st-zoom-btn');
      var grid = $('#pr-st-grid');

      if (!cur) {
        if (verBar) verBar.innerHTML = '';
        if (stage) stage.innerHTML = '<span class="small sub">No generated images yet</span>';
        if (meta) meta.textContent = '';
        if (starBtn) starBtn.disabled = true;
        if (zoomBtn) zoomBtn.disabled = true;
      } else {
        var cid = String(cur.asset_id || cur.id);
        var curGrp = null;
        groups.forEach(function (g) {
          if (g.versions.some(function (v) { return String(v.asset_id || v.id) === cid; })) curGrp = g;
        });
        var vers = curGrp ? curGrp.versions : [cur];
        var nm = cur.short_alias || cur.filename || cid;
        if (verBar) {
          verBar.innerHTML = '<span class="strong small path-text">' + esc(nm) + (cur.is_starred ? ' ★' : '') + '</span>' +
            (global.FGStudio ? global.FGStudio.renderVersionFoldHTML(vers, cid, 'data-pr-st-ver') : '');
        }
        var u = thumbForPhoneAsset(cur);
        if (stage) {
          stage.innerHTML = u ? '<img src="' + esc(u) + '" alt="' + esc(nm) + '">' : '<span class="small">' + esc(nm) + '</span>';
        }
        var w = (cur.media_meta && cur.media_meta.width) || cur.width || '';
        var h = (cur.media_meta && cur.media_meta.height) || cur.height || '';
        if (meta) meta.textContent = (w && h ? (w + '×' + h + ' · ') : '') + 'Version v' + (cur.version_num || 1);
        if (starBtn) {
          starBtn.disabled = prStudio.starring;
          starBtn.textContent = cur.is_starred ? '★ Final (Current)' : '★ Set Final';
        }
        if (zoomBtn) {
          zoomBtn.disabled = !u;
          zoomBtn.setAttribute('data-zoom-src', u || '');
        }
      }

      if (grid) {
        grid.innerHTML = groups.length ? groups.map(function (grp) {
          var hObj = grp.head;
          var hid = String(hObj.asset_id || hObj.id);
          var hu = thumbForPhoneAsset(hObj);
          var act = cur && String(cur.asset_id || cur.id) === hid;
          return '<button type="button" class="picker-card' + (act ? ' is-selected' : '') + '" data-pr-st-pick="' + esc(hid) + '">' +
            '<div class="picker-card-thumb">' + (hu ? '<img src="' + esc(hu) + '" alt="" loading="lazy">' : 'IMG') + '</div>' +
            '<span class="small strong path-text">' + esc(hObj.short_alias || hObj.filename || hid) + (hObj.is_starred ? ' ★' : '') + '</span>' +
          '</button>';
        }).join('') : '<div class="empty small">No generated images yet</div>';
      }
    }

    function loadPhoneStudioAssets() {
      if (T.isStub) { renderPhoneStudioGallery(); return Promise.resolve(); }
      var qs = state.taskId ? ('?task_id=' + encodeURIComponent(state.taskId)) : '';
      return T.api('/api/studio/assets' + qs).then(function (d) {
        prStudio.assets = (d && Array.isArray(d.assets)) ? d.assets : [];
        renderPhoneStudioGallery();
      }, function () {
        renderPhoneStudioGallery();
      });
    }

    function renderPhoneCanvasFlow() {
      var sel = $('#pr-cv-select');
      var listBox = $('#pr-cv-flow-list');
      if (!listBox) return;
      if (sel) {
        sel.innerHTML = prStudio.canvases.length
          ? prStudio.canvases.map(function (c) {
              var cid = String(c.canvas_id || c.id);
              return '<option value="' + esc(cid) + '">' + esc(c.title || ('Canvas #' + cid)) + '</option>';
            }).join('')
          : '<option value="">No canvases</option>';
        if (prStudio.selectedCanvasId) sel.value = prStudio.selectedCanvasId;
      }
      var det = prStudio.canvasDetail;
      var nodes = (det && Array.isArray(det.nodes)) ? det.nodes : [];
      if (!nodes.length) {
        listBox.innerHTML = '<div class="empty small">No linked canvas nodes yet. Open /canvas on desktop to create one.</div>';
        return;
      }
      var typeNames = { subject: 'Subject', asset: 'Asset', h3_image: 'Image Gen', h3_video: 'Shot', delivery: 'Delivery' };
      listBox.innerHTML = nodes.map(function (nd) {
        var thumb = '';
        if (nd.active_asset) thumb = thumbForPhoneAsset(nd.active_asset);
        else if (nd.subject && Array.isArray(nd.subject.anchor_assets) && nd.subject.anchor_assets[0]) {
          thumb = thumbForPhoneAsset(nd.subject.anchor_assets[0]);
        }
        var subLine = nd.raw_prompt || nd.dialogue_text || (nd.shot_id ? ('Shot ' + nd.shot_id + ' · ' + (nd.frames || 124) + 'f') : '');
        return '<div class="pm-canvas-node-row">' +
          '<div class="pm-canvas-thumb">' + (thumb ? '<img src="' + esc(thumb) + '" alt="">' : esc(typeNames[nd.type] || 'Node')) + '</div>' +
          '<div class="col g4 grow">' +
            '<div class="wrap g6"><span class="tag bg-yellow-soft">' + esc(typeNames[nd.type] || nd.type) + '</span><span class="strong small path-text">' + esc(nd.title || nd.id) + '</span></div>' +
            (subLine ? '<span class="small sub path-text">' + esc(subLine) + '</span>' : '') +
          '</div>' +
        '</div>';
      }).join('');
    }

    function loadPhoneCanvases() {
      if (T.isStub) { renderPhoneCanvasFlow(); return Promise.resolve(); }
      return T.api('/api/canvases').then(function (res) {
        prStudio.canvases = (res && Array.isArray(res.canvases)) ? res.canvases : (Array.isArray(res) ? res : []);
        if (!prStudio.selectedCanvasId && prStudio.canvases[0]) {
          prStudio.selectedCanvasId = String(prStudio.canvases[0].canvas_id || prStudio.canvases[0].id);
        }
        if (prStudio.selectedCanvasId) {
          return T.api('/api/canvases/' + encodeURIComponent(prStudio.selectedCanvasId)).then(function (det) {
            prStudio.canvasDetail = (det && det.canvas) || det;
            renderPhoneCanvasFlow();
          });
        }
        renderPhoneCanvasFlow();
      }, function () {
        renderPhoneCanvasFlow();
      });
    }

    document.querySelectorAll('[data-pr-mode]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        prSubMode = btn.getAttribute('data-pr-mode') || 'video';
        syncReviewSubModeUI();
      });
    });

    if ($('#pr-st-refresh')) $('#pr-st-refresh').addEventListener('click', loadPhoneStudioAssets);
    if ($('#pr-st-star-btn')) {
      $('#pr-st-star-btn').addEventListener('click', function () {
        if (!prStudio.selectedAssetId || prStudio.starring) return;
        prStudio.starring = true;
        renderPhoneStudioGallery();
        T.api('/api/studio/assets/' + encodeURIComponent(prStudio.selectedAssetId) + '/star', {
          method: 'POST',
          body: { starred: true, exclusive: true }
        }).then(function () {
          prStudio.starring = false;
          showInfo('Marked image as ★ Final!', 'bg-green-soft');
          loadPhoneStudioAssets();
        }, function (e) {
          prStudio.starring = false;
          showErr('Failed to mark final (raw): ' + (e && e.message ? e.message : String(e)));
          renderPhoneStudioGallery();
        });
      });
    }
    if ($('#pr-st-zoom-btn') && zoomDlg) {
      $('#pr-st-zoom-btn').addEventListener('click', function () {
        var u = $('#pr-st-zoom-btn').getAttribute('data-zoom-src');
        if (u && $('#pr-zoom-img')) {
          $('#pr-zoom-img').setAttribute('src', u);
          if (!zoomDlg.open) zoomDlg.showModal();
        }
      });
    }
    var stWrap = $('#pr-studio-mode-wrap');
    if (stWrap) {
      stWrap.addEventListener('click', function (ev) {
        var b = ev.target && ev.target.closest ? ev.target.closest('button') : null;
        if (!b) return;
        if (b.hasAttribute('data-pr-st-ver')) {
          prStudio.selectedAssetId = b.getAttribute('data-pr-st-ver') || '';
          renderPhoneStudioGallery();
        } else if (b.hasAttribute('data-pr-st-pick')) {
          prStudio.selectedAssetId = b.getAttribute('data-pr-st-pick') || '';
          renderPhoneStudioGallery();
        }
      });
    }
    if ($('#pr-cv-select')) {
      $('#pr-cv-select').addEventListener('change', function (ev) {
        prStudio.selectedCanvasId = ev.target.value;
        if (prStudio.selectedCanvasId) {
          T.api('/api/canvases/' + encodeURIComponent(prStudio.selectedCanvasId)).then(function (det) {
            prStudio.canvasDetail = (det && det.canvas) || det;
            renderPhoneCanvasFlow();
          });
        }
      });
    }

    syncReviewSubModeUI();
    loadOverviewAndInit();
    loadPhoneStudioAssets();
    loadPhoneCanvases();
    T.subscribe(function (p) {
      if (p.tasks_summary || p.active_task_run) {
        loadQC(true);
      }
      if (p.studio) {
        loadPhoneStudioAssets();
        loadPhoneCanvases();
      }
    });
  }

  global.FGPhone = {
    initHomePage: initHomePage,
    initApprovePage: initApprovePage,
    initReviewPage: initReviewPage
  };
})(window);
