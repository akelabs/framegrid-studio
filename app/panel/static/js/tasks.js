/* =========================================================================
   FrameGrid Studio - Task Queue, Shot Script Editor, Budget Approval & Run Monitor
   Covers:
   - Storyboard pacing calculator (24fps, 17k+5 valid frames, 1.05s silence trim,
     <=3.6 chars/sec limit, recommended frame bump)
   - tasks.html: filter tabs, queue reorder, delete/edit/run actions, 3+1 create cards
   - task_edit.html: live per-shot editing, max 3 reference images, voice match hints,
     0-CCU self-check, Budget Approval (empty CCU cap by default, >30 strong warning)
   - task_run.html: Start Run, Pause After Shot, Abort & Stop confirmation, shot QC,
     live log drawer, embedded power.js shutdown verification card
   Rules: zero hardcoded color literals (use pop.css classes only); escape dynamic
          strings via FG.esc(); tag all estimates with FG.estTag(); never inline
          checked attributes on approval/auto-run inputs.
   ========================================================================= */
(function (global) {
  'use strict';

  var T = global.FG;
  if (!T) return;
  var $ = T.$, esc = T.esc, D = T.DASH;

  // ---------------------------------------------------------------- Status & Profile Dictionaries
  var STATUS_META = {
    draft: { label: 'Draft · Needs Check', cls: 'bg-white', cardBg: 'bg-white' },
    self_check_failed: { label: 'Self-Check Failed', cls: 'bg-red-soft', cardBg: 'bg-red-soft' },
    pending_approval: { label: 'Check Passed · Needs Approval', cls: 'bg-pink-soft', cardBg: 'bg-pink-soft' },
    approved: { label: 'Approved · Queued', cls: 'bg-yellow', cardBg: 'bg-yellow-soft' },
    queued: { label: 'Queued', cls: 'bg-yellow', cardBg: 'bg-yellow-soft' },
    running: { label: 'Running', cls: 'bg-yellow', cardBg: 'bg-yellow-soft' },
    paused: { label: 'Paused', cls: 'bg-blue-soft', cardBg: 'bg-blue-soft' },
    interrupted: { label: 'Interrupted · Resumable', cls: 'bg-red-soft', cardBg: 'bg-red-soft' },
    completed: { label: 'Completed', cls: 'bg-green', cardBg: 'bg-green-soft' },
    aborted: { label: 'Aborted', cls: 'bg-red-soft', cardBg: 'bg-red-soft' },
    failed: { label: 'Failed', cls: 'bg-red-soft', cardBg: 'bg-red-soft' }
  };

  var PROFILE_META = {
    speed: { label: 'Speed (speed)', short: 'Speed', desc: '1 seed per shot, default baseline' },
    standard: { label: 'Standard (standard)', short: 'Standard', desc: '2 seeds on key shots, 1 seed on standard shots' },
    quality: { label: 'Quality (quality · uncalibrated)', short: 'Quality (uncalibrated)', desc: 'Uncalibrated: falls back to speed sampling parameters at runtime' }
  };

  function statusMeta(st) {
    return STATUS_META[st] || { label: st || 'Unknown', cls: 'bg-white', cardBg: 'bg-white' };
  }

  function profileLabel(prof) {
    return (PROFILE_META[prof] && PROFILE_META[prof].short) || (prof || 'speed');
  }

  function formatHHMM(isoStr) {
    if (!isoStr) return '';
    var d = new Date(isoStr);
    if (isNaN(d.getTime())) return '';
    var p = function (n) { return n < 10 ? '0' + n : String(n); };
    return p(d.getHours()) + ':' + p(d.getMinutes());
  }

  // ---------------------------------------------------------------- Shared Shell Runtime Status
  function initShell() {
    var env = null, health = null, envErr = null;
    function render() {
      T.setHTML('#env-nav', T.envHTML(env, health, envErr));
      T.setHTML('#env-main', T.envHTML(env, health, envErr));
      var mp = T.modePill(health);
      T.setHTML('#mode-pill', mp);
      T.setHTML('#m-mode', mp);
      var host = env
        ? ('Runtime ' + (env.host || 'unknown') + (env.colab && env.colab.available ? ' · colab ready' : ' · colab unavailable'))
        : (envErr ? 'Runtime unreachable' : 'Runtime loading...');
      T.setText('#m-host', host);
    }
    T.api('/api/health').then(function (h) { health = h; render(); }, function () {});
    T.api('/api/env').then(function (e) { env = e; render(); }, function (e) { envErr = e; render(); });
    T.fixLinks();
  }

  // ---------------------------------------------------------------- Storyboard Calculator (24fps, 17k+5, <=3.6 chars/sec)
  function isValidFrames(n) {
    var f = Number(n);
    return Number.isInteger(f) && f >= 5 && (f - 5) % 17 === 0;
  }

  function validFrameOptions(maxK) {
    var limit = maxK || 24;
    var out = [];
    for (var k = 2; k <= limit; k++) {
      out.push(17 * k + 5);
    }
    return out;
  }

  // Strip <d></d> tags, [Mandarin]/[English] tags, whitespace, and punctuation to count spoken characters
  function countSpokenChars(text) {
    if (!text) return 0;
    var s = String(text)
      .replace(/<\/?d>/gi, '')
      .replace(/\[[A-Za-z0-9_\-\s]+\]/g, '')
      .replace(/[\s\uFF0C\u3002\uFF01\uFF1F\u3001\uFF1B\uFF1A\u201C\u201D\u2018\u2019\uFF08\uFF09\u3010\u3011\u300A\u300B\u3008\u3009\u300C\u300D\u300E\u300F,.!?;:'"()\[\]{}\-\u2014\u2026\u00B7~`@#$%^&*+=|\\/<>]+/g, '');
    return s.length;
  }

  function extractDialogueFromPrompt(prompt) {
    if (!prompt) return '';
    var matches = [];
    var re = /<d>([\s\S]*?)<\/d>/gi;
    var m;
    while ((m = re.exec(String(prompt))) !== null) {
      var seg = String(m[1] || '').replace(/^\s*\[[^\]]+\]\s*/i, '').trim();
      if (seg) matches.push(seg);
    }
    return matches.join('\n');
  }

  function syncDialogueIntoPrompt(prompt, dialogueText) {
    var raw = String(prompt || '');
    var clean = String(dialogueText || '').trim();
    if (!raw) {
      if (!clean) return '';
      return 'detailed_description: The speaker says to the camera, <d>[English]' + clean.replace(/\n+/g, ' ') + '</d>';
    }
    var parts = clean ? clean.split(/\n+/).map(function (x) { return x.trim(); }).filter(Boolean) : [];
    var re = /<d>([\s\S]*?)<\/d>/gi;
    var idx = 0;
    if (re.test(raw)) {
      re.lastIndex = 0;
      if (parts.length <= 1) {
        var replaced = false;
        return raw.replace(re, function (full, inner) {
          if (!replaced) {
            replaced = true;
            if (!parts.length) return '';
            var tagMatch = String(inner).match(/^\s*(\[[^\]]+\])/);
            var tag = tagMatch ? tagMatch[1] : '[English]';
            return '<d>' + tag + parts[0] + '</d>';
          }
          return '';
        });
      }
      return raw.replace(re, function (full, inner) {
        var seg = parts[idx] !== undefined ? parts[idx] : '';
        idx++;
        if (!seg) return '';
        var tagMatch = String(inner).match(/^\s*(\[[^\]]+\])/);
        var tag = tagMatch ? tagMatch[1] : '[English]';
        return '<d>' + tag + seg + '</d>';
      });
    }
    if (!parts.length) return raw;
    return raw + '\nAt 00:00.250 the speaker says, <d>[English]' + parts.join(' ') + '</d>';
  }

  function calcShotMetrics(dialogueText, frames) {
    var f = parseInt(frames, 10);
    if (isNaN(f) || f < 5) f = 5;
    var n = countSpokenChars(dialogueText);
    var totalSec = f / 24.0;
    var effSec = Math.max(0.1, totalSec - 1.05);
    var cps = n > 0 ? (n / effSec) : 0;
    var overSpeed = n > 0 && (totalSec < (n / 3.6) + 1.05 - 1e-6);
    var minTotalSec = n > 0 ? (n / 3.6 + 1.05 - 1e-6) : (73 / 24.0);
    var recFrames = 73;
    for (var k = 2; k <= 60; k++) {
      var cand = 17 * k + 5;
      if (cand / 24.0 >= minTotalSec) {
        recFrames = cand;
        break;
      }
    }
    if (n === 0) recFrames = Math.max(39, isValidFrames(f) ? f : 73);
    return {
      frames: f,
      validFrames: isValidFrames(f),
      spokenChars: n,
      totalSec: totalSec,
      effectiveSpeakSec: effSec,
      charsPerSec: cps,
      overSpeed: overSpeed,
      recommendedFrames: recFrames
    };
  }

  // Always read backend-supplied estimates so Queue and Editor numbers stay 100% consistent
  function pickBackendEstimate(obj) {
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

  // ---------------------------------------------------------------- Page 1: tasks.html
  function initListPage() {
    initShell();
    var state = {
      tasks: [],
      summary: null,
      templates: [],
      machineKeepalive: null,
      activeFilter: 'all',
      deleteTarget: null
    };

    function showErr(msg) {
      if (!msg) { $('#tasks-error').hidden = true; return; }
      T.setText('#tasks-error-text', msg);
      $('#tasks-error').hidden = false;
    }

    var P = global.FGPower ? global.FGPower.create({
      onSessionsChanged: function () { loadTasks(); },
      onPowerStateRender: function () { renderIdleBanner(); },
      onActionError: function (msg) { showErr(msg); }
    }) : null;

    function getIdleKeepaliveInfo() {
      var pTake = (P && P.getState && P.getState().takeover) || null;
      var mKeep = state.machineKeepalive || null;
      var src = (pTake && pTake.takeover_active) ? pTake
        : ((mKeep && mKeep.takeover_active) ? mKeep : null);
      if (!src) return null;
      if (!src.auto_trigger_skipped && mKeep && mKeep.auto_trigger_skipped) {
        return Object.assign({}, src, {
          auto_trigger_skipped: true,
          idle_notice: mKeep.idle_notice || src.idle_notice || ''
        });
      }
      return src;
    }

    function renderIdleBanner() {
      var banner = $('#tasks-idle-banner');
      if (!banner) return;
      var info = getIdleKeepaliveInfo();
      if (!info || !info.takeover_active || !info.auto_trigger_skipped) {
        banner.hidden = true;
        return;
      }
      var hhmm = info.keep_alive_hhmm || formatHHMM(info.keep_alive_until || info.auto_stop_at) || 'scheduled cutoff';
      var titleText = info.idle_notice || ('No runnable task found after boot. ComfyUI is idling (auto-stop at ' + hhmm + '); stop it now to avoid wasting CCU.');
      T.setText('#tasks-idle-title', titleText);

      var sName = info.session_name || info.active_session_name || '';
      var subParts = [];
      if (sName) subParts.push('Session ' + sName);
      if (info.remaining_minutes !== undefined && info.remaining_minutes !== null) {
        subParts.push('~' + Math.max(0, Math.round(Number(info.remaining_minutes))) + ' min left');
      }
      subParts.push('Auto-stop at ' + hhmm);
      T.setText('#tasks-idle-sub', subParts.join(' · '));

      var stopBtn = $('#tasks-idle-stop-btn');
      if (stopBtn) {
        if (sName) {
          var stopping = !!(P && P.isStoppingSession && P.isStoppingSession(sName));
          stopBtn.hidden = false;
          stopBtn.setAttribute('data-stop-session', sName);
          stopBtn.disabled = stopping;
          stopBtn.textContent = stopping ? 'Verifying Stop...' : 'Stop Runtime Now';
        } else {
          stopBtn.hidden = true;
        }
      }
      banner.hidden = false;
    }

    function showSuccess(html) {
      var box = $('#tasks-success');
      if (!box) return;
      if (!html) { box.hidden = true; box.innerHTML = ''; return; }
      box.innerHTML = html;
      box.hidden = false;
      T.fixLinks();
    }

    function matchFilter(t, filter) {
      var st = (t && t.status) || 'draft';
      if (filter === 'all') return true;
      if (filter === 'needs_check') return st === 'draft' || st === 'self_check_failed';
      if (filter === 'ready_queue') return st === 'pending_approval' || st === 'approved' || st === 'queued' || st === 'paused' || st === 'interrupted';
      if (filter === 'running') return st === 'running';
      if (filter === 'finished') return st === 'completed' || st === 'aborted' || st === 'failed';
      return true;
    }

    function renderFilters() {
      var list = state.tasks || [];
      var counts = {
        all: list.length,
        needs_check: list.filter(function (t) { return matchFilter(t, 'needs_check'); }).length,
        ready_queue: list.filter(function (t) { return matchFilter(t, 'ready_queue'); }).length,
        running: list.filter(function (t) { return matchFilter(t, 'running'); }).length,
        finished: list.filter(function (t) { return matchFilter(t, 'finished'); }).length
      };
      document.querySelectorAll('.filter-tab[data-filter]').forEach(function (btn) {
        var f = btn.getAttribute('data-filter');
        var active = f === state.activeFilter;
        btn.className = 'filter-tab' + (active ? ' active' : '');
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
        var cntEl = btn.querySelector('.tab-cnt');
        if (cntEl) cntEl.textContent = String(counts[f] !== undefined ? counts[f] : 0);
      });
    }

    function renderTasks() {
      renderFilters();
      var box = $('#tasks-list');
      if (!box) return;
      var all = state.tasks || [];
      var shown = all.filter(function (t) { return matchFilter(t, state.activeFilter); });
      if (!shown.length) {
        box.innerHTML = '<div class="empty">' + (all.length ? 'No tasks in this filter group.' : 'No tasks yet. Use options 1, 2, or 3 on the right to create your first task.') + '</div>';
        return;
      }

      box.innerHTML = shown.map(function (t) {
        var meta = statusMeta(t.status);
        var idxInAll = all.indexOf(t);
        var canUp = idxInAll > 0;
        var canDown = idxInAll >= 0 && idxInAll < all.length - 1;
        var isRunning = t.status === 'running';
        var canResume = t.status === 'paused' || t.status === 'interrupted';
        var est = pickBackendEstimate(t);
        var shotsCount = (est && est.shot_count) || t.selected_shot_count || t.shot_count || 0;
        var estCcu = (est && est.est_ccu !== undefined && est.est_ccu !== null) ? est.est_ccu : ((t.est_ccu !== undefined && t.est_ccu !== null) ? t.est_ccu : null);
        var estMin = (est && est.est_minutes !== undefined && est.est_minutes !== null) ? est.est_minutes : ((t.est_minutes !== undefined && t.est_minutes !== null) ? t.est_minutes : null);
        var scTag = t.self_check_passed
          ? '<span class="tag bg-green-soft">Self-Check Passed</span>'
          : (t.status === 'self_check_failed' ? '<span class="tag bg-red-soft">Self-Check Failed</span>' : '<span class="tag">Needs Check</span>');
        var ap = t.approval;
        var apTag = (ap && ap.ccu_cap && !ap.consumed)
          ? '<span class="tag bg-yellow">Approved Cap ' + esc(T.num(ap.ccu_cap)) + ' CCU</span>'
          : '';
        var cfgLabel = t.source_filename || t.source_path || t.project_id || t.source_type || '';
        var badgeBg = t.status === 'running' || t.status === 'approved' ? 'bg-yellow'
          : (t.status === 'completed' ? 'bg-green'
          : (t.status === 'pending_approval' ? 'bg-pink'
          : (t.status === 'self_check_failed' || t.status === 'failed' ? 'bg-red' : 'bg-white')));

        var infoParts = [
          profileLabel(t.profile),
          shotsCount ? (esc(shotsCount) + ' shots') : 'Shots unknown'
        ];
        if (estMin !== null) infoParts.push('~' + esc(T.num(estMin, 1)) + T.estTag() + ' min');
        if (estCcu !== null) infoParts.push('Est. ' + T.numEst(estCcu, true) + ' CCU');
        if (cfgLabel) infoParts.push('Config ' + esc(cfgLabel));

        return '<article class="card task-card ' + meta.cardBg + '" data-task-row="' + esc(t.id) + '">' +
          '<div class="task-badge ' + badgeBg + '" title="Task #' + esc(t.id) + '">' + esc(idxInAll + 1) + '</div>' +
          '<div class="task-main">' +
            '<div class="wrap g8">' +
              '<span class="h3">' + esc(t.title || ('Untitled Task #' + t.id)) + '</span>' +
              '<span class="pill ' + meta.cls + '">' + esc(meta.label) + '</span>' +
              scTag + apTag +
            '</div>' +
            '<div class="sub small">' + infoParts.join(' · ') + '</div>' +
          '</div>' +
          '<div class="task-acts">' +
            '<button type="button" class="btn btn-sm" data-move-id="' + esc(t.id) + '" data-dir="-1"' + (canUp ? '' : ' disabled') + ' title="Move up in queue">Up</button>' +
            '<button type="button" class="btn btn-sm" data-move-id="' + esc(t.id) + '" data-dir="1"' + (canDown ? '' : ' disabled') + ' title="Move down in queue">Down</button>' +
            (canResume ? '<button type="button" class="btn btn-sm bg-yellow" data-resume-id="' + esc(t.id) + '">Resume Remaining</button>' : '') +
            '<a class="btn btn-sm bg-yellow-soft" href="' + esc(T.canvasUrl ? T.canvasUrl({ taskId: t.id }) : '/canvas') + '" data-page="canvas" data-task-id="' + esc(t.id) + '">2D Canvas</a>' +
            '<a class="btn btn-sm" href="' + esc(T.taskUrl(t.id, 'edit')) + '" data-page="task_edit" data-task-id="' + esc(t.id) + '">Edit &amp; Check</a>' +
            '<a class="btn btn-sm ' + (t.status === 'approved' ? 'bg-green' : (t.status === 'running' ? 'bg-yellow' : '')) + '" href="' + esc(T.taskUrl(t.id, 'run')) + '" data-page="task_run" data-task-id="' + esc(t.id) + '">' + (isRunning ? 'Monitor Run' : (t.status === 'approved' ? 'Start Run' : (t.status === 'completed' ? 'Review &amp; QC' : 'Run Page'))) + '</a>' +
            '<button type="button" class="btn btn-sm bg-red-soft" data-del-id="' + esc(t.id) + '"' + (isRunning ? ' disabled title="Abort a running task before deleting"' : '') + '>Delete</button>' +
          '</div>' +
        '</article>';
      }).join('');
      T.fixLinks();
    }

    function loadTasks() {
      return T.api('/api/tasks').then(function (d) {
        showErr('');
        state.tasks = Array.isArray(d) ? d : ((d && Array.isArray(d.tasks)) ? d.tasks : []);
        state.summary = d && d.summary ? d.summary : null;
        state.machineKeepalive = (d && d.machine_keepalive) || null;
        renderTasks();
        renderIdleBanner();
      }, function (e) {
        showErr('Failed to load task queue: ' + (e.message || String(e)));
        T.setHTML('#tasks-list', '<div class="empty">Failed to load task list. See error above.</div>');
      });
    }

    function loadTemplates() {
      var sel = $('#c1-template');
      if (!sel) return;
      T.api('/api/tasks/templates').then(function (d) {
        var list = Array.isArray(d) ? d : ((d && Array.isArray(d.templates)) ? d.templates : []);
        state.templates = list;
        var nonTpl = list.filter(function (x) { return !x.is_template; });
        var ordered = nonTpl.length ? nonTpl.concat(list.filter(function (x) { return x.is_template; })) : list;
        if (!ordered.length) {
          sel.innerHTML = '<option value="">No project configs found</option>';
          return;
        }
        sel.innerHTML = ordered.map(function (tpl) {
          var val = tpl.path || tpl.config_path || tpl.filename || tpl.id || '';
          var name = tpl.filename || tpl.id || val;
          var label = name + (tpl.title ? ' · ' + tpl.title : '') + (tpl.shot_count ? ' (' + tpl.shot_count + ' shots)' : '') + (tpl.has_local_assets ? ' [local assets]' : '');
          return '<option value="' + esc(val) + '">' + esc(label) + '</option>';
        }).join('');
        updateTemplateHint();
      }, function (e) {
        sel.innerHTML = '<option value="">Failed to load configs</option>';
        T.setText('#c1-tpl-hint', e.message || String(e));
      });
    }

    function updateTemplateHint() {
      var sel = $('#c1-template');
      var hint = $('#c1-tpl-hint');
      if (!sel || !hint) return;
      var val = sel.value;
      var found = null;
      for (var i = 0; i < state.templates.length; i++) {
        var x = state.templates[i];
        if ((x.path || x.config_path || x.filename || x.id) === val) { found = x; break; }
      }
      if (!found) { hint.textContent = ''; return; }
      hint.innerHTML = '<span class="path-text">Path: ' + esc(found.path || found.filename || val) + '</span> · ' +
        (found.has_local_assets ? '<span class="strong">Local assets detected and will be copied automatically.</span>' : 'No local assets detected; 0-CCU config and dry-run checks still work.');
    }

    function createTask(payload, btn, resetText) {
      if (btn && btn.disabled) return;
      showErr('');
      if (btn) {
        btn.disabled = true;
        btn.classList.add('busy');
        btn.innerHTML = '<span class="spin" aria-hidden="true"></span>Creating...';
      }
      T.api('/api/tasks', { method: 'POST', body: payload }).then(function (res) {
        var t = (res && res.task) || res;
        loadTasks();
        if (t && t.id) {
          showSuccess(
            '<span class="strong">Task created: ' + esc(t.title || ('#' + t.id)) + '</span>' +
            '<a class="btn btn-sm bg-yellow" href="' + esc(T.taskUrl(t.id, 'edit')) + '" data-page="task_edit" data-task-id="' + esc(t.id) + '">Edit Shot Script &amp; Run 0-CCU Check</a>'
          );
        }
      }, function (e) {
        showErr('Failed to create task: ' + (e.message || String(e)));
      }).then(function () {
        if (btn) {
          btn.disabled = false;
          btn.classList.remove('busy');
          btn.textContent = resetText;
        }
      });
    }

    // Filter tab events
    document.querySelectorAll('.filter-tab[data-filter]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.activeFilter = btn.getAttribute('data-filter') || 'all';
        renderTasks();
      });
    });

    // Queue reorder, resume, and delete delegation
    document.addEventListener('click', function (ev) {
      var t = ev.target;
      if (!t || !t.closest) return;

      var moveBtn = t.closest('[data-move-id]');
      if (moveBtn) {
        var mid = moveBtn.getAttribute('data-move-id');
        var dir = parseInt(moveBtn.getAttribute('data-dir') || '0', 10);
        var ids = state.tasks.map(function (x) { return x.id; });
        var idx = ids.map(String).indexOf(String(mid));
        var nextIdx = idx + dir;
        if (idx >= 0 && nextIdx >= 0 && nextIdx < ids.length) {
          var tmp = ids[idx];
          ids[idx] = ids[nextIdx];
          ids[nextIdx] = tmp;
          T.api('/api/tasks/reorder', { method: 'POST', body: { ordered_ids: ids } }).then(function () {
            loadTasks();
          }, function (e) {
            showErr('Failed to reorder queue: ' + (e.message || String(e)));
          });
        }
        return;
      }

      var resumeBtn = t.closest('[data-resume-id]');
      if (resumeBtn) {
        var rid = resumeBtn.getAttribute('data-resume-id');
        if (!rid || resumeBtn.disabled) return;
        resumeBtn.disabled = true;
        resumeBtn.classList.add('busy');
        resumeBtn.innerHTML = '<span class="spin" aria-hidden="true"></span>Preparing resume...';
        T.api('/api/tasks/' + encodeURIComponent(rid) + '/resume-remaining', {
          method: 'POST',
          body: {}
        }).then(function () {
          global.location.href = T.taskUrl(rid, 'edit');
        }, function (e) {
          resumeBtn.disabled = false;
          resumeBtn.classList.remove('busy');
          resumeBtn.textContent = 'Resume Remaining';
          showErr('Failed to prepare resume: ' + (e.message || String(e)));
        });
        return;
      }

      var delBtn = t.closest('[data-del-id]');
      if (delBtn) {
        var did = delBtn.getAttribute('data-del-id');
        var found = null;
        for (var i = 0; i < state.tasks.length; i++) {
          if (String(state.tasks[i].id) === String(did)) { found = state.tasks[i]; break; }
        }
        if (!found) return;
        state.deleteTarget = found;
        T.setText('#del-task-name', (found.title || ('Task #' + found.id)) + ' (ID #' + found.id + ')');
        $('#del-task-err').hidden = true;
        var dlg = $('#delete-task-dialog');
        if (dlg && !dlg.open) dlg.showModal();
      }
    });

    // Delete confirmation dialog
    var delDlg = $('#delete-task-dialog');
    if (delDlg) {
      $('#del-cancel-btn').addEventListener('click', function () { delDlg.close(); });
      $('#del-confirm-btn').addEventListener('click', function () {
        if (!state.deleteTarget) return;
        var okBtn = $('#del-confirm-btn');
        okBtn.disabled = true;
        okBtn.innerHTML = '<span class="spin" aria-hidden="true"></span>Deleting...';
        T.api('/api/tasks/' + encodeURIComponent(state.deleteTarget.id), { method: 'DELETE' }).then(function () {
          delDlg.close();
          loadTasks();
        }, function (e) {
          T.setText('#del-task-err', 'Delete failed: ' + (e.message || String(e)));
          $('#del-task-err').hidden = false;
        }).then(function () {
          okBtn.disabled = false;
          okBtn.textContent = 'Delete Task';
        });
      });
    }

    // 1. Create from existing project config
    var selTpl = $('#c1-template');
    if (selTpl) selTpl.addEventListener('change', updateTemplateHint);
    var form1 = $('#form-create-existing');
    if (form1) {
      form1.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var path = $('#c1-template').value;
        if (!path) { showErr('Select a project config file first.'); return; }
        createTask({
          source_type: 'existing',
          config_path: path,
          template_path: path,
          title: ($('#c1-title').value || '').trim() || undefined,
          profile: $('#c1-profile').value || 'speed',
          max_minutes: parseInt($('#c1-max-min').value, 10) || 90
        }, $('#c1-submit'), 'Create from Config');
      });
    }

    // 2. Create from imported config JSON
    var fileInp = $('#c2-file');
    if (fileInp) {
      fileInp.addEventListener('change', function () {
        var f = fileInp.files && fileInp.files[0];
        if (!f) return;
        var reader = new FileReader();
        reader.onload = function () {
          $('#c2-json').value = String(reader.result || '');
          try {
            var parsed = JSON.parse($('#c2-json').value);
            if (parsed && parsed.title && !$('#c2-title').value.trim()) {
              $('#c2-title').placeholder = 'Leave blank to use: ' + parsed.title;
            }
          } catch (_) {}
        };
        reader.readAsText(f, 'utf-8');
      });
    }
    var form2 = $('#form-create-import');
    if (form2) {
      form2.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var raw = ($('#c2-json').value || '').trim();
        if (!raw) { showErr('Choose a local JSON file or paste config JSON first.'); return; }
        var obj;
        try {
          obj = JSON.parse(raw);
        } catch (parseErr) {
          showErr('Invalid JSON format: ' + parseErr.message);
          return;
        }
        if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
          showErr('Imported config JSON must be a JSON object.');
          return;
        }
        createTask({
          source_type: 'import',
          config_json: obj,
          title: ($('#c2-title').value || '').trim() || undefined,
          profile: $('#c2-profile').value || 'speed',
          max_minutes: parseInt($('#c2-max-min').value, 10) || 90
        }, $('#c2-submit'), 'Import JSON & Create');
      });
    }

    // 3. Create from standard template
    var form3 = $('#form-create-template');
    if (form3) {
      form3.addEventListener('submit', function (ev) {
        ev.preventDefault();
        createTask({
          source_type: 'template',
          title: ($('#c3-title').value || '').trim() || undefined,
          profile: $('#c3-profile').value || 'speed',
          max_minutes: parseInt($('#c3-max-min').value, 10) || 90
        }, $('#c3-submit'), 'Create from Template');
      });
    }

    $('#tasks-error-close').addEventListener('click', function () { showErr(''); });
    $('#btn-tasks-refresh').addEventListener('click', function () {
      loadTasks();
      if (P) P.loadPowerState();
    });
    if (!P) {
      var idleStopBtn = $('#tasks-idle-stop-btn');
      if (idleStopBtn) {
        idleStopBtn.addEventListener('click', function () {
          var sName = idleStopBtn.getAttribute('data-stop-session');
          if (!sName || idleStopBtn.disabled) return;
          idleStopBtn.disabled = true;
          idleStopBtn.textContent = 'Stopping...';
          T.api('/api/sessions/' + encodeURIComponent(sName) + '/stop', { method: 'POST', body: {} }).then(function () {
            loadTasks();
          }, function (e) {
            idleStopBtn.disabled = false;
            idleStopBtn.textContent = 'Stop Runtime Now';
            showErr('Stop request failed: ' + (e.message || String(e)));
          });
        });
      }
    }

    loadTasks();
    loadTemplates();
    if (P) P.loadPowerState();
    T.subscribe(function (p) {
      if (p.power && P) P.applyPowerPayload(p.power);
      if (p.tasks_summary && 'machine_keepalive' in p.tasks_summary) {
        state.machineKeepalive = p.tasks_summary.machine_keepalive;
        renderIdleBanner();
      }
      if (p.tasks_summary) loadTasks();
    });
  }

  // ---------------------------------------------------------------- Page 2: task_edit.html
  function initEditPage() {
    initShell();
    var taskId = T.parseTaskId();
    var frameList = validFrameOptions(28);
    var state = {
      detail: null,
      task: null,
      shots: [],
      availableImages: [],
      availableVoiceSeeds: [],
      candidatePool: [],
      studioSubjects: [],
      refUpdates: [],
      pickerCtx: { shotIdx: 0, slotIdx: -1 },
      selfCheck: null,
      approval: null,
      serverEstimate: null,
      previewEstimate: null,
      previewTimer: null,
      previewSeq: 0,
      previewLoading: false,
      isDirty: false
    };

    function showErr(msg) {
      var box = $('#te-error');
      if (!box) return;
      if (!msg) { box.hidden = true; return; }
      T.setText('#te-error-text', msg);
      box.hidden = false;
    }

    function showInfo(msg, cls) {
      var box = $('#te-info');
      if (!box) return;
      if (!msg) { box.hidden = true; return; }
      box.className = 'banner ' + (cls || 'bg-green-soft');
      T.setText('#te-info-text', msg);
      box.hidden = false;
    }

    function setDirty(flag) {
      state.isDirty = !!flag;
      var banner = $('#te-dirty-banner');
      if (banner) banner.hidden = !state.isDirty;
      if (state.isDirty) scheduleEstimatePreview();
      renderRightSidebar();
    }

    function getEffectiveEstimate() {
      return state.previewEstimate || state.serverEstimate || pickBackendEstimate(state.detail) || pickBackendEstimate(state.task);
    }

    function renderEstimateSidebarNumbers() {
      var est = getEffectiveEstimate();
      if (est) {
        var sc = est.shot_count !== undefined && est.shot_count !== null ? est.shot_count : state.shots.length;
        var sr = est.seed_runs !== undefined && est.seed_runs !== null ? est.seed_runs : sc;
        var tf = est.total_frames !== undefined && est.total_frames !== null ? est.total_frames : '-';
        T.setHTML('#est-shots-frames', '<span class="num">' + esc(sc) + ' shots (' + esc(sr) + ' seed runs) · ' + esc(tf) + ' frames</span>' + T.estTag());
        T.setHTML('#est-minutes', (est.est_minutes !== undefined && est.est_minutes !== null)
          ? ('~<span class="num">' + esc(T.num(est.est_minutes, 1)) + '</span>' + T.estTag() + ' min')
          : ('Pending' + T.estTag()));
        T.setHTML('#est-ccu', (est.est_ccu !== undefined && est.est_ccu !== null)
          ? ('~<span class="num">' + esc(T.num(est.est_ccu)) + '</span>' + T.estTag() + ' CCU')
          : ('Pending' + T.estTag()));
        T.setHTML('#ap-est-ref', (est.est_ccu !== undefined && est.est_ccu !== null)
          ? ('Est. spend: ~<span class="num">' + esc(T.num(est.est_ccu)) + '</span>' + T.estTag() + ' CCU (reference only; enter your cap manually)')
          : ('Est. spend: Pending' + T.estTag()));
      } else {
        var loadingTxt = state.previewLoading ? 'Calculating...' : 'Calculated after save';
        T.setHTML('#est-shots-frames', loadingTxt + T.estTag());
        T.setHTML('#est-minutes', loadingTxt + T.estTag());
        T.setHTML('#est-ccu', loadingTxt + T.estTag());
        T.setHTML('#ap-est-ref', loadingTxt + T.estTag());
      }
    }

    function scheduleEstimatePreview() {
      if (state.previewTimer) clearTimeout(state.previewTimer);
      state.previewTimer = setTimeout(function () {
        state.previewTimer = null;
        if (!state.shots.length) return;
        var seq = ++state.previewSeq;
        state.previewLoading = true;
        var payload = collectConfigPayload();
        T.api('/api/tasks/estimate-preview', {
          method: 'POST',
          body: {
            task_id: taskId,
            profile: payload.profile,
            shots_selection: payload.shots_selection,
            shots: payload.shots
          }
        }).then(function (res) {
          if (seq !== state.previewSeq) return;
          state.previewLoading = false;
          var est = (res && res.estimate) || pickBackendEstimate(res);
          if (est) state.previewEstimate = est;
          renderEstimateSidebarNumbers();
        }, function () {
          if (seq !== state.previewSeq) return;
          state.previewLoading = false;
        });
      }, 200);
    }

    function renderTopFields() {
      var t = state.task;
      if (!t) return;
      var meta = statusMeta(t.status);
      T.setText('#te-head-title', t.title || ('Task #' + t.id));
      var pill = $('#te-status-pill');
      if (pill) {
        pill.className = 'pill ' + meta.cls;
        pill.textContent = meta.label;
      }
      var runLink = $('#te-go-run-link');
      if (runLink) {
        runLink.setAttribute('href', T.taskUrl(t.id, 'run'));
        runLink.setAttribute('data-task-id', String(t.id));
      }
      $('#te-title').value = t.title || '';
      $('#te-profile').value = t.profile || 'speed';
      $('#te-shots-sel').value = t.shots_selection || 'ALL';
      $('#te-max-min').value = String(t.max_minutes || 90);
      $('#te-quality-warn').hidden = ($('#te-profile').value !== 'quality');
      T.fixLinks();
    }

    function shotMetricsHTML(m) {
      var speedBadge = m.spokenChars === 0
        ? '<span class="tag bg-white">Silent shot (0 chars)</span>'
        : (m.overSpeed
          ? '<span class="pill bg-red">Pace ' + esc(m.charsPerSec.toFixed(2)) + ' chars/s · Over 3.6 limit</span>'
          : '<span class="tag bg-green-soft">Pace ' + esc(m.charsPerSec.toFixed(2)) + ' chars/s · OK</span>');
      var frameTag = m.validFrames
        ? '<span class="tag">' + esc(m.frames) + ' frames (' + esc(m.totalSec.toFixed(2)) + 's)</span>'
        : '<span class="pill bg-red">Invalid 17k+5 frame count: ' + esc(m.frames) + '</span>';
      return speedBadge + frameTag +
        '<span class="sub small">' + esc(m.spokenChars) + ' chars · effective speaking ' + esc(m.effectiveSpeakSec.toFixed(2)) + 's (after 1.05s margin)</span>';
    }

    function overspeedHTML(m) {
      if (!m.overSpeed) return '';
      return '<div class="overspeed-box">' +
        '<div class="strong">Pace Warning: ' + esc(m.spokenChars) + ' chars in ' + esc(m.frames) + ' frames (' + esc(m.totalSec.toFixed(2)) + 's total, ' + esc(m.effectiveSpeakSec.toFixed(2)) + 's effective) reaches ' + esc(m.charsPerSec.toFixed(2)) + ' chars/s, exceeding the 3.6 chars/s limit!</div>' +
        '<div class="wrap g10">' +
          '<button type="button" class="btn bg-green btn-fix-frames" data-rec-frames="' + esc(m.recommendedFrames) + '">Bump to Recommended ' + esc(m.recommendedFrames) + ' Frames (' + esc((m.recommendedFrames / 24).toFixed(2)) + 's)</button>' +
          '<span class="small sub">Or trim dialogue to ' + esc(Math.max(1, Math.floor(m.effectiveSpeakSec * 3.6))) + ' chars or fewer</span>' +
        '</div>' +
      '</div>';
    }

    function voiceMatchHTML(shot, voiceVal) {
      if (!voiceVal) {
        return '<span class="tag bg-white">No voice track (suitable for S1 self-anchored shot)</span>';
      }
      var spk = String(shot.speaker || '').trim().toUpperCase();
      var found = null;
      for (var i = 0; i < state.availableVoiceSeeds.length; i++) {
        if (state.availableVoiceSeeds[i].filename === voiceVal) { found = state.availableVoiceSeeds[i]; break; }
      }
      var roleKey = found && found.speaker ? String(found.speaker).trim().toUpperCase() : '';
      if (!roleKey) {
        var m = String(voiceVal).match(/role_([a-z0-9]+)_/i);
        if (m) roleKey = m[1].toUpperCase();
      }
      if (!spk || !roleKey) {
        return '<span class="tag bg-blue-soft">Voice selected: ' + esc(voiceVal) + '</span>';
      }
      if (spk === roleKey || spk.indexOf(roleKey) >= 0) {
        return '<span class="tag bg-green-soft">Voice matches speaker ' + esc(spk) + '</span>';
      }
      return '<span class="pill bg-yellow">Note: voice belongs to ' + esc(roleKey) + ', speaker is ' + esc(spk) + '</span>';
    }

    function nearbyFramePresets(curFrames, recFrames) {
      var base = [73, 90, 107, 124, 141, 158, 175, 192, 209, 226, 243, 260, 277, 294, 311];
      var picked = [];
      function addF(v) {
        if (isValidFrames(v) && picked.indexOf(v) < 0) picked.push(v);
      }
      var nearestIdx = 0, bestDiff = 9999;
      base.forEach(function (v, idx) {
        var d = Math.abs(v - (curFrames || 124));
        if (d < bestDiff) { bestDiff = d; nearestIdx = idx; }
      });
      var start = Math.max(0, nearestIdx - 1);
      for (var i = start; i < Math.min(base.length, start + 4); i++) addF(base[i]);
      if (recFrames && recFrames > (curFrames || 0)) addF(recFrames);
      picked.sort(function (a, b) { return a - b; });
      return picked;
    }

    function updateShotCardDynamic(cardEl, idx) {
      var s = state.shots[idx];
      if (!cardEl || !s) return;
      var m = calcShotMetrics(s.dialogue_text, s.frames);
      cardEl.className = 'card shot-card' + (m.overSpeed ? ' is-overspeed' : '');

      var metricsEl = cardEl.querySelector('.shot-metrics');
      if (metricsEl) metricsEl.innerHTML = shotMetricsHTML(m);

      var warnEl = cardEl.querySelector('.shot-overspeed-wrap');
      if (warnEl) warnEl.innerHTML = overspeedHTML(m);

      var presetsEl = cardEl.querySelector('.frame-pills');
      if (presetsEl) {
        presetsEl.innerHTML = nearbyFramePresets(m.frames, m.recommendedFrames).map(function (fv) {
          return '<button type="button" class="frame-btn' + (fv === m.frames ? ' active' : '') + '" data-preset-frames="' + esc(fv) + '">' + esc(fv) + '</button>';
        }).join('');
      }

      var selF = cardEl.querySelector('.shot-frames-select');
      if (selF) selF.value = String(m.frames);

      var voiceHintEl = cardEl.querySelector('.shot-voice-hint');
      if (voiceHintEl) voiceHintEl.innerHTML = voiceMatchHTML(s, (s.ref_audios && s.ref_audios[0]) || '');

      renderRightSidebar();
    }

    function findCandidateByFilenameOrId(key) {
      if (!key) return null;
      var pool = (state.candidatePool || []).concat(state.availableImages || []);
      for (var i = 0; i < pool.length; i++) {
        var it = pool[i];
        if (!it || typeof it !== 'object') continue;
        if (it.asset_id && String(it.asset_id) === String(key)) return it;
        if (it.filename && String(it.filename) === String(key)) return it;
      }
      return null;
    }

    function candidateThumbUrl(im) {
      if (!im || typeof im !== 'object') return '';
      if (global.FGStudio && global.FGStudio.assetThumbUrl) {
        var su = global.FGStudio.assetThumbUrl(im);
        if (su) return su;
      }
      if (im.thumb_url && /^\/[^/]/.test(im.thumb_url)) return im.thumb_url;
      if (im.file_url && /^\/[^/]/.test(im.file_url)) return im.file_url;
      return '';
    }

    function buildEditAtCandidates(shotObj) {
      var list = [];
      (state.studioSubjects || []).forEach(function (sub) {
        list.push({
          kind: 'subject',
          subject_id: sub.subject_id,
          short_name: sub.short_name,
          at_tag: sub.at_tag || ('@' + sub.short_name),
          anchor_assets: sub.anchor_assets || [],
          role_label: 'Subject'
        });
      });
      var selImgs = (shotObj && Array.isArray(shotObj.ref_images)) ? shotObj.ref_images : [];
      selImgs.forEach(function (fn, idx) {
        var cand = findCandidateByFilenameOrId(fn) || { filename: fn };
        list.push(Object.assign({}, cand, {
          kind: 'asset',
          slot_index: idx + 1,
          role_label: idx === 0 ? 'Keyframe / Face' : (idx === 1 ? 'Full Body / Outfit' : 'Scene')
        }));
      });
      (state.candidatePool || []).forEach(function (a) {
        if (!a || a.category === 'voice') return;
        list.push(Object.assign({}, a, { kind: 'asset' }));
      });
      return list;
    }

    function renderShots() {
      var listEl = $('#te-shots-list');
      if (!listEl) return;
      if (!state.shots.length) {
        listEl.innerHTML = '<div class="empty">No shots yet. Click "+ Add Shot" below to add one.</div>';
        renderRightSidebar();
        return;
      }

      // Gather selectable image catalog (backend available + candidate pool + already referenced)
      var imgCatalog = [];
      var seenImg = {};
      (state.availableImages || []).concat(state.candidatePool || []).forEach(function (im) {
        if (im && im.category === 'voice') return;
        var fn = typeof im === 'string' ? im : (im.filename || im.asset_id || '');
        if (fn && !seenImg[fn]) {
          seenImg[fn] = true;
          imgCatalog.push({
            filename: fn,
            asset_id: (im && im.asset_id) || '',
            short_alias: (im && im.short_alias) || '',
            role: (im && (im.role || im.asset_usage_role)) || '',
            exists: im ? im.exists : true,
            thumb_url: candidateThumbUrl(im)
          });
        }
      });
      state.shots.forEach(function (s) {
        (s.ref_images || []).forEach(function (fn) {
          if (fn && !seenImg[fn]) {
            seenImg[fn] = true;
            imgCatalog.push({ filename: fn, role: 'Referenced in config' });
          }
        });
      });

      // Gather voice seed options
      var voiceCatalog = [];
      var seenVoice = {};
      (state.availableVoiceSeeds || []).forEach(function (vs) {
        var fn = typeof vs === 'string' ? vs : (vs.filename || '');
        if (fn && !seenVoice[fn]) {
          seenVoice[fn] = true;
          voiceCatalog.push({ filename: fn, role: (vs && vs.role) || '', speaker: (vs && vs.speaker) || '' });
        }
      });
      state.shots.forEach(function (s) {
        (s.ref_audios || []).forEach(function (fn) {
          if (fn && !seenVoice[fn]) {
            seenVoice[fn] = true;
            voiceCatalog.push({ filename: fn, role: 'Referenced in config', speaker: '' });
          }
        });
      });

      listEl.innerHTML = state.shots.map(function (s, idx) {
        var m = calcShotMetrics(s.dialogue_text, s.frames);
        var fOpts = frameList.slice();
        if (fOpts.indexOf(m.frames) < 0) {
          fOpts.push(m.frames);
          fOpts.sort(function (a, b) { return a - b; });
        }
        var selectedImgs = Array.isArray(s.ref_images) ? s.ref_images : [];
        var atLimit = selectedImgs.length >= 3;
        var curVoice = (Array.isArray(s.ref_audios) && s.ref_audios[0]) ? s.ref_audios[0] : '';
        var sidKey = s.shot_id || ('S' + (idx + 1));

        var shotUpdates = (state.refUpdates || []).filter(function (u) {
          return u && String(u.shot_id) === String(sidKey);
        });
        var refUpdateBannerHTML = shotUpdates.map(function (u) {
          var vLabel = u.newer_version ? ('v' + u.newer_version) : 'newer version';
          return '<div class="ref-update-banner">' +
            '<span>⚡ Reference "' + esc(u.current_filename || u.current_asset_id || 'original') + '" has a newer version (' + esc(vLabel) + ') · downstream shots are not overwritten automatically</span>' +
            '<button type="button" class="btn btn-sm bg-ink shot-apply-ref-update" ' +
              'data-shot-id="' + esc(sidKey) + '" ' +
              'data-old-aid="' + esc(u.current_asset_id || '') + '" ' +
              'data-old-fn="' + esc(u.current_filename || '') + '" ' +
              'data-new-aid="' + esc(u.newer_asset_id || '') + '">' +
              'New Reference Available · Switch' +
            '</button>' +
          '</div>';
        }).join('');

        var slotLabels = ['Keyframe / Face', 'Full Body / Outfit', 'Scene / Props'];
        var slotsHTML = [0, 1, 2].map(function (slotIdx) {
          var refVal = selectedImgs[slotIdx] || '';
          var cand = refVal ? findCandidateByFilenameOrId(refVal) : null;
          var tUrl = cand ? candidateThumbUrl(cand) : '';
          var dispName = (cand && (cand.short_alias || cand.filename)) || refVal;
          var badgeNum = String(slotIdx + 1);
          if (!refVal) {
            return '<div class="ref-slot-card is-empty">' +
              '<div class="ref-slot-head"><span class="ref-slot-num">' + badgeNum + '</span><span class="small sub">' + esc(slotLabels[slotIdx]) + '</span></div>' +
              '<div class="ref-slot-thumb">Empty Slot</div>' +
              '<div class="ref-slot-acts">' +
                '<button type="button" class="btn btn-xs bg-white grow shot-open-picker" data-slot-idx="' + slotIdx + '">Pick Asset</button>' +
                '<button type="button" class="btn btn-xs bg-pink-soft shot-open-studio" data-slot-idx="' + slotIdx + '">Image Gen</button>' +
              '</div>' +
            '</div>';
          }
          return '<div class="ref-slot-card">' +
            '<div class="ref-slot-head"><span class="ref-slot-num">' + badgeNum + '</span><span class="small strong path-text">' + esc(dispName) + '</span></div>' +
            '<div class="ref-slot-thumb">' + (tUrl ? '<img src="' + esc(tUrl) + '" alt="' + esc(dispName) + '">' : esc(dispName)) + '</div>' +
            '<div class="ref-slot-acts">' +
              '<button type="button" class="btn btn-xs shot-open-picker" data-slot-idx="' + slotIdx + '">Swap</button>' +
              (slotIdx > 0 ? '<button type="button" class="btn btn-xs shot-slot-move" data-slot-idx="' + slotIdx + '" data-dir="-1">◀</button>' : '') +
              (slotIdx < selectedImgs.length - 1 ? '<button type="button" class="btn btn-xs shot-slot-move" data-slot-idx="' + slotIdx + '" data-dir="1">▶</button>' : '') +
              '<button type="button" class="btn btn-xs bg-red-soft shot-slot-clear" data-slot-idx="' + slotIdx + '">×</button>' +
            '</div>' +
          '</div>';
        }).join('');

        return '<article class="card shot-card' + (m.overSpeed ? ' is-overspeed' : '') + '" data-shot-idx="' + idx + '">' +
          refUpdateBannerHTML +
          '<div class="shot-head">' +
            '<div class="wrap g10">' +
              '<span class="shot-id-box">' + esc(sidKey) + '</span>' +
              '<div class="field"><label class="lab-sm" for="sh-id-' + idx + '">Shot ID</label><input id="sh-id-' + idx + '" class="input shot-id-input" type="text" value="' + esc(sidKey) + '"></div>' +
              '<div class="field"><label class="lab-sm" for="sh-spk-' + idx + '">Speaker</label><input id="sh-spk-' + idx + '" class="input shot-speaker-input" list="te-speakers-list" type="text" value="' + esc(s.speaker || '') + '" placeholder="A / B / A+B"></div>' +
            '</div>' +
            '<div class="wrap g8">' +
              '<label class="check-row" for="sh-key-' + idx + '"><input id="sh-key-' + idx + '" type="checkbox" class="shot-key-chk"><span>Key Shot</span></label>' +
              '<button type="button" class="btn btn-sm shot-move-up"' + (idx === 0 ? ' disabled' : '') + '>Up</button>' +
              '<button type="button" class="btn btn-sm shot-move-down"' + (idx === state.shots.length - 1 ? ' disabled' : '') + '>Down</button>' +
              '<button type="button" class="btn btn-sm bg-red-soft shot-del"' + (state.shots.length <= 1 ? ' disabled title="Keep at least 1 shot"' : '') + '>Delete</button>' +
            '</div>' +
          '</div>' +

          '<div class="field"><label class="lab-sm" for="sh-desc-' + idx + '">Shot Summary</label><input id="sh-desc-' + idx + '" class="input shot-desc-input" type="text" value="' + esc(s.description || '') + '" placeholder="e.g. Medium close-up opening intro"></div>' +

          '<div class="shot-body">' +
            '<div class="shot-col">' +
              '<div class="field">' +
                '<label class="lab-sm" for="sh-rawp-' + idx + '">@ Scene &amp; Subject Prompt (type @ for thumbnail pills, then click "Compile @ &amp; Save Config" above)</label>' +
                '<div class="at-input-wrap">' +
                  '<div class="at-capsules-row"></div>' +
                  '<textarea id="sh-rawp-' + idx + '" class="textarea shot-ui-raw-prompt" rows="2" placeholder="e.g. @Nova smiling at a sunlit boutique counter holding a product toward the camera, medium close-up handheld">' + esc(s.ui_raw_prompt || '') + '</textarea>' +
                '</div>' +
              '</div>' +
              '<div class="field">' +
                '<label class="lab" for="sh-dlg-' + idx + '">Dialogue &lt;d&gt; (live char count &amp; pacing)</label>' +
                '<textarea id="sh-dlg-' + idx + '" class="textarea shot-dialogue" rows="3" placeholder="Leave blank for a silent shot">' + esc(s.dialogue_text || '') + '</textarea>' +
              '</div>' +
              '<div class="wrap g8 shot-metrics">' + shotMetricsHTML(m) + '</div>' +
              '<div class="shot-overspeed-wrap">' + overspeedHTML(m) + '</div>' +
              '<div class="field">' +
                '<label class="lab-sm" for="sh-fr-' + idx + '">Frame Count (17k+5 valid presets, 24fps)</label>' +
                '<div class="frame-pills">' +
                  nearbyFramePresets(m.frames, m.recommendedFrames).map(function (fv) {
                    return '<button type="button" class="frame-btn' + (fv === m.frames ? ' active' : '') + '" data-preset-frames="' + esc(fv) + '">' + esc(fv) + '</button>';
                  }).join('') +
                '</div>' +
                '<select id="sh-fr-' + idx + '" class="select shot-frames-select">' +
                  fOpts.map(function (fv) {
                    var ok = isValidFrames(fv);
                    return '<option value="' + esc(fv) + '">' + esc(fv) + ' frames · ' + esc((fv / 24).toFixed(2)) + 's' + (ok ? '' : ' (invalid!)') + '</option>';
                  }).join('') +
                '</select>' +
              '</div>' +
              '<details><summary>View / Advanced Edit Compiled Structured Prompt (prompt)</summary>' +
                '<textarea class="textarea shot-prompt" rows="6">' + esc(s.prompt || '') + '</textarea>' +
              '</details>' +
            '</div>' +

            '<div class="shot-col">' +
              '<div class="field">' +
                '<div class="wrap between g6">' +
                  '<span class="lab-sm">Ordered Reference Slots (max 3, selected <b class="shot-img-cnt">' + esc(selectedImgs.length) + '</b>/3)</span>' +
                  '<div class="wrap g6">' +
                    '<button type="button" class="btn btn-sm bg-white shot-open-picker" data-slot-idx="-1">Pick Asset</button>' +
                    '<button type="button" class="btn btn-sm bg-pink shot-open-studio" data-slot-idx="-1">Image Gen / Restyle</button>' +
                  '</div>' +
                '</div>' +
                '<div class="ref-slots-grid">' + slotsHTML + '</div>' +
                '<details class="small"><summary>Select Candidates by Filename (Compatibility View)</summary>' +
                  '<div class="ref-img-list">' +
                    (imgCatalog.length ? imgCatalog.map(function (im, j) {
                      var isSel = selectedImgs.indexOf(im.filename) >= 0;
                      var dis = !isSel && atLimit;
                      var miss = im.exists === false ? ' <span class="tag bg-red-soft">Missing Local File</span>' : '';
                      return '<label class="ref-chip' + (isSel ? ' is-selected' : '') + (dis ? ' is-disabled' : '') + '" for="sh-' + idx + '-img-' + j + '">' +
                        '<input id="sh-' + idx + '-img-' + j + '" type="checkbox" class="shot-ref-img" value="' + esc(im.filename) + '"' + (dis ? ' disabled' : '') + '>' +
                        '<span class="col grow g4"><span class="strong small path-text">' + esc(im.filename) + miss + '</span>' +
                        (im.role ? '<span class="sub small">' + esc(im.role) + '</span>' : '') + '</span>' +
                      '</label>';
                    }).join('') : '<span class="sub small">No candidate images defined in this config.</span>') +
                  '</div>' +
                '</details>' +
                '<span class="small strong shot-img-limit-msg"' + (atLimit ? '' : ' hidden') + '>Maximum of 3 reference images reached. Remove one before selecting another.</span>' +
              '</div>' +

              '<div class="field">' +
                '<label class="lab-sm" for="sh-voice-' + idx + '">Voice Reference (&lt;Audio 1&gt;)</label>' +
                '<select id="sh-voice-' + idx + '" class="select shot-voice-select">' +
                  '<option value="">No voice track (self-anchored / silent)</option>' +
                  voiceCatalog.map(function (vs) {
                    return '<option value="' + esc(vs.filename) + '">' + esc(vs.filename + (vs.role ? ' · ' + vs.role : '')) + '</option>';
                  }).join('') +
                '</select>' +
                '<div class="shot-voice-hint">' + voiceMatchHTML(s, curVoice) + '</div>' +
              '</div>' +
            '</div>' +
          '</div>' +
        '</article>';
      }).join('');

      // Apply checkbox/select DOM properties and attach @ mention autocomplete
      listEl.querySelectorAll('.shot-card').forEach(function (cardEl) {
        var idx = parseInt(cardEl.getAttribute('data-shot-idx'), 10);
        var s = state.shots[idx];
        if (!s) return;
        var keyChk = cardEl.querySelector('.shot-key-chk');
        if (keyChk) keyChk.checked = !!s.is_key_shot;
        var frSel = cardEl.querySelector('.shot-frames-select');
        if (frSel) frSel.value = String(parseInt(s.frames, 10) || 124);
        var vSel = cardEl.querySelector('.shot-voice-select');
        if (vSel) vSel.value = (Array.isArray(s.ref_audios) && s.ref_audios[0]) ? s.ref_audios[0] : '';
        var selectedImgs = Array.isArray(s.ref_images) ? s.ref_images : [];
        cardEl.querySelectorAll('.shot-ref-img').forEach(function (chk) {
          chk.checked = selectedImgs.indexOf(chk.value) >= 0;
        });
        var rawPromptTa = cardEl.querySelector('.shot-ui-raw-prompt');
        if (rawPromptTa && global.FGStudio && global.FGStudio.attachAtMention) {
          global.FGStudio.attachAtMention(rawPromptTa, function () {
            return buildEditAtCandidates(s);
          }, {
            onRefsChange: function (refs) {
              s.ui_at_refs = refs.map(function (r) {
                return { tag: r.tag, kind: r.kind, id: r.id, role: r.role };
              });
            },
            onPickCandidate: function (rawCand) {
              if (rawCand && rawCand.subject_id && Array.isArray(rawCand.anchor_assets)) {
                rawCand.anchor_assets.forEach(function (aa) {
                  var fn = aa.filename || aa.asset_id;
                  if (fn && s.ref_images.indexOf(fn) < 0 && s.ref_images.length < 3) {
                    s.ref_images.push(fn);
                  }
                });
                if (rawCand.default_voice_asset && rawCand.default_voice_asset.filename && (!s.ref_audios || !s.ref_audios.length)) {
                  s.ref_audios = [rawCand.default_voice_asset.filename];
                }
                renderShots();
                setDirty(true);
              }
            }
          });
        }
      });

      renderRightSidebar();
    }

    function renderSelfCheck() {
      var sc = state.selfCheck;
      var t = state.task;
      var overallPill = $('#sc-overall-pill');
      var itemsEl = $('#sc-items');
      var rawLogEl = $('#sc-raw-log');
      var btn = $('#te-btn-selfcheck');
      if (btn) btn.disabled = state.isDirty || (t && t.status === 'running');

      var checks = (sc && (sc.checks || sc.items)) || null;
      if (!sc || !checks) {
        if (overallPill) { overallPill.className = 'pill bg-white'; overallPill.textContent = 'Not Checked'; }
        if (itemsEl) {
          itemsEl.innerHTML = '<div class="empty small">Click below to run local 0-CCU Self-Check (verify-config + dry-run + storyboard guardrails + asset check).</div>';
        }
        if (rawLogEl) rawLogEl.textContent = 'No log output yet';
        return;
      }

      var passed = !!sc.passed;
      if (overallPill) {
        if (state.isDirty) {
          overallPill.className = 'pill bg-yellow';
          overallPill.textContent = 'Modified · Recheck';
        } else {
          overallPill.className = 'pill ' + (passed ? 'bg-green' : 'bg-red');
          overallPill.textContent = passed ? 'All Passed' : 'Check Failed';
        }
      }

      var order = [
        { key: 'verify_config', title: '1. verify-config (config structure & version lock)' },
        { key: 'dry_run', title: '2. --dry-run (offline workflow compile)' },
        { key: 'storyboard', title: '3. Storyboard guardrails (17k+5 / <=3 images / <=3.6 chars/s)' },
        { key: 'assets', title: '4. Assets check (local reference images & voice files)' }
      ];
      var logs = [];
      itemsEl.innerHTML = order.map(function (item) {
        var c = checks[item.key];
        if (!c) {
          return '<div class="check-item"><div class="wrap between g8"><span class="strong small">' + esc(item.title) + '</span><span class="pill">Skipped</span></div></div>';
        }
        var st = String(c.status || (c.passed ? 'pass' : 'fail')).toLowerCase();
        var isPass = st === 'pass' || st === 'ok' || st === 'passed';
        var isWarn = st === 'warn' || st === 'warning';
        var boxCls = isPass ? 'is-pass' : (isWarn ? 'is-warn' : 'is-fail');
        var badge = isPass ? '<span class="pill bg-green">Pass</span>'
          : (isWarn ? '<span class="pill bg-yellow">Warn</span>' : '<span class="pill bg-red">Fail</span>');
        if (c.log || c.output || c.stdout || c.stderr) {
          logs.push('=== ' + item.title + ' ===\n' + (c.log || c.output || ((c.stdout || '') + '\n' + (c.stderr || '')).trim()));
        }
        return '<div class="check-item ' + boxCls + '">' +
          '<div class="wrap between g8"><span class="strong small">' + esc(item.title) + '</span>' + badge + '</div>' +
          (c.detail || c.message ? '<div class="small path-text">' + esc(c.detail || c.message) + '</div>' : '') +
        '</div>';
      }).join('');

      var rawAll = sc.raw_output || sc.log || logs.join('\n\n');
      if (rawLogEl) rawLogEl.textContent = rawAll || 'No CLI output';
    }

    function renderApprovalBox() {
      var t = state.task || {};
      var ap = state.approval;
      var sc = state.selfCheck;
      renderEstimateSidebarNumbers();

      var shaMatch = !!(sc && sc.passed && t.self_check_passed && (!sc.config_sha256 || !t.config_sha256 || sc.config_sha256 === t.config_sha256));
      var unlocked = shaMatch && !state.isDirty && t.status !== 'running';
      var alreadyApproved = !!(ap && !ap.consumed && t.status === 'approved' && !state.isDirty);

      var lockHint = $('#ap-lock-hint');
      var apBox = $('#ap-approved-box');
      var apForm = $('#ap-form');
      if (alreadyApproved) {
        if (lockHint) lockHint.textContent = 'Approved and ready to run. Editing config or revoking invalidates this approval automatically.';
        if (apBox) {
          apBox.hidden = false;
          T.setHTML('#ap-approved-info',
            '<div class="kv"><span>Approved CCU Cap</span><span class="num">' + esc(T.num(ap.ccu_cap)) + ' CCU</span></div>' +
            '<div class="kv"><span>Approved At</span><span class="num">' + esc(T.fullTime(ap.approved_at)) + '</span></div>' +
            (ap.confirmed_over_30 ? '<div class="small strong">High-budget confirmed: cap exceeds 30 CCU</div>' : ''));
          var goBtn = $('#ap-go-run-btn');
          if (goBtn) {
            goBtn.setAttribute('href', T.taskUrl(t.id, 'run'));
            goBtn.setAttribute('data-task-id', String(t.id));
          }
        }
        if (apForm) apForm.hidden = true;
      } else {
        if (apBox) apBox.hidden = true;
        if (apForm) apForm.hidden = false;
        if (lockHint) {
          if (state.isDirty) lockHint.textContent = 'Locked: save your changes with "Save & Recompute Checksum" and rerun self-check first.';
          else if (!unlocked) lockHint.textContent = 'Locked: pass 0-CCU Self-Check before entering a CCU cap and approving this run.';
          else lockHint.textContent = 'Self-check passed: enter the maximum CCU cap allowed for this run.';
        }
        var capInp = $('#ap-ccu-cap');
        var subBtn = $('#ap-submit');
        if (capInp) capInp.disabled = !unlocked;
        if (subBtn) subBtn.disabled = !unlocked;
      }
      updateOver30Warning();
      T.fixLinks();
    }

    function updateOver30Warning() {
      var capInp = $('#ap-ccu-cap');
      var box = $('#ap-over30-box');
      var chk = $('#ap-over30-chk');
      if (!capInp || !box) return;
      var val = parseFloat(capInp.value);
      var over = !isNaN(val) && val > 30;
      box.hidden = !over;
      if (!over && chk) chk.checked = false;
    }

    function renderRightSidebar() {
      renderEstimateSidebarNumbers();
      renderSelfCheck();
      renderApprovalBox();
    }

    function loadDetail() {
      if (!taskId) {
        showErr('Missing task_id in URL; cannot load task.');
        return;
      }
      T.api('/api/tasks/' + encodeURIComponent(taskId)).then(function (d) {
        showErr('');
        state.detail = d;
        state.task = d.task || d;
        state.serverEstimate = pickBackendEstimate(d) || pickBackendEstimate(state.task);
        state.previewEstimate = null;
        state.shots = (d.shots || []).map(function (s) {
          var copy = Object.assign({}, s);
          if (copy.dialogue_text === undefined || copy.dialogue_text === null) {
            copy.dialogue_text = extractDialogueFromPrompt(copy.prompt);
          }
          if (!Array.isArray(copy.ref_images)) copy.ref_images = [];
          if (!Array.isArray(copy.ref_audios)) copy.ref_audios = [];
          return copy;
        });
        state.availableImages = d.available_images || [];
        state.availableVoiceSeeds = d.available_voice_seeds || [];
        state.candidatePool = Array.isArray(d.candidate_pool) ? d.candidate_pool : [];
        state.refUpdates = Array.isArray(d.ref_updates) ? d.ref_updates : (d.ref_updates && Array.isArray(d.ref_updates.updates) ? d.ref_updates.updates : []);
        state.selfCheck = d.self_check || (state.task && state.task.self_check) || null;
        state.approval = d.approval || (state.task && state.task.approval) || null;
        state.isDirty = false;
        renderTopFields();
        renderShots();
        setDirty(false);

        if (!T.isStub) {
          Promise.all([
            T.api('/api/studio/assets?task_id=' + encodeURIComponent(taskId)).then(function (sa) {
              if (sa && Array.isArray(sa.assets)) {
                var seen = {};
                state.candidatePool.forEach(function (x) { if (x && x.asset_id) seen[x.asset_id] = true; });
                sa.assets.forEach(function (x) {
                  if (x && x.asset_id && !seen[x.asset_id]) {
                    seen[x.asset_id] = true;
                    state.candidatePool.push(x);
                  }
                });
              }
              if (sa && Array.isArray(sa.subjects)) state.studioSubjects = sa.subjects;
            }, function () {}),
            T.api('/api/tasks/' + encodeURIComponent(taskId) + '/ref-updates').then(function (ru) {
              if (ru && Array.isArray(ru.updates)) state.refUpdates = ru.updates;
            }, function () {})
          ]).then(function () {
            renderShots();
          });
        }
      }, function (e) {
        showErr('Failed to load task details: ' + (e.message || String(e)));
      });
    }

    function collectConfigPayload() {
      var shotsPayload = state.shots.map(function (s, idx) {
        var syncedPrompt = syncDialogueIntoPrompt(s.prompt, s.dialogue_text);
        return {
          shot_id: (s.shot_id || ('S' + (idx + 1))).trim(),
          stage: s.stage || (idx === 0 ? 'step1_anchor' : 'step2_anchored'),
          is_key_shot: !!s.is_key_shot,
          description: s.description || '',
          speaker: (s.speaker || '').trim(),
          frames: parseInt(s.frames, 10) || 124,
          seeds: Array.isArray(s.seeds) && s.seeds.length ? s.seeds : [20261110 + idx],
          ref_images: Array.isArray(s.ref_images) ? s.ref_images.slice(0, 3) : [],
          ref_audios: Array.isArray(s.ref_audios) ? s.ref_audios.filter(Boolean) : [],
          dialogue_text: s.dialogue_text || '',
          ui_raw_prompt: s.ui_raw_prompt || '',
          ui_at_refs: Array.isArray(s.ui_at_refs) ? s.ui_at_refs : [],
          prompt: syncedPrompt
        };
      });
      return {
        title: ($('#te-title').value || '').trim(),
        profile: $('#te-profile').value || 'speed',
        shots_selection: ($('#te-shots-sel').value || 'ALL').trim() || 'ALL',
        max_minutes: parseInt($('#te-max-min').value, 10) || 90,
        shots: shotsPayload
      };
    }

    function saveConfig() {
      var btn = $('#te-btn-save');
      showErr(''); showInfo('');
      for (var i = 0; i < state.shots.length; i++) {
        var f = parseInt(state.shots[i].frames, 10);
        if (!isValidFrames(f)) {
          showErr('Shot ' + (i + 1) + ' frame count ' + f + ' does not match the required 17k+5 rule. Fix it before saving.');
          return;
        }
        if ((state.shots[i].ref_images || []).length > 3) {
          showErr('Shot ' + (i + 1) + ' exceeds the 3 reference image limit.');
          return;
        }
      }
      if (btn) {
        btn.disabled = true;
        btn.classList.add('busy');
        btn.innerHTML = '<span class="spin" aria-hidden="true"></span>Saving...';
      }
      T.api('/api/tasks/' + encodeURIComponent(taskId) + '/config', {
        method: 'PUT',
        body: collectConfigPayload()
      }).then(function (d) {
        state.detail = d;
        state.task = d.task || d;
        state.shots = (d.shots || state.shots).map(function (s) {
          var copy = Object.assign({}, s);
          if (copy.dialogue_text === undefined || copy.dialogue_text === null) {
            copy.dialogue_text = extractDialogueFromPrompt(copy.prompt);
          }
          return copy;
        });
        state.selfCheck = d.self_check || null;
        state.approval = d.approval || null;
        state.serverEstimate = pickBackendEstimate(d) || pickBackendEstimate(state.task);
        state.previewEstimate = null;
        setDirty(false);
        renderTopFields();
        renderShots();
        showInfo('Config saved and checksum updated! Prior self-check and approval were reset; run 0-CCU Self-Check next.', 'bg-yellow-soft');
      }, function (e) {
        showErr('Failed to save config: ' + (e.message || String(e)));
      }).then(function () {
        if (btn) {
          btn.disabled = false;
          btn.classList.remove('busy');
          btn.textContent = 'Save & Recompute Checksum';
        }
      });
    }

    function addShot() {
      var nextNum = state.shots.length + 1;
      var defImg = state.availableImages && state.availableImages[0] ? [state.availableImages[0].filename || state.availableImages[0]] : [];
      state.shots.push({
        shot_id: 'S' + nextNum,
        stage: 'step2_anchored',
        is_key_shot: false,
        description: 'New Shot ' + nextNum,
        speaker: 'A',
        frames: 124,
        seeds: [20261110 + nextNum],
        ref_images: defImg.filter(Boolean).slice(0, 3),
        ref_audios: [],
        dialogue_text: '',
        prompt: ''
      });
      renderShots();
      setDirty(true);
    }

    function compileAndSaveShots() {
      var btn = $('#te-btn-compile-save');
      showErr(''); showInfo('');
      for (var i = 0; i < state.shots.length; i++) {
        var f = parseInt(state.shots[i].frames, 10);
        if (!isValidFrames(f)) {
          showErr('Shot ' + (i + 1) + ' frame count ' + f + ' does not match the required 17k+5 rule. Fix it before compiling.');
          return;
        }
        if ((state.shots[i].ref_images || []).length > 3) {
          showErr('Shot ' + (i + 1) + ' exceeds the 3 reference image limit.');
          return;
        }
      }
      if (btn) {
        btn.disabled = true;
        btn.classList.add('busy');
        btn.innerHTML = '<span class="spin" aria-hidden="true"></span>Compiling @ &amp; Saving...';
      }
      var payload = collectConfigPayload();
      payload.save = true;
      T.api('/api/tasks/' + encodeURIComponent(taskId) + '/compile-shots', {
        method: 'POST',
        body: payload
      }).then(function (d) {
        if (d && d.task) state.task = d.task;
        if (d && Array.isArray(d.shots)) {
          state.shots = d.shots.map(function (s) {
            var copy = Object.assign({}, s);
            if (copy.dialogue_text === undefined || copy.dialogue_text === null) {
              copy.dialogue_text = extractDialogueFromPrompt(copy.prompt);
            }
            if (!Array.isArray(copy.ref_images)) copy.ref_images = [];
            if (!Array.isArray(copy.ref_audios)) copy.ref_audios = [];
            return copy;
          });
        }
        state.selfCheck = (d && d.self_check) || null;
        state.approval = null;
        setDirty(false);
        loadDetail();
        showInfo('Expanded @ subject/asset refs, adapted keyframe aspect ratio, and saved structured prompts! Run 0-CCU Self-Check on the right.', 'bg-green-soft');
      }, function (e) {
        showErr('Compile @ & Save failed: ' + (e && e.message ? e.message : String(e)));
      }).finally(function () {
        if (btn) {
          btn.disabled = false;
          btn.classList.remove('busy');
          btn.textContent = 'Compile @ & Save Config';
        }
      });
    }

    function applyCandidateToShotSlot(shotIdx, slotIdx, assetObj) {
      var s = state.shots[shotIdx];
      if (!s || !assetObj) return;
      if (!Array.isArray(s.ref_images)) s.ref_images = [];
      var refKey = assetObj.filename || assetObj.asset_id || '';
      if (!refKey) return;
      if (state.candidatePool.every(function (x) { return (x.asset_id || x.filename) !== (assetObj.asset_id || assetObj.filename); })) {
        state.candidatePool.unshift(assetObj);
      }
      if (slotIdx >= 0 && slotIdx <= 2) {
        s.ref_images[slotIdx] = refKey;
        s.ref_images = s.ref_images.filter(Boolean).slice(0, 3);
      } else {
        if (s.ref_images.indexOf(refKey) >= 0) {
          showInfo('That reference image is already assigned to this shot.', 'bg-yellow-soft');
          return;
        }
        if (s.ref_images.length >= 3) {
          showErr('This shot already has 3 reference images. Clear a slot before adding another.');
          return;
        }
        s.ref_images.push(refKey);
      }
      renderShots();
      setDirty(true);
    }

    function openEditAssetPicker(shotIdx, slotIdx) {
      state.pickerCtx = { shotIdx: shotIdx, slotIdx: slotIdx };
      var dlg = $('#te-asset-picker-dialog');
      var subRow = $('#te-ap-subjects-row');
      var grid = $('#te-ap-grid');
      if (!dlg || !grid) return;

      if (subRow) {
        var subs = state.studioSubjects || [];
        subRow.innerHTML = subs.length ? subs.map(function (sub) {
          var tag = sub.at_tag || ('@' + (sub.short_name || 'Subject'));
          return '<button type="button" class="sd-subject-card" data-te-pick-subj="' + esc(sub.subject_id) + '">' +
            '<span class="strong">' + esc(tag) + '</span>' +
            '<span class="small sub">Fill face + full-body + voice</span>' +
          '</button>';
        }).join('') : '';
      }

      var allImgs = [];
      var seen = {};
      (state.candidatePool || []).concat(state.availableImages || []).forEach(function (im) {
        if (!im || im.category === 'voice') return;
        var obj = typeof im === 'string' ? { filename: im } : im;
        var k = obj.asset_id || obj.filename;
        if (!k || seen[k]) return;
        seen[k] = true;
        allImgs.push(obj);
      });

      if (!allImgs.length) {
        grid.innerHTML = '<div class="empty">No reference images available yet. Click "Inline Image Gen / Restyle" above to generate character or scene references.</div>';
      } else {
        grid.innerHTML = allImgs.map(function (im, i) {
          var u = candidateThumbUrl(im);
          var label = im.short_alias || im.filename || im.asset_id || ('Image #' + (i + 1));
          return '<button type="button" class="picker-card" data-te-pick-idx="' + i + '">' +
            '<div class="picker-card-thumb">' + (u ? '<img src="' + esc(u) + '" alt="" loading="lazy">' : esc(label)) + '</div>' +
            '<span class="small strong path-text">' + esc(label) + (im.is_starred ? ' ★' : '') + '</span>' +
          '</button>';
        }).join('');
        grid._cachedItems = allImgs;
      }
      if (!dlg.open) dlg.showModal();
    }

    function openShotStudioDrawer(shotIdx, slotIdx) {
      if (!global.FGStudio) return;
      var s = state.shots[shotIdx];
      var sidLabel = (s && s.shot_id) || ('S' + (shotIdx + 1));
      global.FGStudio.openDrawer({
        taskId: taskId,
        shotId: sidLabel,
        slotIndex: slotIdx,
        applyLabel: 'Apply to Shot (' + sidLabel + ')',
        onApplyAsset: function (asset) {
          applyCandidateToShotSlot(shotIdx, slotIdx, asset);
          showInfo('Applied image "' + (asset.short_alias || asset.filename || asset.asset_id) + '" to shot ' + sidLabel + '. Click "Compile @ & Save Config" to persist.', 'bg-green-soft');
        },
        onAssetsChanged: function () {
          loadDetail();
        }
      });
    }

    function switchToCanvasView() {
      var btn = $('#te-btn-to-canvas');
      if (btn) btn.disabled = true;
      var preSave = state.isDirty
        ? T.api('/api/tasks/' + encodeURIComponent(taskId) + '/config', { method: 'PUT', body: collectConfigPayload() })
        : Promise.resolve();
      preSave.then(function () {
        if (T.isStub) {
          global.location.href = T.canvasUrl({ taskId: taskId });
          return;
        }
        return T.api('/api/canvases').then(function (res) {
          var list = (res && Array.isArray(res.canvases)) ? res.canvases : (Array.isArray(res) ? res : []);
          var found = null;
          for (var i = 0; i < list.length; i++) {
            if (list[i] && String(list[i].task_id) === String(taskId)) { found = list[i]; break; }
          }
          if (found && (found.canvas_id || found.id)) {
            var cid = found.canvas_id || found.id;
            return T.api('/api/canvases/' + encodeURIComponent(cid) + '/sync-task', {
              method: 'POST',
              body: { direction: 'task_to_canvas', task_id: taskId }
            }).then(function () {
              global.location.href = T.canvasUrl({ canvasId: cid, taskId: taskId });
            });
          }
          return T.api('/api/canvases', {
            method: 'POST',
            body: { task_id: taskId, title: (state.task && state.task.title) || ('Task Canvas #' + taskId) }
          }).then(function (created) {
            var cObj = (created && created.canvas) || created;
            var newCid = cObj && (cObj.canvas_id || cObj.id);
            if (!newCid) {
              global.location.href = T.canvasUrl({ taskId: taskId });
              return;
            }
            return T.api('/api/canvases/' + encodeURIComponent(newCid) + '/sync-task', {
              method: 'POST',
              body: { direction: 'task_to_canvas', task_id: taskId }
            }).then(function () {
              global.location.href = T.canvasUrl({ canvasId: newCid, taskId: taskId });
            }, function () {
              global.location.href = T.canvasUrl({ canvasId: newCid, taskId: taskId });
            });
          });
        });
      }).catch(function (e) {
        if (btn) btn.disabled = false;
        showErr('Failed to switch to 2D Canvas: ' + (e && e.message ? e.message : String(e)));
      });
    }

    // Top field events
    ['#te-title', '#te-shots-sel', '#te-max-min'].forEach(function (sel) {
      var el = $(sel);
      if (el) el.addEventListener('input', function () { setDirty(true); });
    });
    var profSel = $('#te-profile');
    if (profSel) {
      profSel.addEventListener('change', function () {
        $('#te-quality-warn').hidden = (profSel.value !== 'quality');
        setDirty(true);
      });
    }
    $('#te-btn-all-shots').addEventListener('click', function () {
      $('#te-shots-sel').value = 'ALL';
      setDirty(true);
    });
    $('#te-btn-save').addEventListener('click', saveConfig);
    if ($('#te-btn-compile-save')) $('#te-btn-compile-save').addEventListener('click', compileAndSaveShots);
    if ($('#te-btn-open-studio')) {
      $('#te-btn-open-studio').addEventListener('click', function () {
        openShotStudioDrawer(0, -1);
      });
    }
    if ($('#te-btn-to-canvas')) $('#te-btn-to-canvas').addEventListener('click', switchToCanvasView);

    var apDlg = $('#te-asset-picker-dialog');
    if (apDlg) {
      $('#te-ap-close').addEventListener('click', function () { apDlg.close(); });
      $('#te-ap-open-studio').addEventListener('click', function () {
        apDlg.close();
        openShotStudioDrawer(state.pickerCtx.shotIdx || 0, state.pickerCtx.slotIdx);
      });
      apDlg.addEventListener('click', function (ev) {
        var pBtn = ev.target && ev.target.closest ? ev.target.closest('[data-te-pick-idx]') : null;
        if (pBtn) {
          var items = ($('#te-ap-grid') && $('#te-ap-grid')._cachedItems) || [];
          var picked = items[parseInt(pBtn.getAttribute('data-te-pick-idx'), 10)];
          if (picked) applyCandidateToShotSlot(state.pickerCtx.shotIdx, state.pickerCtx.slotIdx, picked);
          apDlg.close();
          return;
        }
        var sBtn = ev.target && ev.target.closest ? ev.target.closest('[data-te-pick-subj]') : null;
        if (sBtn) {
          var subId = sBtn.getAttribute('data-te-pick-subj');
          var subObj = null;
          (state.studioSubjects || []).forEach(function (x) { if (String(x.subject_id) === String(subId)) subObj = x; });
          var targetShot = state.shots[state.pickerCtx.shotIdx];
          if (subObj && targetShot) {
            (subObj.anchor_assets || []).slice(0, 2).forEach(function (aa) {
              var fk = aa.filename || aa.asset_id;
              if (fk && targetShot.ref_images.indexOf(fk) < 0 && targetShot.ref_images.length < 3) {
                targetShot.ref_images.push(fk);
              }
            });
            if (subObj.default_voice_asset && subObj.default_voice_asset.filename && (!targetShot.ref_audios || !targetShot.ref_audios.length)) {
              targetShot.ref_audios = [subObj.default_voice_asset.filename];
            }
            var tag = subObj.at_tag || ('@' + subObj.short_name);
            if (!targetShot.ui_raw_prompt || targetShot.ui_raw_prompt.indexOf(tag) < 0) {
              targetShot.ui_raw_prompt = (tag + ' ' + (targetShot.ui_raw_prompt || '')).trim();
            }
            renderShots();
            setDirty(true);
          }
          apDlg.close();
        }
      });
    }

    $('#te-btn-add-shot').addEventListener('click', addShot);
    $('#te-btn-add-shot-top').addEventListener('click', addShot);
    $('#te-error-close').addEventListener('click', function () { showErr(''); });

    // Per-shot delegated events (live pacing calc, frame bump, 3-image cap, voice, reorder/delete)
    var shotsContainer = $('#te-shots-list');
    if (shotsContainer) {
      shotsContainer.addEventListener('input', function (ev) {
        var card = ev.target && ev.target.closest ? ev.target.closest('.shot-card') : null;
        if (!card) return;
        var idx = parseInt(card.getAttribute('data-shot-idx'), 10);
        var s = state.shots[idx];
        if (!s) return;

        if (ev.target.classList.contains('shot-dialogue')) {
          s.dialogue_text = ev.target.value;
          updateShotCardDynamic(card, idx);
          setDirty(true);
        } else if (ev.target.classList.contains('shot-id-input')) {
          s.shot_id = ev.target.value;
          var box = card.querySelector('.shot-id-box');
          if (box) box.textContent = s.shot_id || ('S' + (idx + 1));
          setDirty(true);
        } else if (ev.target.classList.contains('shot-speaker-input')) {
          s.speaker = ev.target.value;
          updateShotCardDynamic(card, idx);
          setDirty(true);
        } else if (ev.target.classList.contains('shot-desc-input')) {
          s.description = ev.target.value;
          setDirty(true);
        } else if (ev.target.classList.contains('shot-ui-raw-prompt')) {
          s.ui_raw_prompt = ev.target.value;
          setDirty(true);
        } else if (ev.target.classList.contains('shot-prompt')) {
          s.prompt = ev.target.value;
          setDirty(true);
        }
      });

      shotsContainer.addEventListener('change', function (ev) {
        var card = ev.target && ev.target.closest ? ev.target.closest('.shot-card') : null;
        if (!card) return;
        var idx = parseInt(card.getAttribute('data-shot-idx'), 10);
        var s = state.shots[idx];
        if (!s) return;

        if (ev.target.classList.contains('shot-key-chk')) {
          s.is_key_shot = !!ev.target.checked;
          renderRightSidebar();
          setDirty(true);
        } else if (ev.target.classList.contains('shot-frames-select')) {
          s.frames = parseInt(ev.target.value, 10) || 124;
          updateShotCardDynamic(card, idx);
          setDirty(true);
        } else if (ev.target.classList.contains('shot-voice-select')) {
          s.ref_audios = ev.target.value ? [ev.target.value] : [];
          updateShotCardDynamic(card, idx);
          setDirty(true);
        } else if (ev.target.classList.contains('shot-ref-img')) {
          var chosen = [];
          card.querySelectorAll('.shot-ref-img').forEach(function (chk) {
            if (chk.checked) chosen.push(chk.value);
          });
          if (chosen.length > 3) {
            ev.target.checked = false;
            return;
          }
          s.ref_images = chosen;
          var atLimit = chosen.length >= 3;
          card.querySelectorAll('.shot-ref-img').forEach(function (chk) {
            var chip = chk.closest('.ref-chip');
            var dis = !chk.checked && atLimit;
            chk.disabled = dis;
            if (chip) {
              chip.className = 'ref-chip' + (chk.checked ? ' is-selected' : '') + (dis ? ' is-disabled' : '');
            }
          });
          var cntEl = card.querySelector('.shot-img-cnt');
          if (cntEl) cntEl.textContent = String(chosen.length);
          var limEl = card.querySelector('.shot-img-limit-msg');
          if (limEl) limEl.hidden = !atLimit;
          setDirty(true);
        }
      });

      shotsContainer.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('button') : null;
        if (!btn) return;
        var card = btn.closest('.shot-card');
        if (!card) return;
        var idx = parseInt(card.getAttribute('data-shot-idx'), 10);
        var s = state.shots[idx];
        if (!s) return;

        if (btn.hasAttribute('data-preset-frames')) {
          s.frames = parseInt(btn.getAttribute('data-preset-frames'), 10) || 124;
          updateShotCardDynamic(card, idx);
          setDirty(true);
        } else if (btn.classList.contains('btn-fix-frames')) {
          s.frames = parseInt(btn.getAttribute('data-rec-frames'), 10) || 158;
          updateShotCardDynamic(card, idx);
          setDirty(true);
        } else if (btn.classList.contains('shot-move-up') && idx > 0) {
          var upTmp = state.shots[idx - 1];
          state.shots[idx - 1] = state.shots[idx];
          state.shots[idx] = upTmp;
          renderShots();
          setDirty(true);
        } else if (btn.classList.contains('shot-move-down') && idx < state.shots.length - 1) {
          var dnTmp = state.shots[idx + 1];
          state.shots[idx + 1] = state.shots[idx];
          state.shots[idx] = dnTmp;
          renderShots();
          setDirty(true);
        } else if (btn.classList.contains('shot-del') && state.shots.length > 1) {
          state.shots.splice(idx, 1);
          renderShots();
          setDirty(true);
        } else if (btn.classList.contains('shot-open-picker')) {
          openEditAssetPicker(idx, parseInt(btn.getAttribute('data-slot-idx'), 10));
        } else if (btn.classList.contains('shot-open-studio')) {
          openShotStudioDrawer(idx, parseInt(btn.getAttribute('data-slot-idx'), 10));
        } else if (btn.classList.contains('shot-slot-clear')) {
          var cSlot = parseInt(btn.getAttribute('data-slot-idx'), 10);
          if (Array.isArray(s.ref_images)) {
            s.ref_images.splice(cSlot, 1);
            renderShots();
            setDirty(true);
          }
        } else if (btn.classList.contains('shot-slot-move')) {
          var mSlot = parseInt(btn.getAttribute('data-slot-idx'), 10);
          var dirSlot = parseInt(btn.getAttribute('data-dir'), 10);
          var nextSlot = mSlot + dirSlot;
          if (Array.isArray(s.ref_images) && nextSlot >= 0 && nextSlot < s.ref_images.length) {
            var tmpRef = s.ref_images[mSlot];
            s.ref_images[mSlot] = s.ref_images[nextSlot];
            s.ref_images[nextSlot] = tmpRef;
            renderShots();
            setDirty(true);
          }
        } else if (btn.classList.contains('shot-apply-ref-update')) {
          btn.disabled = true;
          T.api('/api/tasks/' + encodeURIComponent(taskId) + '/apply-ref-update', {
            method: 'POST',
            body: {
              shot_id: btn.getAttribute('data-shot-id') || s.shot_id,
              old_asset_id: btn.getAttribute('data-old-aid') || undefined,
              old_filename: btn.getAttribute('data-old-fn') || undefined,
              new_asset_id: btn.getAttribute('data-new-aid')
            }
          }).then(function () {
            showInfo('Switched shot reference to the newer version! Prior approval was reset by safety policy; rerun 0-CCU Self-Check.', 'bg-yellow-soft');
            loadDetail();
          }, function (e) {
            btn.disabled = false;
            showErr('Failed to apply newer reference image: ' + (e && e.message ? e.message : String(e)));
          });
        }
      });
    }

    // 0-CCU Self-Check button
    var scBtn = $('#te-btn-selfcheck');
    if (scBtn) {
      scBtn.addEventListener('click', function () {
        if (state.isDirty) {
          showErr('Save your unsaved edits before running 0-CCU Self-Check.');
          return;
        }
        showErr(''); showInfo('');
        scBtn.disabled = true;
        scBtn.classList.add('busy');
        scBtn.innerHTML = '<span class="spin" aria-hidden="true"></span>Running 0-CCU Self-Check...';
        T.api('/api/tasks/' + encodeURIComponent(taskId) + '/self-check', { method: 'POST', body: {} }).then(function (res) {
          state.selfCheck = res.self_check || res;
          if (res.task) state.task = res.task;
          renderTopFields();
          renderRightSidebar();
          if (state.selfCheck && state.selfCheck.passed) {
            showInfo('0-CCU Self-Check passed! Budget Approval is now unlocked on the right—enter your CCU cap manually.', 'bg-green-soft');
          } else {
            showErr('0-CCU Self-Check failed. Review the check details on the right and fix any guardrail violations.');
          }
        }, function (e) {
          showErr('Self-check request failed: ' + (e.message || String(e)));
        }).then(function () {
          scBtn.classList.remove('busy');
          scBtn.textContent = 'Run 0-CCU Self-Check';
          renderSelfCheck();
        });
      });
    }

    // Budget Approval form (ccu_cap empty by default, >30 strong warning checkbox)
    var capInp = $('#ap-ccu-cap');
    if (capInp) {
      capInp.value = '';
      capInp.addEventListener('input', updateOver30Warning);
    }
    var apForm = $('#ap-form');
    if (apForm) {
      apForm.addEventListener('submit', function (ev) {
        ev.preventDefault();
        showErr('');
        var raw = ($('#ap-ccu-cap').value || '').trim();
        var cap = Number(raw);
        if (!raw || isNaN(cap) || cap <= 0) {
          showErr('Enter a positive run CCU cap manually.');
          $('#ap-ccu-cap').focus();
          return;
        }
        var over30 = cap > 30;
        var chk30 = $('#ap-over30-chk');
        var confirmed30 = !!(chk30 && chk30.checked);
        if (over30 && !confirmed30) {
          showErr('Run CCU cap exceeds 30. Check the high-budget confirmation box below before approving.');
          if (chk30) chk30.focus();
          return;
        }
        var subBtn = $('#ap-submit');
        subBtn.disabled = true;
        subBtn.classList.add('busy');
        subBtn.innerHTML = '<span class="spin" aria-hidden="true"></span>Approving...';
        T.api('/api/tasks/' + encodeURIComponent(taskId) + '/approve', {
          method: 'POST',
          body: { ccu_cap: cap, confirmed_over_30: confirmed30 }
        }).then(function (res) {
          if (res.task) state.task = res.task;
          state.approval = res.approval || (res.task && res.task.approval) || { ccu_cap: cap, confirmed_over_30: confirmed30 };
          renderTopFields();
          renderApprovalBox();
          var box = $('#ap-success-box');
          if (box) {
            box.innerHTML = '<span class="strong">Run approved (cap ' + esc(T.num(cap)) + ' CCU)!</span>' +
              '<a class="btn bg-green" href="' + esc(T.taskUrl(taskId, 'run')) + '" data-page="task_run" data-task-id="' + esc(taskId) + '">Open Run &amp; QC to Start</a>';
            box.hidden = false;
            T.fixLinks();
          }
        }, function (e) {
          showErr('Approval failed: ' + (e.message || String(e)));
        }).then(function () {
          subBtn.classList.remove('busy');
          subBtn.textContent = 'Approve Run';
          renderApprovalBox();
        });
      });
    }

    var revokeBtn = $('#te-btn-revoke');
    if (revokeBtn) {
      revokeBtn.addEventListener('click', function () {
        revokeBtn.disabled = true;
        T.api('/api/tasks/' + encodeURIComponent(taskId) + '/revoke-approval', { method: 'POST', body: {} }).then(function (res) {
          if (res.task) state.task = res.task;
          state.approval = null;
          if ($('#ap-success-box')) $('#ap-success-box').hidden = true;
          renderTopFields();
          renderApprovalBox();
          showInfo('Approval revoked. Enter a new CCU cap whenever you are ready to re-approve.', 'bg-yellow-soft');
        }, function (e) {
          showErr('Failed to revoke approval: ' + (e.message || String(e)));
        }).then(function () {
          revokeBtn.disabled = false;
        });
      });
    }

    loadDetail();
  }

  // ---------------------------------------------------------------- Page 3: task_run.html
  function initRunPage() {
    initShell();
    var taskId = T.parseTaskId();
    var state = {
      detail: null,
      task: null,
      run: null,
      shots: [],
      autoScroll: true,
      pollTimer: null
    };

    function showErr(msg) {
      var box = $('#tr-error');
      if (!box) return;
      if (!msg) { box.hidden = true; return; }
      T.setText('#tr-error-text', msg);
      box.hidden = false;
    }

    function showInfo(msg, cls) {
      var box = $('#tr-info');
      if (!box) return;
      if (!msg) { box.hidden = true; return; }
      box.className = 'banner ' + (cls || 'bg-yellow-soft');
      T.setText('#tr-info-text', msg);
      box.hidden = false;
    }

    var qcCtrl = null;

    var P = global.FGPower ? global.FGPower.create({
      onLedgerUpdated: function () { loadTaskDetail(); },
      onSessionsChanged: function () { loadTaskDetail(); },
      onPowerStateRender: function () { renderTakeoverBanner(); },
      onActionError: function (msg) { showErr(msg); }
    }) : null;

    function getTakeoverInfo() {
      var pTake = (P && P.getState && P.getState().takeover) || null;
      var tKeep = (state.task && state.task.machine_keepalive) || (state.detail && state.detail.machine_keepalive) || null;
      var qMs = (qcCtrl && qcCtrl.getMachineStatus && qcCtrl.getMachineStatus()) || null;
      var src = (pTake && pTake.takeover_active) ? pTake
        : ((tKeep && tKeep.takeover_active) ? tKeep
        : ((qMs && qMs.takeover_active) ? qMs : null));
      return src;
    }

    function renderTakeoverBanner() {
      var banner = $('#tr-takeover-banner');
      if (!banner) return;
      var info = getTakeoverInfo();
      if (!info || !info.takeover_active) {
        banner.hidden = true;
        return;
      }
      var hhmm = info.keep_alive_hhmm || formatHHMM(info.keep_alive_until || info.auto_stop_at) || 'scheduled cutoff';
      var text = (info.auto_trigger_skipped && info.idle_notice)
        ? info.idle_notice
        : (info.notice || ('GPU runtime is active; auto-stop at ' + hhmm));
      T.setText('#tr-takeover-text', text);
      var sName = info.session_name || info.active_session_name || '';
      var subParts = [];
      if (sName) subParts.push('Session ' + sName);
      if (info.remaining_minutes !== undefined && info.remaining_minutes !== null) {
        subParts.push('~' + Math.max(0, Math.round(Number(info.remaining_minutes))) + ' min left');
      }
      subParts.push('Ready for immediate rerun or resume without cold boot');
      T.setText('#tr-takeover-sub', subParts.join(' · '));

      var stopBtn = $('#tr-takeover-stop-btn');
      if (stopBtn) {
        if (sName) {
          stopBtn.hidden = false;
          stopBtn.setAttribute('data-stop-session', sName);
          stopBtn.disabled = !!(P && P.isStoppingSession && P.isStoppingSession(sName));
        } else {
          stopBtn.hidden = true;
        }
      }
      banner.hidden = false;
    }

    function shotStatusMeta(st) {
      var m = {
        pending: { label: 'Pending', cls: 'bg-white', cardCls: 'is-pending' },
        queued: { label: 'Queued', cls: 'bg-white', cardCls: 'is-pending' },
        running: { label: 'Rendering', cls: 'bg-yellow', cardCls: 'is-running' },
        downloading: { label: 'Downloading & QC', cls: 'bg-yellow', cardCls: 'is-running' },
        qc_passed: { label: 'QC Passed', cls: 'bg-green', cardCls: 'is-passed' },
        passed: { label: 'QC Passed', cls: 'bg-green', cardCls: 'is-passed' },
        completed: { label: 'QC Passed', cls: 'bg-green', cardCls: 'is-passed' },
        failed: { label: 'Failed', cls: 'bg-red', cardCls: 'is-failed' },
        qc_failed: { label: 'QC Failed', cls: 'bg-red', cardCls: 'is-failed' },
        skipped: { label: 'Skipped', cls: 'bg-white', cardCls: 'is-pending' }
      };
      return m[st] || { label: st || 'Pending', cls: 'bg-white', cardCls: 'is-pending' };
    }

    function formatDurationSec(sec) {
      if (sec === null || sec === undefined || isNaN(Number(sec))) return D;
      var s = Math.max(0, Math.round(Number(sec)));
      if (s < 60) return s + 's';
      return Math.floor(s / 60) + 'm ' + (s % 60) + 's';
    }

    function parseJsonVal(v, fallback) {
      if (v === null || v === undefined || v === '') return fallback;
      if (typeof v !== 'string') return v;
      try { return JSON.parse(v); } catch (_) { return fallback; }
    }

    function runPhaseLabel(phase, fallback) {
      var map = {
        queued: 'Queued',
        starting: 'Starting run',
        starting_session: 'Allocating Colab GPU session',
        bootstrap_ready: 'ComfyUI runtime ready',
        voice_step: 'Extracting voice reference',
        running_shots: 'Rendering shots & running QC',
        pausing: 'Pausing after current shot',
        stopping: 'Verifying runtime shutdown',
        paused: 'Paused safely',
        completed: 'Completed',
        aborted: 'Aborted & stopped',
        failed: 'Execution failed'
      };
      return (phase && map[phase]) || phase || fallback;
    }

    function buildShotRunStates(r, t, shotsList) {
      if (Array.isArray(r.shots) && r.shots.length) return r.shots;
      var byId = {};
      (shotsList || []).forEach(function (s) {
        if (s && s.shot_id) byId[s.shot_id] = s;
      });
      var reqIds = parseJsonVal(r.shots_requested || r.shots_requested_json, null);
      if (!Array.isArray(reqIds) || !reqIds.length) {
        reqIds = (shotsList || []).map(function (s) { return s.shot_id; }).filter(Boolean);
      }
      var completedArr = parseJsonVal(r.completed_shots || r.completed_shots_json || t.completed_shots, []);
      var completedSet = {};
      if (Array.isArray(completedArr)) {
        completedArr.forEach(function (sid) { completedSet[String(sid)] = true; });
      }
      var qcMap = parseJsonVal(r.qc_summary || r.qc_summary_json, {});
      if (!qcMap || typeof qcMap !== 'object' || Array.isArray(qcMap)) qcMap = {};
      var curId = r.current_shot_id || '';
      var isRunning = t.status === 'running';

      return reqIds.map(function (sid) {
        var orig = byId[sid] || {};
        var qc = qcMap[sid] || null;
        var st = 'pending';
        var detail = '';
        var resStr = '';
        var fr = orig.frames || null;
        if (qc && typeof qc === 'object') {
          st = qc.passed === false ? 'qc_failed' : 'qc_passed';
          resStr = qc.resolution || '';
          fr = qc.actual_frames || qc.expected_frames || fr;
          if (qc.actual_frames && qc.expected_frames) {
            detail = 'Output ' + qc.actual_frames + ' / Target ' + qc.expected_frames + ' frames';
          }
        } else if (completedSet[sid]) {
          st = 'qc_passed';
        } else if (isRunning && curId === sid) {
          st = 'running';
        }
        return {
          shot_id: sid,
          status: st,
          frames: fr,
          resolution: resStr,
          detail: detail
        };
      });
    }

    function renderRun() {
      var t = state.task || {};
      var r = state.run || {};
      var meta = statusMeta(t.status);

      T.setText('#tr-title', t.title || ('Task #' + t.id));
      var pill = $('#tr-status-pill');
      if (pill) {
        pill.className = 'pill ' + meta.cls;
        pill.textContent = meta.label;
      }

      var editLink = $('#tr-edit-link');
      if (editLink) {
        editLink.setAttribute('href', T.taskUrl(t.id, 'edit'));
        editLink.setAttribute('data-task-id', String(t.id));
      }
      var cvLink = $('#tr-canvas-link');
      if (cvLink && T.canvasUrl) {
        cvLink.setAttribute('href', T.canvasUrl({ taskId: t.id }));
        cvLink.setAttribute('data-task-id', String(t.id));
      }

      var isRunning = t.status === 'running';
      var isApproved = t.status === 'approved' && !(t.approval && t.approval.consumed);
      var canResume = t.status === 'paused' || t.status === 'interrupted';
      var btnRun = $('#tr-btn-run');
      var btnResume = $('#tr-btn-resume');
      var btnPause = $('#tr-btn-pause');
      var btnAbort = $('#tr-btn-abort');
      if (btnRun) {
        btnRun.hidden = !isApproved;
        btnRun.disabled = isRunning;
      }
      if (btnResume) {
        btnResume.hidden = !canResume;
        btnResume.disabled = !canResume;
      }
      if (btnPause) {
        btnPause.hidden = !isRunning;
        var pauseReq = !!(r.pause_after_shot || r.pause_requested);
        btnPause.disabled = !isRunning || pauseReq;
        btnPause.textContent = pauseReq ? 'Requested: Pause After Shot...' : 'Pause After Shot';
      }
      if (btnAbort) {
        btnAbort.hidden = !isRunning;
        btnAbort.disabled = !isRunning;
      }
      renderTakeoverBanner();

      // 4-cell summary strip
      var phaseTxt = r.phase_label || runPhaseLabel(r.phase, meta.label);
      var elapsed = D;
      if (r.elapsed_sec !== undefined && r.elapsed_sec !== null) {
        elapsed = formatDurationSec(r.elapsed_sec);
      } else if (r.started_at && r.finished_at) {
        var diffSec = (Date.parse(r.finished_at) - Date.parse(r.started_at)) / 1000;
        elapsed = !isNaN(diffSec) ? formatDurationSec(diffSec) : T.since(r.started_at);
      } else if (r.started_at) {
        elapsed = T.since(r.started_at);
      }
      T.setHTML('#tr-phase', '<span class="strong">' + esc(phaseTxt) + '</span><span class="sub small">Elapsed ' + esc(elapsed) + '</span>');

      // Shot progress counters
      var shotStates = buildShotRunStates(r, t, state.shots);
      var nPass = 0, nRun = 0, nFail = 0, nWait = 0;
      shotStates.forEach(function (ss) {
        var st = ss.status || 'pending';
        if (st === 'qc_passed' || st === 'passed' || st === 'completed') nPass++;
        else if (st === 'running' || st === 'downloading') nRun++;
        else if (st === 'failed' || st === 'qc_failed') nFail++;
        else nWait++;
      });
      T.setHTML('#tr-shots-progress',
        '<span class="strong">' + esc(nPass) + ' passed · ' + esc(nRun) + ' running · ' + esc(nWait) + ' queued' + (nFail ? ' · ' + esc(nFail) + ' failed' : '') + '</span>' +
        '<span class="sub small">Profile ' + esc(profileLabel(t.profile)) + ' · Selection ' + esc(t.shots_selection || 'ALL') + '</span>');

      // Spend cap and estimated / measured CCU
      var capVal = r.ccu_cap || (t.approval && t.approval.ccu_cap);
      var estObj = pickBackendEstimate(state.detail) || pickBackendEstimate(t);
      var estCcu = estObj ? estObj.est_ccu : null;
      var spentEst = r.estimated_spent_ccu !== undefined && r.estimated_spent_ccu !== null
        ? r.estimated_spent_ccu
        : (r.est_spent_ccu !== undefined && r.est_spent_ccu !== null ? r.est_spent_ccu : r.est_used_ccu);
      var actualCcu = r.actual_ccu;
      var ccuMain = actualCcu !== undefined && actualCcu !== null
        ? ((r.actual_ccu_is_estimate ? ('~' + T.numEst(actualCcu, true)) : ('Measured ' + esc(T.num(actualCcu)))) + ' CCU')
        : (spentEst !== undefined && spentEst !== null
          ? ('Spent ~' + T.numEst(spentEst, true) + ' CCU')
          : (estCcu !== undefined && estCcu !== null ? ('Est. ' + T.numEst(estCcu, true) + ' CCU') : D));
      T.setHTML('#tr-ccu-summary',
        '<span class="num">' + ccuMain + '</span>' +
        '<span class="sub small">Approved Cap: ' + (capVal ? esc(T.num(capVal)) + ' CCU' : 'Unset') + '</span>');

      // Bound runtime session
      var sessName = r.session_name || t.session_name || D;
      var acc = r.accelerator || 'G4';
      T.setHTML('#tr-session-info',
        '<span class="num">' + esc(sessName) + '</span>' +
        '<span class="sub small">GPU ' + esc(acc) + (t.max_minutes ? ' · Max ' + esc(t.max_minutes) + ' min' : '') + '</span>');

      // Fallback shot list before QC data arrives
      if (qcCtrl && (!qcCtrl.getData() || !Array.isArray(qcCtrl.getData().shots) || !qcCtrl.getData().shots.length)) {
        qcCtrl.renderFallback(t, r, state.shots);
      }

      // Timeline
      renderTimeline(t, r, shotStates);

      // Live log output box
      var logEl = $('#tr-log-box');
      if (logEl) {
        var logText = '';
        var parsedTail = parseJsonVal(r.log_tail_json, null);
        if (Array.isArray(r.logs)) logText = r.logs.join('\n');
        else if (typeof r.log_tail === 'string') logText = r.log_tail;
        else if (typeof r.logs === 'string') logText = r.logs;
        else if (Array.isArray(parsedTail) && parsedTail.length) logText = parsedTail.join('\n');
        if (!logText && r.error) logText = '[ERROR] ' + String(r.error);
        logEl.textContent = logText || (isApproved ? 'Task approved. Click "Start Run" above to begin execution.' : 'No execution logs yet.');
        if (state.autoScroll) {
          logEl.scrollTop = logEl.scrollHeight;
        }
      }

      // Adaptive polling while running
      if (isRunning && !state.pollTimer && !T.isStub) {
        state.pollTimer = setInterval(loadTaskDetail, 2500);
      } else if (!isRunning && state.pollTimer) {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
      }
      T.fixLinks();
    }

    function renderTimeline(t, r, shotStates) {
      var ul = $('#tr-timeline');
      var cntEl = $('#tr-timeline-count');
      if (!ul) return;
      var events = [];
      if (state.detail && Array.isArray(state.detail.timeline)) {
        state.detail.timeline.forEach(function (ev) {
          events.push({ ts: ev.ts || ev.at || ev.time || '', text: ev.text || ev.message || ev.event || '' });
        });
      }
      if (!events.length) {
        if (t.created_at) events.push({ ts: t.created_at, text: 'Task created (' + profileLabel(t.profile) + ')' });
        if (t.approval && t.approval.approved_at) events.push({ ts: t.approval.approved_at, text: 'Run approved · Cap ' + T.num(t.approval.ccu_cap) + ' CCU' });
        if (r && r.started_at) events.push({ ts: r.started_at, text: (r.is_takeover ? 'Started on active runtime' : 'Booted runtime & started') + (r.session_name ? (' · ' + r.session_name) : '') });
        var qData = qcCtrl && qcCtrl.getData ? qcCtrl.getData() : null;
        if (qData && Array.isArray(qData.shots)) {
          qData.shots.forEach(function (s) {
            (s.takes || []).forEach(function (tk) {
              if (tk.completed_at) {
                events.push({ ts: tk.completed_at, text: s.shot_id + ' Version ' + (tk.version || 1) + ' rendered and screened' });
              }
            });
            if (s.finalized_at) {
              events.push({ ts: s.finalized_at, text: s.shot_id + ' finalized' });
            }
          });
          if (qData.delivery && qData.delivery.created_at) {
            events.push({ ts: qData.delivery.created_at, text: 'Assembled & exported delivery cut' });
          }
        }
        if (r && r.finished_at) events.push({ ts: r.finished_at, text: runPhaseLabel(r.phase, statusMeta(t.status).label) });
      }
      if (cntEl) cntEl.textContent = events.length + (events.length === 1 ? ' event' : ' events');
      if (!events.length) {
        ul.innerHTML = '<li><span class="ts">--:--</span><span>Waiting for run events...</span></li>';
        return;
      }
      events.sort(function (a, b) {
        return String(b.ts || '').localeCompare(String(a.ts || ''));
      });
      ul.innerHTML = events.map(function (ev) {
        return '<li><span class="ts">' + esc(ev.ts ? T.clock(ev.ts) : '--:--') + '</span><span>' + esc(ev.text) + '</span></li>';
      }).join('');
    }

    function loadTaskDetail() {
      if (!taskId) {
        showErr('Missing task_id in URL; cannot load task.');
        return Promise.resolve();
      }
      var p1 = T.api('/api/tasks/' + encodeURIComponent(taskId)).then(function (d) {
        showErr('');
        state.detail = d;
        state.task = d.task || d;
        state.run = d.active_run || d.last_run || (state.task && state.task.last_run) || null;
        state.shots = d.shots || [];
        renderRun();
      }, function (e) {
        showErr('Failed to load run status: ' + (e.message || String(e)));
      });
      var p2 = qcCtrl ? qcCtrl.loadQC() : Promise.resolve(null);
      return Promise.all([p1, p2]);
    }

    // Action button events
    var runBtn = $('#tr-btn-run');
    if (runBtn) {
      runBtn.addEventListener('click', function () {
        if (runBtn.disabled) return;
        showErr(''); showInfo('');
        runBtn.disabled = true;
        runBtn.classList.add('busy');
        runBtn.innerHTML = '<span class="spin" aria-hidden="true"></span>Starting run...';
        T.api('/api/tasks/' + encodeURIComponent(taskId) + '/run', { method: 'POST', body: {} }).then(function (res) {
          if (res.run) state.run = res.run;
          if (res.task) state.task = res.task;
          showInfo('Run started! Live boot, shot QC, and shutdown verification updates will appear below.', 'bg-yellow-soft');
          loadTaskDetail();
          if (P) P.loadPowerState();
        }, function (e) {
          showErr('Failed to start run: ' + (e.message || String(e)));
        }).then(function () {
          runBtn.classList.remove('busy');
          runBtn.textContent = 'Start Run';
          renderRun();
        });
      });
    }

    var resumeBtn = $('#tr-btn-resume');
    if (resumeBtn) {
      resumeBtn.addEventListener('click', function () {
        if (resumeBtn.disabled) return;
        showErr(''); showInfo('');
        resumeBtn.disabled = true;
        resumeBtn.classList.add('busy');
        resumeBtn.innerHTML = '<span class="spin" aria-hidden="true"></span>Preparing resume...';
        T.api('/api/tasks/' + encodeURIComponent(taskId) + '/resume-remaining', { method: 'POST', body: {} }).then(function () {
          global.location.href = T.taskUrl(taskId, 'edit');
        }, function (e) {
          resumeBtn.disabled = false;
          resumeBtn.classList.remove('busy');
          resumeBtn.textContent = 'Resume Remaining Shots';
          showErr('Failed to prepare resume: ' + (e.message || String(e)));
        });
      });
    }

    var pauseBtn = $('#tr-btn-pause');
    if (pauseBtn) {
      pauseBtn.addEventListener('click', function () {
        if (pauseBtn.disabled) return;
        showErr('');
        pauseBtn.disabled = true;
        T.api('/api/tasks/' + encodeURIComponent(taskId) + '/pause-after-shot', { method: 'POST', body: {} }).then(function (res) {
          if (res.run) state.run = res.run;
          if (res.task) state.task = res.task;
          if (res.shutdown && P && P.upsertShutdownLocal) P.upsertShutdownLocal(res.shutdown);
          var tkInfo = getTakeoverInfo();
          var isTakeover = !!((res.run && res.run.is_takeover) || (state.run && state.run.is_takeover) || (tkInfo && tkInfo.takeover_active));
          if (isTakeover) {
            showInfo('Pause requested: task will pause after the current shot finishes while the active runtime stays up until its cutoff. Resuming remaining shots requires fresh Budget Approval.', 'bg-yellow-soft');
          } else {
            showInfo('Pause requested: runtime will shut down after the current shot downloads and completes QC. Resuming requires fresh Budget Approval and boot.', 'bg-yellow-soft');
          }
          renderRun();
        }, function (e) {
          showErr('Failed to send pause request: ' + (e.message || String(e)));
          renderRun();
        });
      });
    }

    var abortDlg = $('#abort-dialog');
    var abortBtn = $('#tr-btn-abort');
    if (abortBtn && abortDlg) {
      abortBtn.addEventListener('click', function () {
        $('#abort-err').hidden = true;
        if (!abortDlg.open) abortDlg.showModal();
      });
      $('#abort-cancel-btn').addEventListener('click', function () { abortDlg.close(); });
      $('#abort-confirm-btn').addEventListener('click', function () {
        var okBtn = $('#abort-confirm-btn');
        okBtn.disabled = true;
        okBtn.innerHTML = '<span class="spin" aria-hidden="true"></span>Aborting &amp; Stopping...';
        T.api('/api/tasks/' + encodeURIComponent(taskId) + '/abort', { method: 'POST', body: {} }).then(function (res) {
          abortDlg.close();
          if (res.run) state.run = res.run;
          if (res.task) state.task = res.task;
          if (res.shutdown && P && P.upsertShutdownLocal) P.upsertShutdownLocal(res.shutdown);
          if (P) P.loadPowerState();
          showInfo('Immediate abort requested. Shutdown verification below is confirming zero active sessions and 180s ledger settlement.', 'bg-red-soft');
          loadTaskDetail();
        }, function (e) {
          T.setText('#abort-err', 'Abort failed: ' + (e.message || String(e)));
          $('#abort-err').hidden = false;
        }).then(function () {
          okBtn.disabled = false;
          okBtn.textContent = 'Abort & Stop';
        });
      });
    }

    var logEl = $('#tr-log-box');
    var followBtn = $('#tr-log-follow');
    if (followBtn) followBtn.checked = state.autoScroll;
    if (logEl) {
      logEl.addEventListener('scroll', function () {
        var atBottom = (logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight) < 36;
        state.autoScroll = atBottom;
        if (followBtn) followBtn.checked = atBottom;
      });
    }
    if (followBtn && logEl) {
      followBtn.addEventListener('change', function () {
        state.autoScroll = !!followBtn.checked;
        if (state.autoScroll) logEl.scrollTop = logEl.scrollHeight;
      });
    }
    $('#tr-error-close').addEventListener('click', function () { showErr(''); });
    var runStudioBtn = $('#tr-btn-open-studio');
    if (runStudioBtn) {
      runStudioBtn.addEventListener('click', function () {
        if (global.FGStudio) {
          global.FGStudio.openDrawer({
            taskId: taskId,
            onAssetsChanged: function () { loadTaskDetail(); }
          });
        }
      });
    }

    if (global.FGTaskQC) {
      qcCtrl = global.FGTaskQC.create({
        taskId: taskId,
        onQcUpdated: function () {
          renderTakeoverBanner();
          if (state.task) renderTimeline(state.task, state.run || {}, []);
        },
        onActionSuccess: function () {
          loadTaskDetail();
          if (P) P.loadPowerState();
        }
      });
    }

    loadTaskDetail();
    if (P) P.loadPowerState();
    T.subscribe(function (p) {
      if (p.power && P) P.applyPowerPayload(p.power);
      if (p.tasks_summary || p.active_task_run) loadTaskDetail();
      else if ((p.drive || p.drive_status || p.drive_jobs || p.assets) && qcCtrl) qcCtrl.loadQC();
    });
  }

  global.FGTasks = {
    initListPage: initListPage,
    initEditPage: initEditPage,
    initRunPage: initRunPage,
    calcShotMetrics: calcShotMetrics,
    isValidFrames: isValidFrames,
    countSpokenChars: countSpokenChars
  };
})(window);
