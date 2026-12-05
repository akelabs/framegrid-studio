/* =========================================================================
   FrameGrid Studio · GPU Power & Lifecycle Controller (Vanilla JS)
   Shared by Overview and Compute & Ledger pages.
   Covers:
   - Power-on confirmation modal (<dialog> + showModal)
   - Live boot phase progress, automatic cleanup of failed instances, ComfyUI warm-up
   - 3-step shutdown verification (1. stop -> 2. 2x zero poll -> 3. balance delta ledger)
   - Live auto-stop countdowns, session recovery badges, and targeted orphan unassign
   Rules: zero hardcoded color literals (CSS classes only); escape all dynamic
          values through FG.esc().
   ========================================================================= */
(function (global) {
  'use strict';

  var T = global.FG;
  if (!T) return;
  var $ = T.$, esc = T.esc, D = T.DASH;

  var PHASE_LABELS = {
    preflight: 'Preflight balance & session check',
    allocating: 'Allocating remote GPU runtime',
    reaping_retry: 'Timeout/failure — reaping stray instance before retry',
    starting_watchdog: 'Starting remote auto-shutdown watchdog',
    bootstrapping_comfy: 'Preloading models & starting ComfyUI',
    orphan_rechecking: 'Auditing late-allocated orphan instances',
    ready: 'Ready',
    stopped: 'Stopped',
    failed: 'Boot failed (cleanup audit completed)',
    cancelled: 'Cancelled'
  };

  var TRIGGER_LABELS = {
    manual: 'Manual Stop',
    auto_timeout: 'Auto-Timeout',
    orphan_unassign: 'Orphan Unassign'
  };

  function defaultSessionName(acc) {
    var now = new Date();
    var p = function (n) { return (n < 10 ? '0' : '') + n; };
    var prefix = String(acc || 'G4').toUpperCase() === 'CPU' ? 'cpu' : 'g4';
    return prefix + '-' + p(now.getMonth() + 1) + p(now.getDate()) + '-' + p(now.getHours()) + p(now.getMinutes());
  }

  function createPowerController(hooks) {
    hooks = hooks || {};

    var powerState = {
      active_power_on: null,
      active_shutdowns: [],
      recent_shutdown: null,
      pending_usage_checks: [],
      defaults: {
        accelerator: 'G4',
        max_minutes: 90,
        watchdog: true,
        run_approved_tasks: false,
        bootstrap_comfy: false,
        bootstrap_mode: 'none',
        bootstrap_buffer_minutes: 6
      },
      rates: { G4: 10.05, CPU: 0.08 },
      rate_is_estimate: true,
      approved_tasks: [],
      takeover: null
    };

    var powerReceivedAtMs = Date.now();
    var dismissedPowerJobId = null;
    var dismissedShutdownJobId = null;
    var completedStep3Notified = {};

    // Power-on dialog internal state
    var formState = {
      accelerator: 'G4',
      bootstrapMode: 'none',
      nameTouched: false,
      preflightLoading: false,
      preflightError: null,
      preflightUsage: null,
      preflightSessions: null,
      submitting: false,
      submittedJobId: null,
      submitError: null,
      dogNotice: null
    };

    // Orphan unassign modal state
    var orphanTarget = null;
    var orphanSubmitting = false;

    // Fast polling timer during active transitions
    var fastPollTimer = null;

    // ---------------------------------------------------------------- State Merge & Sync
    function getBootstrapBufferMinutes() {
      var raw = powerState.defaults && powerState.defaults.bootstrap_buffer_minutes;
      var n = Number(raw);
      if (raw === null || raw === undefined || raw === '' || isNaN(n) || n < 0) {
        return 6;
      }
      return n;
    }

    function getRate(acc) {
      var key = String(acc || 'G4').toUpperCase();
      var r = powerState.rates && powerState.rates[key];
      if (r === null || r === undefined || isNaN(Number(r))) {
        return key === 'CPU' ? 0.08 : 10.05;
      }
      return Number(r);
    }

    function isStoppingSession(sessionName) {
      if (!sessionName) return false;
      var list = powerState.active_shutdowns || [];
      for (var i = 0; i < list.length; i++) {
        if (list[i] && list[i].session_name === sessionName && list[i].overall_status === 'running') {
          return true;
        }
      }
      return false;
    }

    function isPowerBusy() {
      var po = powerState.active_power_on;
      if (po && po.status === 'running') return true;
      var act = powerState.active_shutdowns || [];
      for (var i = 0; i < act.length; i++) {
        if (act[i] && act[i].overall_status === 'running') return true;
      }
      var checks = powerState.pending_usage_checks || [];
      for (var j = 0; j < checks.length; j++) {
        if (checks[j] && checks[j].status === 'pending') return true;
      }
      return false;
    }

    function syncFastPoll() {
      if (T.isStub) return;
      if (isPowerBusy()) {
        if (!fastPollTimer) {
          fastPollTimer = setInterval(function () {
            loadPowerState();
          }, 2500);
        }
      } else if (fastPollTimer) {
        clearInterval(fastPollTimer);
        fastPollTimer = null;
      }
    }

    function applyPowerPayload(p) {
      if (!p || typeof p !== 'object') return;
      powerReceivedAtMs = Date.now();
      if ('active_power_on' in p) powerState.active_power_on = p.active_power_on;
      if (Array.isArray(p.active_shutdowns)) powerState.active_shutdowns = p.active_shutdowns;
      if ('recent_shutdown' in p) powerState.recent_shutdown = p.recent_shutdown;
      if (Array.isArray(p.pending_usage_checks)) powerState.pending_usage_checks = p.pending_usage_checks;
      if (p.defaults && typeof p.defaults === 'object') {
        powerState.defaults = Object.assign({}, powerState.defaults, p.defaults);
      }
      if (p.rates && typeof p.rates === 'object') {
        powerState.rates = Object.assign({}, powerState.rates, p.rates);
      }
      if ('rate_is_estimate' in p) powerState.rate_is_estimate = !!p.rate_is_estimate;
      if (Array.isArray(p.approved_tasks)) powerState.approved_tasks = p.approved_tasks;
      if ('takeover' in p) powerState.takeover = p.takeover;

      // Notify ledger/balance refresh whenever shutdown Step 3 completes
      var allShut = (powerState.active_shutdowns || []).slice();
      if (powerState.recent_shutdown) allShut.push(powerState.recent_shutdown);
      allShut.forEach(function (sh) {
        if (!sh || !sh.job_id || !sh.steps || !sh.steps.step3_usage_ledger) return;
        var st3 = sh.steps.step3_usage_ledger.status;
        if (st3 === 'done' && !completedStep3Notified[sh.job_id]) {
          completedStep3Notified[sh.job_id] = true;
          if (hooks.onLedgerUpdated) hooks.onLedgerUpdated(sh);
        }
      });

      // Auto-close boot dialog once tracked boot job reaches ready
      var po = powerState.active_power_on;
      if (po && formState.submittedJobId && po.job_id === formState.submittedJobId) {
        if (po.status === 'ready') {
          formState.submittedJobId = null;
          formState.submitting = false;
          if (hooks.onSessionsChanged) hooks.onSessionsChanged();
          setTimeout(function () {
            var dlg = $('#power-dialog');
            if (dlg && dlg.open) dlg.close();
          }, 550);
        } else if (po.status === 'failed' || po.status === 'cancelled') {
          formState.submitting = false;
          if (hooks.onSessionsChanged) hooks.onSessionsChanged();
        }
      }

      renderPowerOnCard();
      renderStopStepsCard();
      renderIdleSkipBanner();
      renderDialogDynamic();
      syncFastPoll();
      if (hooks.onPowerStateRender) hooks.onPowerStateRender(powerState);
    }

    function upsertShutdownLocal(sh) {
      if (!sh || !sh.job_id) return;
      dismissedShutdownJobId = null;
      var list = (powerState.active_shutdowns || []).filter(function (x) { return x && x.job_id !== sh.job_id; });
      if (sh.overall_status === 'running') {
        list.unshift(sh);
      }
      powerState.active_shutdowns = list;
      powerState.recent_shutdown = sh;
      powerReceivedAtMs = Date.now();
      renderPowerOnCard();
      renderStopStepsCard();
      renderIdleSkipBanner();
      syncFastPoll();
      if (hooks.onPowerStateRender) hooks.onPowerStateRender(powerState);
    }

    function loadPowerState() {
      return T.api('/api/power/state').then(function (d) {
        applyPowerPayload(d);
        return d;
      }, function () {
        return null;
      });
    }

    // ---------------------------------------------------------------- Live Boot Progress Card
    function isPowerOnSessionStopped(po) {
      if (!po) return false;
      if (po.session_stopped === true || po.phase === 'stopped') return true;
      if (po.status !== 'ready' || !po.session_name) return false;
      var list = (powerState.active_shutdowns || []).slice();
      if (powerState.recent_shutdown) list.push(powerState.recent_shutdown);
      for (var i = 0; i < list.length; i++) {
        var sh = list[i];
        if (!sh || sh.session_name !== po.session_name) continue;
        if (po.started_at && sh.started_at && String(sh.started_at) < String(po.started_at)) continue;
        if (sh.overall_status === 'running' || sh.overall_status === 'completed') return true;
        var s2 = sh.steps && sh.steps.step2_verify_zero && sh.steps.step2_verify_zero.status;
        if (s2 === 'done') return true;
      }
      return false;
    }

    function renderPowerOnProgressHTML(po, inDialog) {
      if (!po) return '';
      var stopped = isPowerOnSessionStopped(po);
      var st = stopped ? 'stopped' : (po.status || 'running');
      var phaseTxt = stopped ? 'Stopped' : (PHASE_LABELS[po.phase] || po.phase || 'Working');
      var pillCls = st === 'ready' ? 'bg-green' : (st === 'failed' ? 'bg-red' : (st === 'stopped' ? 'bg-white' : (st === 'cancelled' ? 'bg-pink-soft' : 'bg-yellow')));
      var statusTxt = st === 'ready' ? 'Ready' : (st === 'failed' ? 'Boot Failed' : (st === 'stopped' ? 'Stopped' : (st === 'cancelled' ? 'Cancelled' : 'In Progress')));
      var spin = st === 'running' ? '<span class="spin" aria-hidden="true"></span> ' : '';

      var attemptTxt = (po.attempt && po.max_retries)
        ? 'Attempt ' + esc(po.attempt) + ' / ' + esc(po.max_retries)
        : '';

      var dogIdleMin = po.watchdog_queue_idle_timeout_sec
        ? Math.round(Number(po.watchdog_queue_idle_timeout_sec) / 60)
        : po.max_minutes;
      var metaParts = [
        'GPU ' + esc(po.accelerator || 'G4'),
        'Session ' + esc(po.session_name || D),
        'Cap ' + esc(po.max_minutes || 90) + 'm'
      ];
      if (po.watchdog) {
        metaParts.push('Watchdog ON (idle ' + esc(dogIdleMin) + 'm / ' + esc(po.watchdog_queue_idle_timeout_sec || (Number(po.max_minutes || 90) * 60)) + 's)');
      } else {
        metaParts.push('Watchdog OFF');
      }
      if (po.bootstrap_mode === 'image') metaParts.push('Preload Image Gen 35GiB');
      else if (po.bootstrap_mode === 'video') metaParts.push('Preload Video Gen 42GiB');
      else if (po.bootstrap_comfy) metaParts.push('With ComfyUI');

      var bsHTML = '';
      if (po.bootstrap && typeof po.bootstrap === 'object') {
        var b = po.bootstrap;
        var bParts = [];
        if (b.phase) bParts.push('Stage: ' + esc(b.phase));
        if (b.gpu_info) bParts.push('GPU: ' + esc(b.gpu_info));
        if (b.elapsed_sec !== null && b.elapsed_sec !== undefined) bParts.push('Elapsed ' + esc(Math.round(Number(b.elapsed_sec))) + 's');
        if (b.reused_comfyui_env) bParts.push('Reused Env');
        bsHTML = '<div class="flat bg-white col g4">' +
          '<span class="lab-sm">ComfyUI Startup' + (bParts.length ? ' · ' + bParts.join(' · ') : '') + '</span>' +
          (b.tail ? '<details><summary>View live log tail</summary><div class="mono">' + esc(b.tail) + '</div></details>' : '') +
          (b.error ? '<div class="mono bg-red-soft flat">' + esc(b.error) + '</div>' : '') +
        '</div>';
      }

      var reaped = Array.isArray(po.reaped_endpoints) && po.reaped_endpoints.length
        ? '<div class="small strong">Auto-reaped stray instances (' + po.reaped_endpoints.length + '): ' +
          po.reaped_endpoints.map(function (ep) { return '<span class="mono">' + esc(T.tail6(ep)) + '</span>'; }).join(', ') + '</div>'
        : '';

      var errHTML = po.error
        ? '<div class="flat bg-red-soft mono">' + esc(po.error) + '</div>'
        : '';

      var closeBtn = (!inDialog && st !== 'running')
        ? '<button type="button" class="btn btn-sm" data-dismiss-power="' + esc(po.job_id || '') + '">Dismiss</button>'
        : '';

      return '<div class="wrap between g10">' +
          '<div class="wrap g10">' +
            spin +
            '<span class="' + (inDialog ? 'h3' : 'h2') + '">Boot Progress · ' + esc(phaseTxt) + '</span>' +
            '<span class="pill ' + pillCls + '">' + esc(statusTxt) + '</span>' +
            (attemptTxt ? '<span class="tag">' + attemptTxt + '</span>' : '') +
          '</div>' +
          closeBtn +
        '</div>' +
        '<div class="small">' + metaParts.join(' · ') + '</div>' +
        (po.message ? '<div>' + esc(po.message) + '</div>' : '') +
        reaped +
        bsHTML +
        errHTML;
    }

    function renderPowerOnCard() {
      var box = $('#power-on-card');
      if (!box) return;
      var po = powerState.active_power_on;
      if (!po || isPowerOnSessionStopped(po) || (po.status !== 'running' && po.job_id && po.job_id === dismissedPowerJobId)) {
        box.hidden = true;
        box.innerHTML = '';
        return;
      }
      var bgCls = po.status === 'failed' ? ' bg-red-soft' : (po.status === 'ready' ? ' bg-green-soft' : ' bg-yellow-soft');
      box.className = 'card power-progress-card' + bgCls;
      box.innerHTML = renderPowerOnProgressHTML(po, false);
      box.hidden = false;
    }

    // ---------------------------------------------------------------- Idle Takeover Alert Banner
    function ensureIdleSkipBanner() {
      var banner = $('#idle-skip-banner');
      if (banner) return banner;
      var orphanBanner = $('#orphan-banner');
      if (!orphanBanner || !orphanBanner.parentNode) return null;
      banner = document.createElement('div');
      banner.id = 'idle-skip-banner';
      banner.className = 'banner bg-red-soft between';
      banner.setAttribute('role', 'alert');
      banner.hidden = true;
      banner.innerHTML =
        '<div class="col g4 grow">' +
          '<span class="h3">Idle GPU Alert</span>' +
          '<span id="idle-skip-text"></span>' +
          '<span class="small sub" id="idle-skip-meta"></span>' +
        '</div>' +
        '<button type="button" class="btn bg-red" id="idle-skip-stop-btn" hidden>Stop Now</button>';
      orphanBanner.parentNode.insertBefore(banner, orphanBanner.nextSibling);
      return banner;
    }

    function renderIdleSkipBanner() {
      var banner = ensureIdleSkipBanner();
      if (!banner) return;
      var tk = powerState.takeover;
      if (!tk || !tk.takeover_active || !tk.auto_trigger_skipped) {
        banner.hidden = true;
        return;
      }
      var sName = tk.session_name || '';
      var notice = tk.idle_notice || 'No executable queued task was found after boot. ComfyUI is idling — stop the GPU to avoid wasting compute units.';
      T.setText('#idle-skip-text', notice);

      var metaParts = [];
      if (sName) metaParts.push('Session ' + sName);
      if (tk.keep_alive_hhmm) metaParts.push('Auto-stop ' + tk.keep_alive_hhmm);
      if (tk.remaining_minutes !== null && tk.remaining_minutes !== undefined) {
        metaParts.push('~' + Math.max(0, Math.round(Number(tk.remaining_minutes))) + ' min remaining');
      }
      T.setText('#idle-skip-meta', metaParts.join(' · '));

      var stopBtn = $('#idle-skip-stop-btn', banner);
      if (stopBtn) {
        if (sName) {
          var stopping = isStoppingSession(sName);
          stopBtn.hidden = false;
          stopBtn.setAttribute('data-stop-session', sName);
          stopBtn.disabled = stopping;
          if (stopping) {
            stopBtn.classList.add('busy');
            stopBtn.textContent = 'Stopping...';
          } else {
            stopBtn.classList.remove('busy');
            stopBtn.textContent = 'Stop Now';
          }
        } else {
          stopBtn.hidden = true;
          stopBtn.removeAttribute('data-stop-session');
        }
      }
      banner.hidden = false;
    }

    // ---------------------------------------------------------------- 3-Step Shutdown Verification Card
    function stepBoxClass(status) {
      if (status === 'done') return 'step-box is-done';
      if (status === 'failed') return 'step-box is-failed';
      if (status === 'running' || status === 'waiting') return 'step-box is-active';
      return 'step-box is-pending';
    }

    function stepBadgeHTML(status, waitingLabel) {
      if (status === 'done') return '<span class="pill bg-green">Done</span>';
      if (status === 'failed') return '<span class="pill bg-red">Failed</span>';
      if (status === 'waiting') return '<span class="pill bg-yellow">' + esc(waitingLabel || 'Counting Down') + '</span>';
      if (status === 'running') return '<span class="pill bg-yellow">Running</span>';
      return '<span class="pill">Pending</span>';
    }

    function renderOneShutdownHTML(sh) {
      var steps = sh.steps || {};
      var s1 = steps.step1_stop || { status: 'pending' };
      var s2 = steps.step2_verify_zero || { status: 'pending' };
      var s3 = steps.step3_usage_ledger || { status: 'pending' };

      var overall = sh.overall_status || 'running';
      var headPill = overall === 'completed'
        ? '<span class="pill bg-green">All 3 Steps Verified</span>'
        : (overall === 'failed'
          ? '<span class="pill bg-red">Verification Issue</span>'
          : '<span class="pill bg-yellow">Shutdown Verification Running</span>');

      var trig = TRIGGER_LABELS[sh.trigger] || sh.trigger || 'Stop';
      var targetLabel = sh.session_name ? sh.session_name : ('Orphan ' + T.tail6(sh.endpoint));
      var dismissBtn = overall !== 'running'
        ? '<button type="button" class="btn btn-sm" data-dismiss-shutdown="' + esc(sh.job_id || '') + '">Dismiss</button>'
        : '';

      // Step 1
      var s1Time = s1.finished_at
        ? 'Finished ' + T.hms(s1.finished_at)
        : (s1.started_at ? 'Sent ' + T.hms(s1.started_at) : 'Not started');
      var step1HTML = '<div class="' + stepBoxClass(s1.status) + '">' +
        '<div class="step-head">' +
          '<div class="step-title-wrap"><span class="step-idx">1</span><span class="lab">Send Stop Command</span></div>' +
          stepBadgeHTML(s1.status) +
        '</div>' +
        '<div class="small">' + esc(s1.detail || (s1.status === 'done' ? 'Unassign command acknowledged' : 'Sending runtime termination request')) + '</div>' +
        '<div class="small sub">Time: <span class="num" title="' + esc(T.fullTime(s1.finished_at || s1.started_at)) + '">' + esc(s1Time) + '</span></div>' +
      '</div>';

      // Step 2
      var ca = (s2.consecutive_absent === null || s2.consecutive_absent === undefined) ? 0 : Number(s2.consecutive_absent);
      var ra = (s2.required_absent === null || s2.required_absent === undefined) ? 2 : Number(s2.required_absent);
      var s2Extra = [];
      if (s2.retried_stop) s2Extra.push('<span class="tag">Retried Stop</span>');
      if (s2.used_unassign_fallback) s2Extra.push('<span class="tag">Endpoint Fallback</span>');
      var s2Time = s2.finished_at
        ? 'Verified zero at ' + T.hms(s2.finished_at)
        : (s2.started_at ? 'Started ' + T.hms(s2.started_at) : 'Waiting for Step 1');
      var step2HTML = '<div class="' + stepBoxClass(s2.status) + '">' +
        '<div class="step-head">' +
          '<div class="step-title-wrap"><span class="step-idx">2</span><span class="lab">2x Zero-Session Poll</span></div>' +
          stepBadgeHTML(s2.status) +
        '</div>' +
        '<div class="kv"><span>Consecutive Clean Polls</span><span class="num">' + esc(ca) + ' / ' + esc(ra) + (s2.status === 'done' ? ' (verified_zero)' : '') + '</span></div>' +
        (s2Extra.length ? '<div class="wrap g4">' + s2Extra.join('') + '</div>' : '') +
        '<div class="small">' + esc(s2.detail || 'Requires 2 consecutive polls confirming target runtime is gone') + '</div>' +
        '<div class="small sub">Time: <span class="num" title="' + esc(T.fullTime(s2.finished_at || s2.started_at)) + '">' + esc(s2Time) + '</span></div>' +
      '</div>';

      // Step 3
      var step3Body = '';
      if (s3.status === 'waiting') {
        var rem = T.calcRemainingSec(s3.due_at, s3.wait_remaining_sec, powerReceivedAtMs);
        var tot = Number(s3.wait_total_sec || 180) || 180;
        var pct = rem !== null ? Math.max(0, Math.min(100, (1 - rem / tot) * 100)) : 0;
        step3Body =
          '<div class="step-countdown">' +
            '<span data-step3-countdown="1" data-due="' + esc(s3.due_at || '') + '" data-rem="' + esc(s3.wait_remaining_sec !== undefined && s3.wait_remaining_sec !== null ? s3.wait_remaining_sec : '') + '" data-recv="' + esc(powerReceivedAtMs) + '">' +
              esc(rem !== null ? rem : D) +
            '</span> <span class="unit">s until balance check</span>' +
          '</div>' +
          '<div class="bar" aria-hidden="true"><i data-step3-bar="1" data-tot="' + esc(tot) + '" style="width:' + pct.toFixed(1) + '%"></i></div>' +
          (s3.before_balance_ccu !== null && s3.before_balance_ccu !== undefined
            ? '<div class="kv"><span>Baseline Balance</span><span class="num">' + esc(T.num(s3.before_balance_ccu)) + ' CCU</span></div>'
            : '') +
          '<div class="small">' + esc(s3.detail || 'Waiting for remote billing settlement before measuring exact balance delta') + '</div>';
      } else if (s3.status === 'running') {
        step3Body =
          '<div class="wrap g8"><span class="spin" aria-hidden="true"></span><span class="strong">Querying settled balance delta...</span></div>' +
          (s3.before_balance_ccu !== null && s3.before_balance_ccu !== undefined
            ? '<div class="kv"><span>Baseline Balance</span><span class="num">' + esc(T.num(s3.before_balance_ccu)) + ' CCU</span></div>'
            : '');
      } else if (s3.status === 'done') {
        var isEst = !!s3.ccu_is_estimate;
        step3Body =
          '<div class="kv"><span>Pre-Stop Balance</span><span class="num">' + esc(T.num(s3.before_balance_ccu)) + ' CCU</span></div>' +
          '<div class="kv"><span>Post-Stop Balance</span><span class="num">' + esc(T.num(s3.after_balance_ccu)) + ' CCU</span></div>' +
          '<div class="kv"><span class="strong">Session Cost (' + (isEst ? 'Estimated' : 'Measured Delta') + ')</span><span class="num">' + T.numEst(s3.delta_ccu, isEst) + ' CCU</span></div>' +
          '<div class="wrap between g8 small">' +
            (s3.ledger_id ? '<span class="tag">Logged Ledger ' + esc(s3.ledger_id) + '</span>' : '<span class="tag">Recorded</span>') +
            '<span class="sub">Logged at <span class="num">' + esc(T.hms(s3.finished_at)) + '</span></span>' +
          '</div>';
      } else if (s3.status === 'failed') {
        step3Body = '<div class="mono small">' + esc(s3.detail || 'Balance delta check failed') + '</div>';
      } else {
        step3Body = '<div class="small">' + esc(s3.detail || 'Starts countdown after Step 2 confirms zero sessions, then logs exact CCU delta to ledger') + '</div>';
      }

      var step3HTML = '<div class="' + stepBoxClass(s3.status) + '">' +
        '<div class="step-head">' +
          '<div class="step-title-wrap"><span class="step-idx">3</span><span class="lab">Balance Delta &amp; Ledger</span></div>' +
          stepBadgeHTML(s3.status, 'Settling') +
        '</div>' +
        step3Body +
      '</div>';

      return '<div class="col g10" data-shutdown-job="' + esc(sh.job_id || '') + '">' +
        '<div class="wrap between g10">' +
          '<div class="wrap g10">' +
            (overall === 'running' ? '<span class="spin" aria-hidden="true"></span>' : '') +
            '<h2 class="h2">Shutdown Verification · ' + esc(targetLabel) + '</h2>' +
            '<span class="tag">' + esc(sh.accelerator || 'GPU') + '</span>' +
            '<span class="tag">' + esc(trig) + '</span>' +
            headPill +
          '</div>' +
          dismissBtn +
        '</div>' +
        '<div class="stop-steps">' + step1HTML + step2HTML + step3HTML + '</div>' +
      '</div>';
    }

    function renderStopStepsCard() {
      var box = $('#stop-steps-card');
      if (!box) return;

      var list = [];
      var seen = {};
      (powerState.active_shutdowns || []).forEach(function (sh) {
        if (sh && sh.job_id && !seen[sh.job_id]) {
          seen[sh.job_id] = true;
          list.push(sh);
        }
      });
      var rec = powerState.recent_shutdown;
      if (rec && rec.job_id && !seen[rec.job_id]) {
        if (rec.overall_status === 'running' || rec.job_id !== dismissedShutdownJobId) {
          seen[rec.job_id] = true;
          list.push(rec);
        }
      }

      // Check standalone persisted pending usage checks
      var shownCheckIds = {};
      list.forEach(function (sh) {
        var cid = sh.steps && sh.steps.step3_usage_ledger && sh.steps.step3_usage_ledger.check_id;
        if (cid !== null && cid !== undefined) shownCheckIds[String(cid)] = true;
      });
      var extraChecks = (powerState.pending_usage_checks || []).filter(function (c) {
        return c && c.status === 'pending' && !shownCheckIds[String(c.id)];
      });

      if (!list.length && !extraChecks.length) {
        box.hidden = true;
        box.innerHTML = '';
        return;
      }

      var extraHTML = '';
      if (extraChecks.length) {
        extraHTML = '<div class="flat bg-yellow-soft small">' +
          '<span class="strong">Queued balance checks (' + extraChecks.length + ', independent of new sessions):</span> ' +
          extraChecks.map(function (c) {
            var r = T.calcRemainingSec(c.due_at, c.remaining_sec, powerReceivedAtMs);
            return 'Session <span class="num">' + esc(c.session_name || ('ID ' + c.id)) + '</span> (<span class="num" data-step3-countdown="1" data-due="' + esc(c.due_at || '') + '" data-rem="' + esc(c.remaining_sec !== undefined ? c.remaining_sec : '') + '" data-recv="' + esc(powerReceivedAtMs) + '">' + esc(r !== null ? r : D) + '</span>s left)';
          }).join('; ') +
        '</div>';
      }

      box.innerHTML = list.map(renderOneShutdownHTML).join('<hr class="stop-sep">') + extraHTML;
      box.hidden = false;
    }

    function ensureBootstrapModeUI(dlg) {
      if (!dlg || $('#po-boot-mode-wrap', dlg)) return;
      var warmChk = $('#po-warm', dlg);
      var anchor = warmChk && warmChk.closest ? warmChk.closest('.po-check') : null;
      var checksBox = dlg.querySelector('.po-checks');
      if (!checksBox) return;
      var wrap = document.createElement('div');
      wrap.id = 'po-boot-mode-wrap';
      wrap.className = 'col g6';
      wrap.innerHTML =
        '<span class="lab-sm">ComfyUI Model Preload (Optional for G4)</span>' +
        '<div class="po-boot-modes" role="group" aria-label="Choose preload mode">' +
          '<button type="button" class="po-boot-btn active" data-boot-mode="none">' +
            '<span class="strong small">No Preload</span>' +
            '<span class="small sub">Fast empty boot · 0 GiB</span>' +
          '</button>' +
          '<button type="button" class="po-boot-btn" data-boot-mode="image">' +
            '<span class="strong small">Image Gen 35GiB</span>' +
            '<span class="small sub">Character / Grid models</span>' +
          '</button>' +
          '<button type="button" class="po-boot-btn" data-boot-mode="video">' +
            '<span class="strong small">Video Gen 42GiB</span>' +
            '<span class="small sub">Audio-driven shot models</span>' +
          '</button>' +
        '</div>';
      if (anchor && anchor.parentNode === checksBox) {
        checksBox.insertBefore(wrap, anchor);
      } else {
        checksBox.appendChild(wrap);
      }
      wrap.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-boot-mode]') : null;
        if (!btn || btn.disabled) return;
        var mode = btn.getAttribute('data-boot-mode') || 'none';
        if (formState.accelerator === 'CPU') mode = 'none';
        formState.bootstrapMode = mode;
        if (warmChk) warmChk.checked = (mode !== 'none');
        renderDialogDynamic();
      });
    }

    // ---------------------------------------------------------------- Power-On Dialog
    function getDialogMinutes() {
      var inp = $('#po-min');
      if (!inp) return 90;
      var v = parseFloat(inp.value);
      if (isNaN(v) || v <= 0) return 90;
      return v;
    }

    function renderDialogDynamic() {
      var dlg = $('#power-dialog');
      if (!dlg) return;

      var acc = formState.accelerator || 'G4';
      var mins = getDialogMinutes();
      var g4Rate = getRate('G4');
      var cpuRate = getRate('CPU');
      var curRate = getRate(acc);

      var btnG4 = $('#po-acc-g4', dlg);
      var btnCpu = $('#po-acc-cpu', dlg);
      if (btnG4) {
        btnG4.className = 'po-acc-btn' + (acc === 'G4' ? ' active' : '');
        btnG4.setAttribute('aria-pressed', acc === 'G4' ? 'true' : 'false');
        T.setHTML('#po-g4-rate', '~<span class="num">' + esc(T.num(g4Rate)) + '</span>' + T.estTag() + ' CCU/hr · Primary Render');
      }
      if (btnCpu) {
        btnCpu.className = 'po-acc-btn' + (acc === 'CPU' ? ' active' : '');
        btnCpu.setAttribute('aria-pressed', acc === 'CPU' ? 'true' : 'false');
        var cpuTxt = cpuRate > 0
          ? 'Typically 0 CCU · ~<span class="num">' + esc(T.num(cpuRate)) + '</span>' + T.estTag() + '/hr'
          : '0 CCU' + T.estTag() + ' · Dry-run verification';
        T.setHTML('#po-cpu-rate', cpuTxt);
      }

      dlg.querySelectorAll('[data-po-preset]').forEach(function (b) {
        var pv = parseInt(b.getAttribute('data-po-preset'), 10);
        b.className = 'btn po-preset-btn' + (pv === mins ? ' active' : '');
      });

      var estMax = curRate * mins / 60;
      T.setHTML('#po-est-hint',
        'Auto-shutdown at deadline · <b>' + esc(mins) + ' min</b> max ~<span class="num">' + esc(T.num(estMax)) + '</span>' + T.estTag() + ' CCU (direct boot does not require a CCU cap)');

      T.setHTML('#po-dog-desc',
        '<span class="strong">Remote Watchdog</span>: Direct boot aligns idle timeout with max runtime (<b>' + esc(mins) + ' min</b>, no early 20m idle cut); 15m disconnect release and total cap remain active.');

      var runChk = $('#po-run', dlg);
      var runDetail = $('#po-run-detail', dlg);
      var tasks = powerState.approved_tasks || [];
      if (runChk && runDetail) {
        if (runChk.checked) {
          var noticePrefix = formState.dogNotice
            ? ('<div class="strong">' + esc(formState.dogNotice) + '</div>')
            : '';
          if (tasks.length > 0) {
            runDetail.className = 'flat small bg-yellow-soft';
            runDetail.innerHTML = noticePrefix + '<span class="strong">Will auto-dispatch approved tasks (' + tasks.length + ', watchdog keepalive active):</span>' +
              tasks.map(function (t) {
                var tid = t.id !== undefined ? ('[' + t.id + '] ') : '';
                var tMax = (t.max_minutes !== undefined && t.max_minutes !== null && !isNaN(Number(t.max_minutes)) && Number(t.max_minutes) > 0)
                  ? Number(t.max_minutes)
                  : 120;
                var cap = t.ccu_cap !== undefined && t.ccu_cap !== null ? (' · Cap ' + T.num(t.ccu_cap) + ' CCU') : '';
                return '<div>' + esc(tid + (t.name || t.title || 'Approved Task') + ' · Max ' + tMax + ' min' + cap) + '</div>';
              }).join('');
          } else {
            runDetail.className = 'flat small bg-pink-soft';
            runDetail.innerHTML = noticePrefix + '<span class="strong">No approved tasks in queue</span> (complete 0-CCU self-check &amp; approval in Task Queue first). Leave unchecked to boot a standalone GPU.';
          }
          runDetail.hidden = false;
        } else if (formState.dogNotice) {
          runDetail.className = 'flat small bg-yellow-soft';
          runDetail.innerHTML = esc(formState.dogNotice);
          runDetail.hidden = false;
        } else {
          runDetail.hidden = true;
          runDetail.innerHTML = '';
        }
      }

      // ComfyUI preload & boot buffer calculation
      ensureBootstrapModeUI(dlg);
      var warmChk = $('#po-warm', dlg);
      if (acc === 'CPU') {
        formState.bootstrapMode = 'none';
        if (warmChk) warmChk.checked = false;
      } else if (warmChk) {
        if (warmChk.checked && formState.bootstrapMode === 'none') {
          formState.bootstrapMode = 'video';
        } else if (!warmChk.checked && formState.bootstrapMode !== 'none') {
          warmChk.checked = true;
        }
      }
      var bootMode = formState.bootstrapMode || 'none';
      dlg.querySelectorAll('[data-boot-mode]').forEach(function (b) {
        var bm = b.getAttribute('data-boot-mode');
        b.disabled = (acc === 'CPU' && bm !== 'none');
        b.className = 'po-boot-btn' + (bm === bootMode ? ' active' : '');
        b.setAttribute('aria-pressed', bm === bootMode ? 'true' : 'false');
      });

      var bufMin = getBootstrapBufferMinutes();
      var wantRun = !!(runChk && runChk.checked);
      var wantWarm = (bootMode !== 'none') || !!(warmChk && warmChk.checked);
      var needBuffer = wantRun || wantWarm;
      var minLimit = bufMin + 2;
      var minSuggest = Math.floor(minLimit) + 1;
      var netMinutes = Math.max(0, Math.round((mins - bufMin) * 10) / 10);
      var tooShortForBoot = needBuffer && (mins <= minLimit);
      var firstTask = (tasks && tasks.length > 0) ? tasks[0] : null;
      var firstTaskMaxMin = null;
      if (firstTask) {
        var rawTaskMax = Number(firstTask.max_minutes);
        if (!isNaN(rawTaskMax) && rawTaskMax > 0) {
          firstTaskMaxMin = rawTaskMax;
        } else if (powerState.defaults && powerState.defaults.first_approved_max_minutes && !isNaN(Number(powerState.defaults.first_approved_max_minutes))) {
          firstTaskMaxMin = Number(powerState.defaults.first_approved_max_minutes);
        } else {
          firstTaskMaxMin = 120;
        }
      }
      var needPowerForTask = firstTaskMaxMin !== null ? Math.ceil(firstTaskMaxMin + bufMin) : null;
      var maxAllowTaskMin = Math.max(1, Math.floor(mins - bufMin));
      var tooShortForTask = !!(wantRun && firstTask && firstTaskMaxMin !== null && ((mins - bufMin) + 1e-9 < firstTaskMaxMin));

      var modeDescTxt = bootMode === 'image' ? '(Current: Image Gen 35GiB)'
        : (bootMode === 'video' ? '(Current: Video Gen 42GiB)' : '(Current: No preload)');
      T.setHTML('#po-warm-desc',
        '<span class="strong">Preload models &amp; start ComfyUI on boot</span> ' + esc(modeDescTxt) + ' · ~<span class="num">' + esc(bufMin) + '</span>' + T.estTag() + ' min' +
        (acc === 'CPU' ? ' · N/A on CPU' : ''));

      var bufHint = $('#po-buffer-hint', dlg);
      if (!bufHint) {
        var checksWrap = dlg.querySelector('.po-checks');
        if (checksWrap) {
          bufHint = document.createElement('div');
          bufHint.id = 'po-buffer-hint';
          bufHint.className = 'flat small bg-yellow-soft';
          checksWrap.appendChild(bufHint);
        }
      }
      if (bufHint) {
        if (needBuffer) {
          if (tooShortForBoot) {
            bufHint.className = 'flat small bg-red-soft';
            bufHint.innerHTML =
              '<span class="strong">Insufficient runtime budget:</span> Booting ComfyUI reserves ~<span class="num">' + esc(bufMin) + '</span>' + T.estTag() +
              ' min, leaving under 2 min of usable inference time out of <span class="num">' + esc(mins) + '</span> min. Set at least <span class="num">' +
              esc(minSuggest) + '</span> min, or uncheck ComfyUI preload / Run approved tasks after boot.';
          } else if (tooShortForTask) {
            bufHint.className = 'flat small bg-red-soft';
            bufHint.innerHTML =
              '<span class="strong">Runtime too short for first approved task:</span> First task max runtime is <span class="num">' + esc(firstTaskMaxMin) +
              '</span> min plus ~<span class="num">' + esc(bufMin) + '</span>' + T.estTag() +
              ' min startup buffer (net remaining <span class="num">' + esc(netMinutes) + '</span> min). Set at least <span class="num">' +
              esc(needPowerForTask) + '</span> min, or reduce task max runtime to <span class="num">' + esc(maxAllowTaskMin) + '</span> min or less.';
          } else {
            bufHint.className = 'flat small bg-yellow-soft';
            bufHint.innerHTML =
              'Reserves ~<span class="num">' + esc(bufMin) + '</span>' + T.estTag() +
              ' min for startup, leaving ~<span class="num">' + esc(netMinutes) + '</span>' + T.estTag() + ' min net runtime' +
              (wantRun && firstTaskMaxMin !== null ? (' (covers first task max <span class="num">' + esc(firstTaskMaxMin) + '</span> min)') : '') + '.';
          }
          bufHint.hidden = false;
        } else {
          bufHint.className = 'flat small bg-blue-soft';
          bufHint.innerHTML =
            'ComfyUI preload and auto-run disabled; full <span class="num">' + esc(mins) + '</span> min available for empty-instance checks or manual use.';
          bufHint.hidden = false;
        }
      }

      // Preflight fresh balance & active instances
      if (formState.preflightLoading) {
        T.setHTML('#po-pre-bal', '<span class="spin" aria-hidden="true"></span> Checking...');
        T.setHTML('#po-pre-sess', '<span class="spin" aria-hidden="true"></span> Verifying...');
      } else {
        var u = formState.preflightUsage;
        if (u && u.balance_ccu !== null && u.balance_ccu !== undefined) {
          var mockBadge = u.source === 'mock' ? ' <span class="tag bg-pink">Demo</span>' : '';
          T.setHTML('#po-pre-bal',
            '<span class="num">' + esc(T.num(u.balance_ccu)) + ' CCU</span>' + mockBadge +
            (u.measured_at ? ' <span class="sub">(' + esc(T.hms(u.measured_at)) + ' measured)</span>' : ''));
        } else {
          T.setHTML('#po-pre-bal', '<span class="sub">' + (formState.preflightError ? 'Check failed — see error below' : 'No reading yet') + '</span>');
        }

        var sObj = formState.preflightSessions;
        if (sObj && Array.isArray(sObj.sessions)) {
          var cnt = sObj.sessions.length;
          if (cnt === 0) {
            T.setHTML('#po-pre-sess', '<span class="num">0</span> <span class="sub">(clean, no active instances)</span>');
          } else {
            var names = sObj.sessions.map(function (s) { return esc(T.sessName(s)) + ' (' + esc(s.accelerator || '?') + ')'; }).join(', ');
            T.setHTML('#po-pre-sess', '<span class="num">' + cnt + '</span> · <span class="small">' + names + '</span>');
          }
        } else {
          T.setHTML('#po-pre-sess', '<span class="sub">' + (formState.preflightError ? 'Query failed' : 'Unknown') + '</span>');
        }
      }

      var preErr = $('#po-pre-err', dlg);
      if (preErr) {
        if (formState.preflightError) {
          preErr.innerHTML = '<div class="wrap between g8"><span class="strong">Preflight check failed:</span>' +
            '<button type="button" class="btn btn-sm" id="po-retry-preflight">Retry</button></div>' +
            '<div class="mono">' + esc(formState.preflightError) + '</div>';
          preErr.hidden = false;
          var retryBtn = $('#po-retry-preflight', preErr);
          if (retryBtn) retryBtn.onclick = runPreflight;
        } else {
          preErr.hidden = true;
          preErr.innerHTML = '';
        }
      }

      // In-modal live status & submit error
      var liveBox = $('#po-live-status', dlg);
      var po = powerState.active_power_on;
      if (liveBox) {
        var htmlParts = [];
        if (formState.submitError) {
          htmlParts.push('<div class="flat bg-red-soft"><span class="strong">Boot request rejected or failed:</span><div class="mono">' + esc(formState.submitError) + '</div></div>');
        }
        if (po && (po.status === 'running' || (formState.submittedJobId && po.job_id === formState.submittedJobId))) {
          var cls = po.status === 'failed' ? 'bg-red-soft' : (po.status === 'ready' ? 'bg-green-soft' : 'bg-yellow-soft');
          htmlParts.push('<div class="flat col g8 ' + cls + '">' + renderPowerOnProgressHTML(po, true) + '</div>');
        }
        liveBox.innerHTML = htmlParts.join('');
        liveBox.hidden = htmlParts.length === 0;
      }

      // Submit button state
      var subBtn = $('#po-submit', dlg);
      var cancelBtn = $('#po-cancel', dlg);
      var runningJob = !!(po && po.status === 'running');
      var noApprovedBlock = !!(runChk && runChk.checked && (!tasks || tasks.length === 0));
      if (subBtn) {
        if (formState.submitting || runningJob) {
          subBtn.disabled = true;
          subBtn.innerHTML = '<span class="spin" aria-hidden="true"></span> Booting...';
        } else if (tooShortForBoot) {
          subBtn.disabled = true;
          subBtn.textContent = 'Need at least ' + minSuggest + ' min';
        } else if (tooShortForTask) {
          subBtn.disabled = true;
          subBtn.textContent = 'Need at least ' + needPowerForTask + ' min';
        } else if (noApprovedBlock) {
          subBtn.disabled = true;
          subBtn.textContent = 'No Approved Tasks (Uncheck)';
        } else {
          subBtn.disabled = false;
          subBtn.textContent = 'Confirm Boot';
        }
      }
      if (cancelBtn) {
        cancelBtn.textContent = runningJob ? 'Run in Background' : 'Cancel';
      }
    }

    function runPreflight() {
      formState.preflightLoading = true;
      formState.preflightError = null;
      renderDialogDynamic();
      return T.api('/api/power/preflight', { method: 'POST', body: {} }).then(function (res) {
        formState.preflightLoading = false;
        if (res && res.usage) {
          formState.preflightUsage = res.usage;
          if (hooks.onPreflightUsage) hooks.onPreflightUsage(res.usage);
        }
        if (res && res.sessions) {
          formState.preflightSessions = res.sessions;
          if (hooks.onPreflightSessions) hooks.onPreflightSessions(res.sessions);
        }
        if (res && res.rates) powerState.rates = Object.assign({}, powerState.rates, res.rates);
        if (res && Array.isArray(res.approved_tasks)) powerState.approved_tasks = res.approved_tasks;
        if (res && res.defaults) {
          powerState.defaults = Object.assign({}, powerState.defaults, res.defaults);
          var nameInp = $('#po-name');
          if (nameInp && !formState.nameTouched && res.defaults.session_name) {
            var defName = String(res.defaults.session_name);
            if (formState.accelerator === 'CPU' && /^g4-/i.test(defName)) {
              defName = 'cpu-' + defName.slice(3);
            } else if (formState.accelerator === 'G4' && /^cpu-/i.test(defName)) {
              defName = 'g4-' + defName.slice(4);
            }
            nameInp.value = defName;
          }
        }
        renderDialogDynamic();
      }, function (err) {
        formState.preflightLoading = false;
        formState.preflightError = err && err.message ? err.message : String(err);
        renderDialogDynamic();
      });
    }

    function setAccelerator(acc) {
      var nextAcc = String(acc || 'G4').toUpperCase() === 'CPU' ? 'CPU' : 'G4';
      formState.accelerator = nextAcc;
      var nameInp = $('#po-name');
      if (nameInp && !formState.nameTouched) {
        var cur = nameInp.value.trim();
        if (!cur) {
          nameInp.value = defaultSessionName(nextAcc);
        } else if (nextAcc === 'CPU' && /^g4-/i.test(cur)) {
          nameInp.value = 'cpu-' + cur.slice(3);
        } else if (nextAcc === 'G4' && /^cpu-/i.test(cur)) {
          nameInp.value = 'g4-' + cur.slice(4);
        }
      }
      var warmChk = $('#po-warm');
      if (nextAcc === 'CPU') {
        formState.bootstrapMode = 'none';
        if (warmChk) warmChk.checked = false;
      }
      renderDialogDynamic();
    }

    function openPowerDialog(presetAccelerator) {
      var dlg = $('#power-dialog');
      if (!dlg) return;

      var defs = powerState.defaults || {};
      var initAcc = presetAccelerator
        ? (String(presetAccelerator).toUpperCase() === 'CPU' ? 'CPU' : 'G4')
        : (String(defs.accelerator || 'G4').toUpperCase() === 'CPU' ? 'CPU' : 'G4');

      formState.accelerator = initAcc;
      var defMode = String(defs.bootstrap_mode || '').toLowerCase();
      if (initAcc === 'CPU') {
        formState.bootstrapMode = 'none';
      } else if (defMode === 'image' || defMode === 'video' || defMode === 'none') {
        formState.bootstrapMode = defMode;
      } else {
        formState.bootstrapMode = defs.bootstrap_comfy ? 'video' : 'none';
      }
      formState.nameTouched = false;
      formState.submitError = null;
      formState.dogNotice = null;
      formState.submitting = false;
      formState.submittedJobId = null;
      if (hooks.getInitialUsage) formState.preflightUsage = hooks.getInitialUsage();
      if (hooks.getInitialSessions) formState.preflightSessions = hooks.getInitialSessions();

      var nameInp = $('#po-name', dlg);
      if (nameInp) nameInp.value = defaultSessionName(initAcc);

      var minInp = $('#po-min', dlg);
      if (minInp) minInp.value = String(defs.max_minutes || 90);

      var dogChk = $('#po-dog', dlg);
      if (dogChk) dogChk.checked = defs.watchdog !== false;

      // Safety rule: "Run approved tasks after boot" MUST always start unchecked
      var runChk = $('#po-run', dlg);
      if (runChk) runChk.checked = false;

      var warmChk = $('#po-warm', dlg);
      if (warmChk) warmChk.checked = (initAcc === 'G4' && formState.bootstrapMode !== 'none');

      renderDialogDynamic();
      if (!dlg.open) {
        dlg.showModal();
      }
      runPreflight();
    }

    function submitPowerOn() {
      var dlg = $('#power-dialog');
      if (!dlg || formState.submitting) return;
      var runChk = $('#po-run', dlg);
      var wantRun = !!(runChk && runChk.checked);
      if (wantRun && (!powerState.approved_tasks || !powerState.approved_tasks.length)) {
        formState.submitError = 'No approved tasks are ready in queue. Uncheck "Run approved tasks after boot" to boot a standalone GPU.';
        renderDialogDynamic();
        return;
      }

      var nameInp = $('#po-name', dlg);
      var sName = nameInp ? nameInp.value.trim() : '';
      if (!sName) sName = defaultSessionName(formState.accelerator);

      var mins = getDialogMinutes();
      var dogChk = $('#po-dog', dlg);
      var warmChk = $('#po-warm', dlg);
      var bootMode = formState.accelerator === 'CPU' ? 'none' : (formState.bootstrapMode || (warmChk && warmChk.checked ? 'video' : 'none'));
      var wantWarm = (bootMode !== 'none') || !!(warmChk && warmChk.checked);
      var bufMin = getBootstrapBufferMinutes();
      if ((wantWarm || wantRun) && mins <= bufMin + 2) {
        var minSuggest = Math.floor(bufMin + 2) + 1;
        formState.submitError =
          'Max runtime (' + mins + ' min) is too short for ComfyUI startup buffer (' + bufMin + ' min). Set at least ' + minSuggest + ' min or uncheck preload / Run approved tasks after boot.';
        renderDialogDynamic();
        return;
      }
      if (wantRun && powerState.approved_tasks && powerState.approved_tasks.length) {
        var firstTask = powerState.approved_tasks[0] || {};
        var rawTaskMax = Number(firstTask.max_minutes);
        var firstTaskMaxMin = (!isNaN(rawTaskMax) && rawTaskMax > 0)
          ? rawTaskMax
          : (powerState.defaults && powerState.defaults.first_approved_max_minutes && !isNaN(Number(powerState.defaults.first_approved_max_minutes))
            ? Number(powerState.defaults.first_approved_max_minutes)
            : 120);
        if ((mins - bufMin) + 1e-9 < firstTaskMaxMin) {
          var needPowerForTask = Math.ceil(firstTaskMaxMin + bufMin);
          var maxAllowTaskMin = Math.max(1, Math.floor(mins - bufMin));
          formState.submitError =
            'Boot runtime (' + mins + ' min minus ' + bufMin + ' min startup buffer) cannot cover the first approved task (max ' + firstTaskMaxMin + ' min): set at least ' +
            needPowerForTask + ' min or shorten the task cap to ' + maxAllowTaskMin + ' min or less.';
          renderDialogDynamic();
          return;
        }
      }

      formState.submitting = true;
      formState.submitError = null;
      dismissedPowerJobId = null;
      renderDialogDynamic();

      T.api('/api/power/on', {
        method: 'POST',
        body: {
          accelerator: formState.accelerator,
          session_name: sName,
          max_minutes: mins,
          watchdog: dogChk ? !!dogChk.checked : true,
          run_approved_tasks: wantRun,
          bootstrap_mode: bootMode,
          bootstrap_comfy: bootMode !== 'none'
        }
      }).then(function (res) {
        formState.submitting = false;
        var po = res && res.power_on ? res.power_on : null;
        if (po) {
          formState.submittedJobId = po.job_id || null;
          powerState.active_power_on = po;
          renderPowerOnCard();
          renderDialogDynamic();
          syncFastPoll();
          if (po.status === 'ready') {
            if (hooks.onSessionsChanged) hooks.onSessionsChanged();
            setTimeout(function () {
              if (dlg.open) dlg.close();
            }, 500);
          }
        }
      }, function (err) {
        formState.submitting = false;
        formState.submitError = err && err.message ? err.message : String(err);
        renderDialogDynamic();
      });
    }

    // ---------------------------------------------------------------- Shutdown & Orphan Unassign
    function triggerStopSession(sessionName, triggerBtn) {
      if (!sessionName || isStoppingSession(sessionName)) return;
      if (triggerBtn) {
        triggerBtn.disabled = true;
        triggerBtn.classList.add('busy');
        triggerBtn.innerHTML = '<span class="spin" aria-hidden="true"></span> Stopping...';
      }
      return T.api('/api/sessions/' + encodeURIComponent(sessionName) + '/stop', {
        method: 'POST',
        body: {}
      }).then(function (res) {
        if (res && res.shutdown) {
          upsertShutdownLocal(res.shutdown);
        } else {
          loadPowerState();
        }
        if (hooks.onSessionsChanged) hooks.onSessionsChanged();
        var card = $('#stop-steps-card');
        if (card && !card.hidden && card.scrollIntoView) {
          card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
      }, function (err) {
        if (hooks.onActionError) hooks.onActionError('Stop request failed: ' + (err && err.message ? err.message : String(err)));
        if (triggerBtn) {
          triggerBtn.disabled = false;
          triggerBtn.classList.remove('busy');
          triggerBtn.textContent = 'Stop';
        }
      });
    }

    function openOrphanConfirm(sessionObj) {
      var dlg = $('#orphan-dialog');
      if (!dlg || !sessionObj || !sessionObj.endpoint) return;
      orphanTarget = sessionObj;
      orphanSubmitting = false;
      T.setHTML('#orp-target-info',
        '<div class="kv"><span>Ownership</span><span class="strong">Managed Late Orphan (unnamed)</span></div>' +
        '<div class="kv"><span>GPU</span><span class="num">' + esc(sessionObj.accelerator || D) + '</span></div>' +
        '<div class="kv"><span>Endpoint</span><span class="mono">' + esc(sessionObj.endpoint) + '</span></div>' +
        '<div class="kv"><span>First Seen</span><span class="num">' + esc(T.fullTime(sessionObj.first_seen)) + '</span></div>');
      var errEl = $('#orp-error', dlg);
      if (errEl) { errEl.hidden = true; errEl.textContent = ''; }
      var okBtn = $('#orp-confirm-btn', dlg);
      if (okBtn) { okBtn.disabled = false; okBtn.textContent = 'Unassign This Endpoint'; }
      if (!dlg.open) dlg.showModal();
    }

    function submitOrphanUnassign() {
      var dlg = $('#orphan-dialog');
      if (!dlg || !orphanTarget || !orphanTarget.endpoint || orphanSubmitting) return;
      orphanSubmitting = true;
      var okBtn = $('#orp-confirm-btn', dlg);
      var errEl = $('#orp-error', dlg);
      if (errEl) errEl.hidden = true;
      if (okBtn) {
        okBtn.disabled = true;
        okBtn.innerHTML = '<span class="spin" aria-hidden="true"></span> Unassigning...';
      }
      T.api('/api/sessions/orphan/unassign', {
        method: 'POST',
        body: { endpoint: orphanTarget.endpoint }
      }).then(function (res) {
        orphanSubmitting = false;
        if (dlg.open) dlg.close();
        if (res && res.shutdown) {
          upsertShutdownLocal(res.shutdown);
        } else {
          loadPowerState();
        }
        if (hooks.onSessionsChanged) hooks.onSessionsChanged();
      }, function (err) {
        orphanSubmitting = false;
        if (okBtn) {
          okBtn.disabled = false;
          okBtn.textContent = 'Unassign This Endpoint';
        }
        if (errEl) {
          errEl.textContent = 'Unassign failed: ' + (err && err.message ? err.message : String(err));
          errEl.hidden = false;
        }
      });
    }

    // ---------------------------------------------------------------- Session Badge & Protection Helpers
    function sessionBadgesHTML(s) {
      var owner = T.sessOwner(s);
      var parts = [];
      if (owner === 'panel_orphan') {
        parts.push('<span class="pill bg-red">Managed Orphan · Billing</span>');
      } else if (owner === 'external') {
        parts.push('<span class="pill bg-blue-soft">External Project · Read-Only</span>');
      } else if (owner === 'unknown') {
        parts.push('<span class="pill bg-pink-soft">Unknown [?] · Alert Only</span>');
      } else {
        parts.push('<span class="pill bg-yellow">' + (isStoppingSession(s.name) ? 'Verifying Stop...' : 'Online') + '</span>');
      }
      if (s.recovered) {
        parts.push('<span class="pill bg-blue-soft" title="Automatically recovered after restart' + (s.recovered_at ? ' (' + esc(T.fullTime(s.recovered_at)) + ')' : '') + '">Recovered</span>');
      }
      if (s.missing_streak === 1) {
        parts.push('<span class="tag" title="Absent on 1 poll; requires 2 consecutive misses to confirm zero">Missed 1/2</span>');
      }
      return parts.join('');
    }

    function sessionProtectionHTML(s, recvAtMs) {
      var owner = T.sessOwner(s);
      if (owner === 'panel_orphan') {
        return 'Criterion: unnamed late-allocated instance created during this boot';
      }
      if (owner === 'external') {
        return 'Detected via external colab_sessions.json' + (s.external_name ? ' (session ' + esc(s.external_name) + ')' : '') + ' — read-only, never terminated';
      }
      if (owner === 'unknown') {
        return 'Not created by this boot (possibly another project or workstation) — alert only, never terminated';
      }
      var chunks = [];
      var rem = T.calcRemainingSec(s.auto_stop_at, s.remaining_seconds, recvAtMs);
      if (rem !== null) {
        chunks.push('Auto-stop in <b class="num" data-auto-stop="1" data-due="' + esc(s.auto_stop_at || '') + '" data-rem="' + esc(s.remaining_seconds !== null && s.remaining_seconds !== undefined ? s.remaining_seconds : '') + '" data-recv="' + esc(recvAtMs || Date.now()) + '">' + esc(T.countdownText(rem)) + '</b>' +
          (s.auto_stop_at ? ' (by ' + esc(T.clock(s.auto_stop_at)) + ')' : ''));
      } else if (s.max_minutes) {
        chunks.push('Max ' + esc(s.max_minutes) + ' min');
      }
      if (s.watchdog === true) chunks.push('Watchdog ON');
      else if (s.watchdog === false) chunks.push('Watchdog OFF');
      if (s.bootstrap_comfy) chunks.push('ComfyUI');
      return chunks.length ? chunks.join(' · ') : 'Managed session';
    }

    function sessionActionHTML(s) {
      if (T.canStop(s)) {
        var stopping = isStoppingSession(s.name);
        return '<button type="button" class="btn bg-red btn-sm" data-stop-session="' + esc(s.name) + '"' + (stopping ? ' disabled' : '') + '>' +
          (stopping ? 'Stopping...' : 'Stop') + '</button>';
      }
      if (T.canUnassignOrphan(s)) {
        return '<button type="button" class="btn bg-red btn-sm" data-unassign-orphan="' + esc(s.endpoint) + '">Unassign Only This</button>';
      }
      return '<span class="sub small">Protected</span>';
    }

    // ---------------------------------------------------------------- Live 1s Countdown Ticker
    function tickCountdowns() {
      document.querySelectorAll('[data-step3-countdown]').forEach(function (el) {
        var due = el.getAttribute('data-due');
        var remAttr = el.getAttribute('data-rem');
        var recv = parseInt(el.getAttribute('data-recv') || '0', 10);
        var r = T.calcRemainingSec(due || null, remAttr !== '' ? Number(remAttr) : null, recv);
        if (r !== null) {
          el.textContent = String(r);
          var box = el.closest ? el.closest('.step-box') : null;
          if (box) {
            var bar = box.querySelector('[data-step3-bar]');
            if (bar) {
              var tot = Number(bar.getAttribute('data-tot') || '180') || 180;
              var pct = Math.max(0, Math.min(100, (1 - r / tot) * 100));
              bar.style.width = pct.toFixed(1) + '%';
            }
          }
        }
      });

      document.querySelectorAll('[data-auto-stop]').forEach(function (el) {
        var due = el.getAttribute('data-due');
        var remAttr = el.getAttribute('data-rem');
        var recv = parseInt(el.getAttribute('data-recv') || '0', 10);
        var r = T.calcRemainingSec(due || null, remAttr !== '' ? Number(remAttr) : null, recv);
        if (r !== null) {
          el.textContent = T.countdownText(r);
        }
      });
    }

    // ---------------------------------------------------------------- Event Bindings
    function bindEvents() {
      var dlg = $('#power-dialog');
      if (dlg) {
        var g4Btn = $('#po-acc-g4', dlg);
        var cpuBtn = $('#po-acc-cpu', dlg);
        if (g4Btn) g4Btn.addEventListener('click', function () { setAccelerator('G4'); });
        if (cpuBtn) cpuBtn.addEventListener('click', function () { setAccelerator('CPU'); });

        var nameInp = $('#po-name', dlg);
        if (nameInp) nameInp.addEventListener('input', function () { formState.nameTouched = true; });

        var minInp = $('#po-min', dlg);
        if (minInp) minInp.addEventListener('input', renderDialogDynamic);

        dlg.querySelectorAll('[data-po-preset]').forEach(function (b) {
          b.addEventListener('click', function () {
            if (minInp) minInp.value = b.getAttribute('data-po-preset');
            renderDialogDynamic();
          });
        });

        var dogChkBind = $('#po-dog', dlg);
        var runChkBind = $('#po-run', dlg);
        var warmChkBind = $('#po-warm', dlg);
        if (runChkBind) {
          runChkBind.addEventListener('change', function () {
            formState.dogNotice = null;
            if (runChkBind.checked && dogChkBind && !dogChkBind.checked) {
              dogChkBind.checked = true;
              formState.dogNotice = 'Remote Watchdog was auto-enabled because "Run approved tasks after boot" requires watchdog protection.';
            }
            renderDialogDynamic();
          });
        }
        if (dogChkBind) {
          dogChkBind.addEventListener('change', function () {
            formState.dogNotice = null;
            if (!dogChkBind.checked && runChkBind && runChkBind.checked) {
              runChkBind.checked = false;
              formState.dogNotice = 'Disabled Remote Watchdog and automatically unchecked "Run approved tasks after boot" to prevent idle burn.';
            }
            renderDialogDynamic();
          });
        }
        if (warmChkBind) {
          warmChkBind.addEventListener('change', function () {
            if (!warmChkBind.checked) {
              formState.bootstrapMode = 'none';
            } else if (formState.bootstrapMode === 'none') {
              formState.bootstrapMode = 'video';
            }
            renderDialogDynamic();
          });
        }

        var subBtn = $('#po-submit', dlg);
        if (subBtn) subBtn.addEventListener('click', submitPowerOn);

        var cancelBtn = $('#po-cancel', dlg);
        if (cancelBtn) cancelBtn.addEventListener('click', function () { dlg.close(); });

        dlg.addEventListener('close', function () {
          dlg.returnValue = '';
        });
      }

      var orpDlg = $('#orphan-dialog');
      if (orpDlg) {
        var okBtn = $('#orp-confirm-btn', orpDlg);
        var cancelOrp = $('#orp-cancel-btn', orpDlg);
        if (okBtn) okBtn.addEventListener('click', submitOrphanUnassign);
        if (cancelOrp) cancelOrp.addEventListener('click', function () { orpDlg.close(); });
        orpDlg.addEventListener('close', function () {
          orpDlg.returnValue = '';
          orphanTarget = null;
        });
      }

      document.addEventListener('click', function (ev) {
        var t = ev.target;
        if (!t || !t.closest) return;

        var stopBtn = t.closest('[data-stop-session]');
        if (stopBtn) {
          var sName = stopBtn.getAttribute('data-stop-session');
          if (sName) triggerStopSession(sName, stopBtn);
          return;
        }

        var orpBtn = t.closest('[data-unassign-orphan]');
        if (orpBtn) {
          var ep = orpBtn.getAttribute('data-unassign-orphan');
          var sessions = hooks.getInitialSessions ? hooks.getInitialSessions() : null;
          var list = (sessions && Array.isArray(sessions.sessions)) ? sessions.sessions : [];
          var found = null;
          for (var i = 0; i < list.length; i++) {
            if (list[i] && list[i].endpoint === ep) { found = list[i]; break; }
          }
          if (!found && ep) found = { endpoint: ep, accelerator: 'Unknown', panel_orphan: true, can_unassign_orphan: true };
          if (found) openOrphanConfirm(found);
          return;
        }

        var disPo = t.closest('[data-dismiss-power]');
        if (disPo) {
          dismissedPowerJobId = disPo.getAttribute('data-dismiss-power') || '__dismissed__';
          renderPowerOnCard();
          return;
        }

        var disSh = t.closest('[data-dismiss-shutdown]');
        if (disSh) {
          dismissedShutdownJobId = disSh.getAttribute('data-dismiss-shutdown') || '__dismissed__';
          renderStopStepsCard();
        }
      });

      setInterval(tickCountdowns, 1000);
    }

    bindEvents();

    return {
      openPowerDialog: openPowerDialog,
      triggerStopSession: triggerStopSession,
      loadPowerState: loadPowerState,
      applyPowerPayload: applyPowerPayload,
      upsertShutdownLocal: upsertShutdownLocal,
      getState: function () { return powerState; },
      getRate: getRate,
      isStoppingSession: isStoppingSession,
      sessionBadgesHTML: sessionBadgesHTML,
      sessionProtectionHTML: sessionProtectionHTML,
      sessionActionHTML: sessionActionHTML
    };
  }

  global.FGPower = {
    create: createPowerController
  };
})(window);
