/* =========================================================================
   FrameGrid Studio · Assets & Cloud Storage (assets.html)
   API contract (drive.py / main.py):
   - GET  /api/drive/status
   - POST /api/drive/auth/start
   - POST /api/drive/disconnect
   - GET  /api/drive/browse?folder_id=...
   - POST /api/drive/import
   - GET  /api/assets?task_id=...
   - POST /api/assets/upload-local
   - POST /api/assets/precheck
   - GET  /api/assets/precheck-image/{task_id}?t=...
   - POST /api/drive/upload
   - POST /api/drive/jobs/resume
   - POST /api/drive/project-folder/confirm
   - POST /api/drive/backfill-confirm
   Rules: zero hardcoded color literals; never display tokens, secrets, or resumable session URIs;
          escape all dynamic text via FG.esc(); validate safe Drive URLs & verification state before opening links.
   ========================================================================= */
(function (global) {
  'use strict';

  var T = global.FG;
  if (!T) return;
  var $ = T.$, esc = T.esc, D = T.DASH, DRV = T.drive;
  var fmtBytes = DRV.fmtBytes;
  var isSafeDriveUrl = DRV.isSafeDriveUrl;
  var syncBadgeMeta = DRV.syncBadgeMeta;
  var copyText = DRV.copyText;

  var TASK_STATUS_LABEL = {
    draft: { text: 'Draft · Preflight Pending', cls: 'bg-white' },
    self_check_failed: { text: 'Preflight Failed', cls: 'bg-red-soft' },
    pending_approval: { text: 'Pending Approval', cls: 'bg-pink-soft' },
    approved: { text: 'Approved · Queued', cls: 'bg-yellow' },
    queued: { text: 'Queued', cls: 'bg-yellow' },
    running: { text: 'Running', cls: 'bg-yellow' },
    paused: { text: 'Paused', cls: 'bg-blue-soft' },
    interrupted: { text: 'Interrupted', cls: 'bg-red-soft' },
    completed: { text: 'Completed', cls: 'bg-green' },
    aborted: { text: 'Aborted', cls: 'bg-red-soft' },
    failed: { text: 'Failed', cls: 'bg-red-soft' }
  };

  function isSafeLocalUrl(url) {
    if (!url || typeof url !== 'string') return false;
    return /^\/[^/]/.test(url.trim());
  }

  function specBadgeMeta(asset) {
    var lvl = String((asset && asset.spec_level) || '').toLowerCase();
    if (lvl === 'fail' || lvl === 'error' || (asset && asset.spec_ok === false && lvl !== 'warn' && lvl !== 'warning')) {
      return { text: 'Failed', cls: 'bg-red' };
    }
    if (lvl === 'warn' || lvl === 'warning') {
      return { text: 'Warning', cls: 'bg-yellow' };
    }
    return { text: 'Passed', cls: 'bg-green-soft' };
  }

  function initShell() {
    var env = null, health = null, envErr = null;
    function render() {
      T.setHTML('#env-nav', T.envHTML(env, health, envErr));
      T.setHTML('#env-main', T.envHTML(env, health, envErr));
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

  function initAssetsPage() {
    initShell();

    var urlParams = new URLSearchParams(location.search);
    var state = {
      selectedTaskId: urlParams.get('task_id') || '',
      driveStatus: null,
      tasks: [],
      assets: [],
      studioSubjects: [],
      studioAssets: [],
      activeVerByGroup: {},
      jobs: [],
      precheck: null,
      taskOutputs: [],
      precheckBust: Date.now(),
      browse: {
        currentFolderId: '',
        parentId: null,
        breadcrumbs: [],
        items: [],
        selectedIds: {}
      },
      pollTimer: null
    };

    function showErr(msg) {
      var box = $('#as-error');
      if (!box) return;
      if (!msg) { box.hidden = true; return; }
      T.setText('#as-error-text', msg);
      box.hidden = false;
    }

    function showInfo(msg) {
      var box = $('#as-info');
      if (!box) return;
      if (!msg) { box.hidden = true; return; }
      T.setText('#as-info-text', msg);
      box.hidden = false;
    }

    function stopPoll() {
      if (state.pollTimer) {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
      }
    }

    function hasActiveSyncJobs() {
      var ds = state.driveStatus || {};
      if (Number(ds.active_jobs_count || 0) > 0) return true;
      return (state.jobs || []).some(function (j) {
        var st = String((j && j.status) || '').toLowerCase();
        return st === 'running' || st === 'verifying' || st === 'queued' || st === 'pending';
      });
    }

    function syncPollLoop() {
      if (T.isStub) { stopPoll(); return; }
      var ds = state.driveStatus || {};
      var needPoll = ds.status === 'authorizing' || !!ds.authorizing || hasActiveSyncJobs();
      if (needPoll) {
        if (!state.pollTimer) {
          state.pollTimer = setInterval(function () {
            loadDriveStatus();
            if (hasActiveSyncJobs()) loadAssets();
          }, 2500);
        }
      } else {
        stopPoll();
      }
    }

    // ---------------------------------------------------------------- Data loading
    function loadDriveStatus() {
      if (T.isStub) {
        return T.api('/api/assets').then(function (d) {
          state.driveStatus = d.drive_status || {};
          renderDriveBanner();
        });
      }
      return T.api('/api/drive/status').then(function (d) {
        state.driveStatus = d || {};
        renderDriveBanner();
        syncPollLoop();
      }, function (e) {
        state.driveStatus = { status: 'error', error: e.message || String(e) };
        renderDriveBanner();
      });
    }

    function loadAssets() {
      var qs = state.selectedTaskId ? ('?task_id=' + encodeURIComponent(state.selectedTaskId)) : '';
      return T.api('/api/assets' + qs).then(function (d) {
        d = d || {};
        if (Array.isArray(d.tasks)) state.tasks = d.tasks;
        state.assets = Array.isArray(d.assets) ? d.assets : [];
        state.jobs = Array.isArray(d.jobs) ? d.jobs : [];
        state.precheck = d.precheck || null;
        state.taskOutputs = Array.isArray(d.task_outputs) ? d.task_outputs : (Array.isArray(d.deliveries) ? d.deliveries : []);
        renderTaskSelect();
        renderAssetsCols();
        renderPrecheck();
        renderJobs();
        renderDeliveries();
        syncPollLoop();
      }, function (e) {
        showErr('Failed to load assets and cloud storage library: ' + (e.message || String(e)));
      });
    }

    function ensureTasksFallback() {
      if (state.tasks.length || T.isStub) return;
      T.api('/api/tasks').then(function (d) {
        var list = Array.isArray(d) ? d : (d && Array.isArray(d.tasks) ? d.tasks : []);
        if (list.length && !state.tasks.length) {
          state.tasks = list;
          renderTaskSelect();
        }
      }, function () {});
    }

    function loadStudioData() {
      if (T.isStub) {
        renderSubjectsShelf();
        return Promise.resolve();
      }
      var qs = state.selectedTaskId ? ('?task_id=' + encodeURIComponent(state.selectedTaskId)) : '';
      return Promise.all([
        T.api('/api/studio/subjects').then(function (d) {
          state.studioSubjects = (d && Array.isArray(d.subjects)) ? d.subjects : [];
        }, function () {}),
        T.api('/api/studio/assets' + qs).then(function (d) {
          state.studioAssets = (d && Array.isArray(d.assets)) ? d.assets : [];
          if (d && Array.isArray(d.subjects) && d.subjects.length) state.studioSubjects = d.subjects;
        }, function () {})
      ]).then(function () {
        renderSubjectsShelf();
        renderAssetsCols();
      });
    }

    function renderSubjectsShelf() {
      var box = $('#as-subject-list');
      var pill = $('#as-subj-count-pill');
      if (!box) return;
      var subs = state.studioSubjects || [];
      var hasNova = subs.some(function (s) { return s && (s.short_name === 'Nova' || s.at_tag === '@Nova'); });
      var seedBtn = $('#as-btn-seed-demo');
      if (seedBtn) {
        seedBtn.textContent = hasNova ? 'Verify @Nova Anchors' : 'Seed @Nova Subject';
      }
      if (pill) pill.textContent = subs.length ? (subs.length + ' subject' + (subs.length === 1 ? '' : 's')) : 'No subjects yet';
      if (!subs.length) {
        box.innerHTML = '<span class="small sub">No global subjects yet. Click "Seed @Nova Subject" above to create the front-face + full-body + voice starter pack, or open the Studio Drawer to generate images.</span>';
        return;
      }
      box.innerHTML = subs.map(function (s) {
        var anchs = Array.isArray(s.anchor_assets) ? s.anchor_assets : [];
        var avatars = anchs.slice(0, 2).map(function (a, i) {
          var u = (global.FGStudio && global.FGStudio.assetThumbUrl(a)) || a.thumb_url || '';
          return '<span class="sd-subject-avatar">' + (u ? '<img src="' + esc(u) + '" alt="">' : esc(i === 0 ? 'F' : 'B')) + '</span>';
        }).join('') || '<span class="sd-subject-avatar">S</span>';
        var tag = s.at_tag || ('@' + (s.short_name || 'Subject'));
        return '<button type="button" class="sd-subject-card" data-as-open-subject="' + esc(s.subject_id) + '">' +
          '<div class="sd-subject-avatars">' + avatars + '</div>' +
          '<div class="col g4">' +
            '<div class="wrap g6"><span class="strong">' + esc(tag) + '</span>' +
              ((s.default_voice_asset_id || s.default_voice_asset) ? '<span class="tag bg-white">Voice</span>' : '') +
            '</div>' +
            '<span class="small sub">Open in Studio Drawer with face + full-body anchors</span>' +
          '</div>' +
        '</button>';
      }).join('');
    }

    function refreshAll() {
      return Promise.all([loadDriveStatus(), loadAssets(), loadStudioData()]).then(function () {
        ensureTasksFallback();
      });
    }

    // ---------------------------------------------------------------- Task filter select
    function renderTaskSelect() {
      var sel = $('#as-task-select');
      if (!sel) return;
      var cur = state.selectedTaskId || '';
      var opts = ['<option value="">All Tasks</option>'].concat((state.tasks || []).map(function (t) {
        var tid = String(t.id || t.task_id || '');
        var title = t.title || ('Task #' + tid);
        return '<option value="' + esc(tid) + '">' + esc(title) + '</option>';
      }));
      sel.innerHTML = opts.join('');
      sel.value = cur;
      if (sel.value !== cur) {
        sel.value = '';
        state.selectedTaskId = '';
      }
      populateTaskOptions('#as-up-task', cur);
      populateTaskOptions('#as-br-task', cur);
    }

    function populateTaskOptions(selId, preferredId) {
      var el = $(selId);
      if (!el) return;
      var list = state.tasks || [];
      if (!list.length) {
        el.innerHTML = '<option value="">No tasks available (create a task first)</option>';
        return;
      }
      el.innerHTML = list.map(function (t) {
        var tid = String(t.id || t.task_id || '');
        return '<option value="' + esc(tid) + '">' + esc(t.title || ('Task #' + tid)) + '</option>';
      }).join('');
      if (preferredId) el.value = preferredId;
      if (!el.value && list[0]) el.value = String(list[0].id || list[0].task_id || '');
    }

    function findTaskById(taskId) {
      var list = state.tasks || [];
      for (var i = 0; i < list.length; i++) {
        if (String(list[i].id || list[i].task_id) === String(taskId)) return list[i];
      }
      return null;
    }

    // ---------------------------------------------------------------- Sync folder warning & Cloud Drive banner
    function renderDriveBanner() {
      var ds = state.driveStatus || {};
      var warnBox = $('#as-sync-warn');
      var sw = ds.data_dir_sync_warning || {};
      if (warnBox) {
        if (sw.warn) {
          T.setText('#as-sync-warn-title', 'Warning: data/ directory is inside a cloud-synced folder (' + (sw.provider || 'Cloud Sync') + '). Do not store data/ in synced drives!');
          T.setText('#as-sync-warn-detail', sw.message || 'Cloud sync tools like OneDrive can corrupt SQLite locks and accidentally upload local credentials. Move data/ to a local non-synced folder.');
          warnBox.hidden = false;
        } else {
          warnBox.hidden = true;
        }
      }

      var pill = $('#as-drive-pill');
      var acts = $('#as-drive-actions');
      var body = $('#as-drive-body');
      var card = $('#as-drive-banner');
      if (!pill || !acts || !body || !card) return;

      var st = String(ds.status || '').toLowerCase();
      var sb = ds.sandbox || {};
      var readNote = sb.read_scope_note || ('Read: ' + (sb.readable_root_name || 'Workspace Root'));
      var writeNote = sb.write_scope_note || ('Write: ' + (sb.writable_root_name || 'VideoProjects'));
      var scopeHtml = '<span class="small">Sandbox Scope: <b>' + esc(readNote) + '</b>, <b>' + esc(writeNote) + '</b> (cloud delete and move are disabled).</span>';

      if (st === 'error') {
        card.className = 'card col g10 bg-red-soft';
        pill.className = 'pill bg-red';
        pill.textContent = 'Status Check Failed';
        acts.innerHTML = '<button type="button" class="btn btn-sm" id="as-drive-refresh-btn">Recheck</button>';
        body.innerHTML = '<span class="mono">' + esc(ds.error || 'Unable to fetch /api/drive/status') + '</span>';
      } else if (st === 'missing_client_secret') {
        card.className = 'card col g10 bg-pink-soft';
        pill.className = 'pill bg-red';
        pill.textContent = 'Missing OAuth Client Secret';
        acts.innerHTML = '<button type="button" class="btn btn-sm" id="as-drive-refresh-btn">File Placed, Recheck</button>';
        body.innerHTML =
          '<span class="strong"><code>data/drive_client_secret.json</code> was not found. Complete these 3 steps in Google Cloud Console:</span>' +
          '<ol class="assets-gcp-steps">' +
            '<li>Open Google Cloud Console, select or create a project, and enable the <b>Google Drive API</b> under APIs &amp; Services.</li>' +
            '<li>Configure the OAuth consent screen as External and click Publish App (In production) to avoid 7-day token expiry, then create an <b>OAuth Client ID</b> of type <b>Desktop app</b>.</li>' +
            '<li>Download the JSON credential file, rename it to <code>drive_client_secret.json</code> inside the panel <code>data/</code> directory, and click Recheck above.</li>' +
          '</ol>' +
          scopeHtml;
      } else if (st === 'authorizing' || ds.authorizing) {
        card.className = 'card col g10 bg-yellow-soft';
        pill.className = 'pill bg-yellow';
        pill.textContent = 'Waiting for Browser Auth...';
        acts.innerHTML = '<button type="button" class="btn btn-sm" id="as-drive-refresh-btn"><span class="spin" aria-hidden="true"></span>Refresh Now</button>';
        body.innerHTML =
          '<span class="strong">A browser window has been opened for Google OAuth sign-in. Complete authorization in your browser (this page polls automatically).</span>' +
          scopeHtml;
      } else if (st === 'connected' || ds.connected) {
        card.className = 'card col g10 bg-green-soft';
        pill.className = 'pill bg-green';
        pill.textContent = 'Google Drive Connected';
        acts.innerHTML =
          '<button type="button" class="btn btn-sm bg-white" id="as-drive-refresh-btn">Refresh Status</button>' +
          '<button type="button" class="btn btn-sm bg-red" id="as-drive-disconnect-btn">Disconnect Drive</button>';
        var jobHint = [];
        if (Number(ds.active_jobs_count || 0) > 0) jobHint.push(ds.active_jobs_count + ' active job(s)');
        if (Number(ds.paused_jobs_count || 0) > 0) jobHint.push(ds.paused_jobs_count + ' paused job(s)');
        body.innerHTML =
          '<div class="wrap g8">' + scopeHtml +
          (jobHint.length ? '<span class="pill bg-yellow">' + esc(jobHint.join(' · ')) + '</span>' : '') +
          '</div>';
      } else {
        // unauthorized or reauth_required
        var needReauth = st === 'reauth_required' || !!ds.reauth_required;
        card.className = 'card col g10 bg-yellow-soft';
        pill.className = 'pill ' + (needReauth ? 'bg-red' : 'bg-yellow');
        pill.textContent = needReauth ? 'Authorization Expired' : 'Google Drive Not Connected';
        acts.innerHTML =
          '<button type="button" class="btn bg-green" id="as-drive-auth-btn">Connect Google Drive</button>' +
          '<button type="button" class="btn btn-sm" id="as-drive-refresh-btn">Refresh Status</button>';
        body.innerHTML =
          (needReauth ? '<span class="strong">Your previous Google Drive token expired or was revoked. Click "Connect Google Drive" to re-authorize.</span>' : '<span>Google Drive is not connected yet. Authorize once to browse/import assets and upload verified deliveries.</span>') +
          (ds.last_auth_error ? '<span class="mono flat bg-red-soft">Last auth error: ' + esc(ds.last_auth_error) + '</span>' : '') +
          scopeHtml;
      }
    }

    // ---------------------------------------------------------------- Three-column asset library
    function formatAssetSpec(a) {
      var cat = String(a.category || '').toLowerCase();
      var meta = a.media_meta || {};
      if (cat === 'voice') {
        var parts = [];
        if (meta.duration_sec !== undefined && meta.duration_sec !== null) parts.push(Number(meta.duration_sec).toFixed(1) + 's');
        if (meta.sample_rate) parts.push(meta.sample_rate + 'Hz');
        if (meta.channels) parts.push(Number(meta.channels) === 2 ? 'Stereo' : (Number(meta.channels) === 1 ? 'Mono' : meta.channels + 'ch'));
        if (meta.codec || meta.format) parts.push(String(meta.codec || meta.format));
        if (!parts.length && a.file_bytes) parts.push(fmtBytes(a.file_bytes));
        return parts.join(' · ') || 'Voice WAV';
      }
      var imgParts = [];
      if (meta.width && meta.height) {
        imgParts.push(meta.width + '×' + meta.height);
        var ratio = meta.width / Math.max(meta.height, 1);
        var is916 = meta.is_9x16 !== undefined ? !!meta.is_9x16 : (Math.abs(ratio - 9 / 16) <= 0.02);
        imgParts.push(is916 ? '9:16 Vertical' : ('Non-9:16 (~' + ratio.toFixed(2) + ')'));
      } else if (a.file_bytes) {
        imgParts.push(fmtBytes(a.file_bytes));
      }
      var hint = a.manual_check_hint || 'Verify visually: no collage or stray text';
      imgParts.push(hint);
      return imgParts.join(' · ');
    }

    function renderAssetCardHTML(a, groupVersions) {
      var cat = String(a.category || 'portrait').toLowerCase();
      var badgeTxt = cat === 'portrait' ? 'P' : (cat === 'scene' ? 'S' : (cat === 'voice' ? 'V' : 'R'));
      var badgeBg = cat === 'voice' ? 'bg-yellow' : '';
      var thumbCls = 'asset-thumb' + (badgeBg ? (' ' + badgeBg) : '') + (cat === 'voice' ? ' is-voice' : (cat === 'raw_original' ? ' is-raw' : ''));
      var rawThumb = a.thumb_url || a.file_url || ((a.asset_id && !T.isStub && cat !== 'voice') ? ('/api/studio/assets/' + encodeURIComponent(a.asset_id) + '/file') : '');
      var thumbUrl = rawThumb && isSafeLocalUrl(rawThumb) ? rawThumb : '';
      var thumbHTML;
      if ((cat === 'portrait' || cat === 'scene' || cat === 'raw_original') && thumbUrl) {
        thumbHTML = '<div class="' + thumbCls + '">' +
          '<img src="' + esc(thumbUrl) + '" alt="' + esc(a.filename || '') + '" loading="lazy" data-thumb-fallback="' + esc(badgeTxt) + '">' +
        '</div>';
      } else {
        thumbHTML = '<div class="' + thumbCls + '">' + esc(badgeTxt) + '</div>';
      }

      var specB = specBadgeMeta(a);
      var syncB = syncBadgeMeta(a.sync_status, a.checksum_algo);
      var issues = Array.isArray(a.spec_issues) ? a.spec_issues : [];
      var issuesHTML = issues.length
        ? '<ul class="asset-issues-list">' + issues.map(function (it) { return '<li>' + esc(it) + '</li>'; }).join('') + '</ul>'
        : '';

      var syncSt = String(a.sync_status || 'local_only').toLowerCase();
      var hasVerifiedUrl = isSafeDriveUrl(a.drive_web_url) && (syncSt === 'verified' || syncSt === 'synced');
      var actionHTML = '';
      if (hasVerifiedUrl) {
        actionHTML =
          '<button type="button" class="btn btn-sm" data-copy-url="' + esc(a.drive_web_url) + '">Copy Link</button>' +
          '<a class="btn btn-sm" href="' + esc(a.drive_web_url) + '" target="_blank" rel="noopener noreferrer">Open Drive</a>';
      } else if (syncSt === 'unverified' || syncSt === 'mismatch') {
        actionHTML =
          '<button type="button" class="btn btn-sm bg-yellow" data-upload-asset="' + esc(a.asset_id) + '" data-task-id="' + esc(a.task_id) + '">Re-upload</button>' +
          '<span class="small sub">Unverified — link blocked</span>';
      } else if (syncSt === 'uploading' || syncSt === 'queued' || syncSt === 'pending' || syncSt === 'verifying') {
        actionHTML = '<span class="small sub">Syncing to Drive...</span>';
      } else {
        actionHTML = '<button type="button" class="btn btn-sm bg-yellow" data-upload-asset="' + esc(a.asset_id) + '" data-task-id="' + esc(a.task_id) + '">Upload to Drive</button>';
      }

      var studioBtns = '';
      if (cat === 'portrait' || cat === 'scene' || cat === 'raw_original') {
        studioBtns =
          '<button type="button" class="btn btn-sm bg-white" data-as-star="' + esc(a.asset_id) + '">' + (a.is_starred ? '★ Final' : '★ Mark Final') + '</button>' +
          '<button type="button" class="btn btn-sm bg-pink-soft" data-as-edit-studio="' + esc(a.asset_id) + '">Edit / Split</button>';
      }

      var verFoldHTML = (groupVersions && groupVersions.length > 1 && global.FGStudio)
        ? global.FGStudio.renderVersionFoldHTML(groupVersions, a.asset_id, 'data-as-ver-id')
        : '';

      var taskTitle = a.task_title || (findTaskById(a.task_id) && findTaskById(a.task_id).title) || (a.task_id === 'studio_workspace' ? 'Studio Workspace' : (a.task_id ? ('Task #' + a.task_id) : ''));
      return '<article class="asset-card-item">' +
        thumbHTML +
        '<div class="asset-meta">' +
          '<div class="wrap between g8">' +
            '<div class="wrap g8">' +
              '<span class="asset-name">' + esc(a.short_alias || a.role_key || a.filename || 'Untitled Asset') + (a.is_starred ? ' ★' : '') + '</span>' +
              ((a.short_alias || a.role_key) && a.filename ? '<span class="tag">' + esc(a.filename) + '</span>' : '') +
            '</div>' +
            verFoldHTML +
          '</div>' +
          '<span class="asset-spec-line">' + esc(formatAssetSpec(a)) + '</span>' +
          (taskTitle ? '<span class="small sub">Task: ' + esc(taskTitle) + '</span>' : '') +
          issuesHTML +
          '<div class="wrap g6">' +
            '<span class="tag ' + specB.cls + '">' + esc(specB.text) + '</span>' +
            '<span class="tag ' + syncB.cls + '">' + esc(syncB.text) + '</span>' +
            studioBtns +
            actionHTML +
          '</div>' +
        '</div>' +
      '</article>';
    }

    function foldBucketByVersion(items) {
      var groups = {};
      var order = [];
      items.forEach(function (a) {
        var gid = a.version_group_id || ('single_' + (a.asset_id || a.filename));
        if (!groups[gid]) { groups[gid] = []; order.push(gid); }
        groups[gid].push(a);
      });
      return order.map(function (gid) {
        var vers = groups[gid].slice().sort(function (x, y) { return Number(x.version_num || 1) - Number(y.version_num || 1); });
        var pickedId = state.activeVerByGroup[gid];
        var cur = null;
        if (pickedId) {
          for (var i = 0; i < vers.length; i++) {
            if (String(vers[i].asset_id) === String(pickedId)) { cur = vers[i]; break; }
          }
        }
        if (!cur) {
          for (var j = 0; j < vers.length; j++) {
            if (vers[j].is_starred) { cur = vers[j]; break; }
          }
        }
        if (!cur) cur = vers[vers.length - 1];
        return renderAssetCardHTML(cur, vers);
      });
    }

    function renderAssetsCols() {
      var merged = [];
      var seenAid = {};
      (state.assets || []).concat(state.studioAssets || []).forEach(function (a) {
        if (!a) return;
        var k = a.asset_id || (a.task_id + ':' + a.filename);
        if (seenAid[k]) return;
        if (state.selectedTaskId && a.task_id && String(a.task_id) !== String(state.selectedTaskId) && a.task_id !== 'studio_workspace') {
          return;
        }
        seenAid[k] = true;
        merged.push(a);
      });
      var buckets = { portrait: [], scene: [], voice: [], raw_original: [] };
      merged.forEach(function (a) {
        var c = String((a && a.category) || 'portrait').toLowerCase();
        if (c === 'portrait' || c === 'scene' || c === 'voice' || c === 'raw_original') {
          buckets[c].push(a);
        }
      });

      T.setText('#as-cnt-portrait', buckets.portrait.length + ' items');
      T.setText('#as-cnt-scene', buckets.scene.length + ' items');
      T.setText('#as-cnt-voice', buckets.voice.length + ' clips');

      var portraitCards = foldBucketByVersion(buckets.portrait);
      var sceneCards = foldBucketByVersion(buckets.scene);

      T.setHTML('#as-list-portrait', portraitCards.length
        ? portraitCards.join('')
        : '<div class="empty">No portraits yet. Use "Image Gen / Face-Lock Edit", "Upload Asset", or "Import from Drive" above.</div>');
      T.setHTML('#as-list-scene', sceneCards.length
        ? sceneCards.join('')
        : '<div class="empty">No scenes yet. Use "Image Gen / Face-Lock Edit", "Upload Asset", or "Import from Drive" above.</div>');
      T.setHTML('#as-list-voice', buckets.voice.length
        ? buckets.voice.map(function (v) { return renderAssetCardHTML(v, null); }).join('')
        : '<div class="empty">No voice samples yet. Recommended: 2.5–4.0s, 32000Hz stereo WAV.</div>');

      var rawSec = $('#as-raw-section');
      if (rawSec) {
        if (buckets.raw_original.length) {
          T.setText('#as-cnt-raw', buckets.raw_original.length + ' items');
          T.setHTML('#as-list-raw', foldBucketByVersion(buckets.raw_original).join(''));
          rawSec.hidden = false;
        } else {
          rawSec.hidden = true;
        }
      }

      // Safely fall back to text badge if thumbnail fails to load
      document.querySelectorAll('img[data-thumb-fallback]').forEach(function (img) {
        img.addEventListener('error', function () {
          var parent = img.parentNode;
          if (parent) parent.textContent = img.getAttribute('data-thumb-fallback') || 'Img';
        }, { once: true });
      });
    }

    // ---------------------------------------------------------------- First-frame precheck (0 CCU)
    function renderPrecheck() {
      var p = state.precheck;
      var warnPill = $('#as-precheck-warn-pill');
      var untPill = $('#as-precheck-untouched-pill');
      var body = $('#as-precheck-body');
      var imgBtn = $('#as-precheck-img-btn');
      var imgEl = $('#as-precheck-img');
      var imgEmpty = $('#as-precheck-img-empty');
      var upBtn = $('#as-btn-precheck-upload');

      if (!p || !p.has_report) {
        if (warnPill) { warnPill.className = 'pill bg-white'; warnPill.textContent = 'Not Run'; }
        if (untPill) untPill.hidden = true;
        if (body) body.innerHTML = '<span class="sub">Select a specific task and click "Run Precheck" above to inspect resolution, 9:16 ratio, and contrast at 0 CCU and build a 270×480 mobile contact sheet.</span>';
        if (imgBtn) imgBtn.hidden = true;
        if (imgEmpty) imgEmpty.hidden = false;
        if (upBtn) upBtn.disabled = true;
        return;
      }

      var wCount = Number(p.warning_count || (Array.isArray(p.warnings) ? p.warnings.length : 0));
      if (warnPill) {
        warnPill.className = 'pill ' + (wCount > 0 ? 'bg-red' : 'bg-green-soft');
        warnPill.textContent = wCount > 0 ? (wCount + ' warning(s)') : '0 warnings (Passed)';
      }
      if (untPill) {
        untPill.hidden = false;
        if (p.source_assets_untouched === false) {
          untPill.className = 'pill bg-red';
          untPill.textContent = 'Source hash changed!';
        } else {
          untPill.className = 'pill bg-green-soft';
          untPill.textContent = 'Source untouched (before == after)';
        }
      }

      var warns = Array.isArray(p.warnings) ? p.warnings : [];
      var html = '';
      if (p.checked_at) {
        html += '<span class="small sub">Last precheck: ' + esc(T.fullTime(p.checked_at)) +
          (p.checked_image_count !== undefined ? (' · ' + esc(p.checked_image_count) + ' image(s) inspected') : '') + '</span>';
      }
      if (warns.length) {
        html += '<ol class="precheck-warnings">' + warns.map(function (w) {
          return '<li>' + esc(typeof w === 'string' ? w : (w.message || JSON.stringify(w))) + '</li>';
        }).join('') + '</ol>';
      } else {
        html += '<span class="strong">All first-frame images passed with 0 warnings. Still inspect the mobile contact sheet visually to ensure no collage seams or stray text.</span>';
      }
      if (body) body.innerHTML = html;

      var targetTaskId = p.task_id || state.selectedTaskId;
      if (upBtn) {
        upBtn.disabled = !targetTaskId;
        upBtn.setAttribute('data-precheck-task-id', targetTaskId || '');
      }

      var rawImgUrl = p.image_url || (targetTaskId && !T.isStub ? ('/api/assets/precheck-image/' + encodeURIComponent(targetTaskId)) : '');
      if (rawImgUrl && isSafeLocalUrl(rawImgUrl) && imgEl && imgBtn && imgEmpty) {
        var sep = rawImgUrl.indexOf('?') >= 0 ? '&' : '?';
        var fullSrc = rawImgUrl + sep + 't=' + encodeURIComponent(String(state.precheckBust));
        imgEl.onload = function () {
          imgBtn.hidden = false;
          imgEmpty.hidden = true;
        };
        imgEl.onerror = function () {
          imgBtn.hidden = true;
          imgEmpty.hidden = false;
        };
        imgEl.src = fullSrc;
      } else {
        if (imgBtn) imgBtn.hidden = true;
        if (imgEmpty) imgEmpty.hidden = false;
      }
    }

    // ---------------------------------------------------------------- Cloud upload queue (sanitized)
    function renderJobs() {
      var sec = $('#as-jobs-section');
      var listEl = $('#as-jobs-list');
      if (!sec || !listEl) return;
      var activeJobs = (state.jobs || []).filter(function (j) {
        var st = String((j && j.status) || '').toLowerCase();
        return st === 'pending' || st === 'queued' || st === 'running' || st === 'paused' || st === 'verifying' || st === 'failed';
      });
      if (!activeJobs.length) {
        sec.hidden = true;
        return;
      }
      sec.hidden = false;
      listEl.innerHTML = activeJobs.map(function (j) {
        var b = syncBadgeMeta(j.status, j.checksum_algo);
        var tot = Number(j.total_bytes || 0);
        var up = Number(j.uploaded_bytes || 0);
        var pct = tot > 0 ? Math.min(100, Math.round(up / tot * 100)) : 0;
        var stLower = String(j.status || '').toLowerCase();
        var canResume = stLower === 'paused' || stLower === 'pending' || stLower === 'queued' || stLower === 'failed';
        return '<div class="flat item">' +
          '<div class="col grow g4">' +
            '<div class="wrap g8">' +
              '<span class="strong">' + esc(j.target_filename || j.asset_id || j.job_id) + '</span>' +
              '<span class="tag ' + b.cls + '">' + esc(b.text) + '</span>' +
              (j.target_subfolder_path ? '<span class="small sub">' + esc(j.target_subfolder_path) + '</span>' : '') +
            '</div>' +
            '<span class="small sub">' + esc(fmtBytes(up)) + ' / ' + esc(fmtBytes(tot)) + ' (' + pct + '%)' +
              (j.error_message ? (' · ' + esc(j.error_message)) : '') + '</span>' +
          '</div>' +
          (canResume ? '<button type="button" class="btn btn-sm bg-yellow" data-resume-job="' + esc(j.job_id) + '">Resume</button>' : '') +
        '</div>';
      }).join('');
    }

    // ---------------------------------------------------------------- Delivery library table
    function renderDeliveries() {
      var tb = $('#as-deliveries-table tbody');
      var subEl = $('#as-deliveries-subtitle');
      if (!tb) return;

      var rows = state.taskOutputs || [];
      if (subEl) {
        var activeRow = null;
        if (state.selectedTaskId) {
          for (var i = 0; i < rows.length; i++) {
            if (String(rows[i].task_id) === String(state.selectedTaskId)) { activeRow = rows[i]; break; }
          }
        }
        if (activeRow && activeRow.drive_folder_display) {
          var disp = String(activeRow.drive_folder_display);
          if (disp.indexOf('Workspace') !== 0) disp = 'Workspace / VideoProjects / ' + disp;
          subEl.textContent = 'Cloud Folder: ' + disp + ' · Verified per file before backfilling links';
        } else if (state.selectedTaskId && findTaskById(state.selectedTaskId)) {
          var tk = findTaskById(state.selectedTaskId);
          var yr = tk.drive_folder_year || '<Year>';
          var fn = tk.drive_folder_name || '<YYYY-MM-DD_ProjectName>';
          subEl.textContent = 'Cloud Folder: Workspace / VideoProjects / ' + yr + ' / ' + fn + ' · Verified per file before backfilling links';
        } else {
          subEl.textContent = 'Cloud Folder: Workspace / VideoProjects / <Year> / <YYYY-MM-DD_ProjectName> · Verified per file before backfilling links';
        }
      }

      if (!rows.length) {
        tb.innerHTML = '<tr><td colspan="5" class="sub" data-label="">No delivery outputs yet</td></tr>';
        return;
      }

      tb.innerHTML = rows.map(function (r) {
        var stInfo = TASK_STATUS_LABEL[r.status] || { text: r.status || 'Unknown', cls: 'bg-white' };
        var sum = r.sync_summary || {};
        var totalFiles = Number(sum.total_files || 0);
        var syncedFiles = Number(sum.synced_files || 0);
        var pausedFiles = Number(sum.paused_files || 0);
        var unverifiedFiles = Number(sum.unverified_files || 0);
        var sumSt = String(sum.status || 'local_only').toLowerCase();

        var cloudBadge;
        if (sumSt === 'mismatch') {
          cloudBadge = '<span class="tag bg-red">Checksum Mismatch</span>';
        } else if (sum.has_unverified || unverifiedFiles > 0 || sumSt === 'unverified') {
          cloudBadge = '<span class="tag bg-pink">Unverified (' + esc(unverifiedFiles || 1) + ')</span>';
        } else if (sumSt === 'empty' || totalFiles === 0) {
          cloudBadge = '<span class="tag bg-white">No Outputs</span>';
        } else if (sumSt === 'verified' || sumSt === 'synced' || (totalFiles > 0 && syncedFiles >= totalFiles)) {
          cloudBadge = '<span class="tag bg-green-soft">Synced · Verified</span>';
        } else if (totalFiles > 0 && syncedFiles > 0 && syncedFiles < totalFiles) {
          cloudBadge = '<span class="tag bg-yellow">Partial ' + esc(syncedFiles) + '/' + esc(totalFiles) + '</span>';
        } else if (pausedFiles > 0 || sumSt === 'paused') {
          cloudBadge = '<span class="tag bg-pink-soft">Paused</span>';
        } else if (sumSt === 'uploading' || sumSt === 'queued' || sumSt === 'pending' || sumSt === 'verifying') {
          cloudBadge = '<span class="tag bg-yellow">' + esc(syncBadgeMeta(sumSt).text) + '</span>';
        } else {
          cloudBadge = '<span class="tag bg-white">Local Only</span>';
        }

        var rawCnt = r.shot_raw_count !== undefined ? r.shot_raw_count : (r.raw_count || 0);
        var delCnt = r.delivery_9x16_count !== undefined ? r.delivery_9x16_count : (r.delivery_count || 0);
        var preCnt = r.preview_count !== undefined ? r.preview_count : 0;

        var btns = [];
        var hasUnsynced = totalFiles === 0 || syncedFiles < totalFiles;
        if (hasUnsynced && (rawCnt > 0 || delCnt > 0 || preCnt > 0 || totalFiles > 0)) {
          btns.push('<button type="button" class="btn btn-sm bg-yellow" data-upload-two="' + esc(r.task_id) + '">Upload First 2</button>');
        }
        if (pausedFiles > 0 || sumSt === 'paused' || sumSt === 'partial' || sumSt === 'queued' || sumSt === 'pending') {
          btns.push('<button type="button" class="btn btn-sm bg-yellow" data-resume-task="' + esc(r.task_id) + '">Resume</button>');
        }

        var validDriveUrl = isSafeDriveUrl(r.drive_web_url);
        var unverifiedBlocked = !!sum.has_unverified || unverifiedFiles > 0 || sum.can_open_drive === false;
        if (validDriveUrl && !unverifiedBlocked) {
          btns.push('<button type="button" class="btn btn-sm" data-copy-url="' + esc(r.drive_web_url) + '">Copy Link</button>');
          btns.push('<a class="btn btn-sm" href="' + esc(r.drive_web_url) + '" target="_blank" rel="noopener noreferrer">Open Drive</a>');
        } else if (validDriveUrl && unverifiedBlocked) {
          btns.push('<button type="button" class="btn btn-sm" disabled title="Unverified or mismatched files detected — Drive link blocked">Copy Link</button>');
          btns.push('<button type="button" class="btn btn-sm" disabled title="Unverified or mismatched files detected — Drive link blocked">Open Drive</button>');
        }

        var folderLine = r.drive_folder_display
          ? '<div class="small sub path-text">' + esc(r.drive_folder_display) + '</div>'
          : '';

        return '<tr>' +
          '<td data-label="Task"><span class="cv"><span class="strong">' + esc(r.title || ('Task #' + r.task_id)) + '</span>' + folderLine + '</span></td>' +
          '<td data-label="Status"><span class="cv"><span class="pill ' + stInfo.cls + '">' + esc(stInfo.text) + '</span></span></td>' +
          '<td data-label="Raw / Delivery / Preview" class="num"><span class="cv">' + esc(rawCnt) + ' / ' + esc(delCnt) + ' / ' + esc(preCnt) + '</span></td>' +
          '<td data-label="Cloud Storage"><span class="cv">' + cloudBadge + '</span></td>' +
          '<td data-label="Actions" class="r"><div class="cv wrap g8 assets-row-acts">' + (btns.length ? btns.join('') : '<span class="small sub">No deliverables ready</span>') + '</div></td>' +
        '</tr>';
      }).join('');
    }

    // ---------------------------------------------------------------- Unified Drive upload delegate (FG.drive)
    function performDriveUpload(payload, triggerBtn) {
      return DRV.upload(payload, {
        button: triggerBtn,
        taskId: state.selectedTaskId,
        onInfo: showInfo,
        onError: showErr,
        onRefresh: refreshAll
      });
    }

    // ---------------------------------------------------------------- Cloud Drive browser dialog
    function loadBrowseFolder(folderId) {
      var listEl = $('#as-br-list');
      var errEl = $('#as-br-err');
      if (errEl) errEl.hidden = true;
      if (listEl) listEl.innerHTML = '<div class="empty">Loading cloud folder...</div>';

      var req = T.isStub
        ? T.api('/api/assets').then(function (d) { return d.browse_root; })
        : T.api('/api/drive/browse' + (folderId ? ('?folder_id=' + encodeURIComponent(folderId)) : ''));

      return req.then(function (res) {
        res = res || {};
        state.browse.currentFolderId = (res.current_folder && res.current_folder.id) || folderId || '';
        state.browse.parentId = res.parent_id || null;
        state.browse.breadcrumbs = Array.isArray(res.breadcrumbs) ? res.breadcrumbs : [];
        state.browse.items = Array.isArray(res.items) ? res.items : [];
        state.browse.selectedIds = {};
        renderBrowseList();
      }, function (e) {
        if (errEl) {
          errEl.textContent = 'Failed to list cloud folder: ' + (e.message || String(e));
          errEl.hidden = false;
        }
        if (listEl) listEl.innerHTML = '<div class="empty">Could not read folder. Check your Google Drive connection.</div>';
      });
    }

    function renderBrowseList() {
      var listEl = $('#as-br-list');
      var pathEl = $('#as-br-path');
      var upBtn = $('#as-br-up');
      var impBtn = $('#as-br-import');
      if (!listEl) return;

      var crumbs = state.browse.breadcrumbs || [];
      if (pathEl) {
        if (crumbs.length) {
          pathEl.innerHTML = crumbs.map(function (c, idx) {
            var sep = idx > 0 ? ' / ' : '';
            if (idx === crumbs.length - 1) return sep + '<span>' + esc(c.name || c.id) + '</span>';
            return sep + '<button type="button" class="btn btn-sm" data-br-enter="' + esc(c.id || '') + '">' + esc(c.name || c.id) + '</button>';
          }).join('');
        } else {
          pathEl.textContent = 'Workspace Root';
        }
      }
      if (upBtn) {
        upBtn.disabled = !state.browse.parentId;
      }

      var items = state.browse.items || [];
      if (!items.length) {
        listEl.innerHTML = '<div class="empty">No subfolders or files in this directory</div>';
        if (impBtn) impBtn.disabled = true;
        return;
      }

      listEl.innerHTML = items.map(function (it) {
        var isDir = !!it.is_folder || it.mime_type === 'application/vnd.google-apps.folder';
        var isShortcut = !!it.is_shortcut || it.mime_type === 'application/vnd.google-apps.shortcut';
        var isGdoc = !!it.is_google_doc || (!isDir && !isShortcut && /^application\/vnd\.google-apps\./i.test(String(it.mime_type || '')));
        var blocked = isShortcut || isGdoc || it.downloadable === false || it.selectable === false;

        if (isDir) {
          return '<div class="browse-row">' +
            '<div class="browse-row-main">' +
              '<span class="tag bg-yellow">Folder</span>' +
              '<span class="strong path-text">' + esc(it.name) + '</span>' +
            '</div>' +
            '<button type="button" class="btn btn-sm" data-br-enter="' + esc(it.id) + '">Open</button>' +
          '</div>';
        }

        var reasonTag = '';
        if (isShortcut) reasonTag = '<span class="tag bg-red-soft">Shortcuts cannot be imported</span>';
        else if (isGdoc) reasonTag = '<span class="tag bg-white">Google Docs cannot be imported</span>';
        else if (blocked) reasonTag = '<span class="tag bg-red-soft">' + esc(it.blocked_reason || 'Not importable') + '</span>';

        var sizeTxt = it.size ? (' · ' + fmtBytes(it.size)) : '';
        var checkedAttr = state.browse.selectedIds[it.id] ? ' checked' : '';
        return '<label class="browse-row' + (blocked ? ' is-disabled' : '') + '">' +
          '<div class="browse-row-main">' +
            '<input type="checkbox" data-br-pick="' + esc(it.id) + '"' + (blocked ? ' disabled' : '') + checkedAttr + '>' +
            '<div class="col g4 grow">' +
              '<span class="strong path-text">' + esc(it.name) + '</span>' +
              '<span class="small sub">' + esc(it.mime_type || 'File') + esc(sizeTxt) + '</span>' +
            '</div>' +
          '</div>' +
          reasonTag +
        '</label>';
      }).join('');

      updateBrowseImportBtn();
    }

    function updateBrowseImportBtn() {
      var impBtn = $('#as-br-import');
      if (!impBtn) return;
      var cnt = Object.keys(state.browse.selectedIds).filter(function (k) { return !!state.browse.selectedIds[k]; }).length;
      impBtn.disabled = cnt === 0;
      impBtn.textContent = cnt > 0 ? ('Import Selected (' + cnt + ')') : 'Import Selected';
    }

    // ---------------------------------------------------------------- Event bindings
    var taskSel = $('#as-task-select');
    if (taskSel) {
      taskSel.addEventListener('change', function () {
        state.selectedTaskId = taskSel.value || '';
        state.precheckBust = Date.now();
        loadAssets();
      });
    }

    var errClose = $('#as-error-close');
    if (errClose) errClose.addEventListener('click', function () { showErr(''); });
    var infoClose = $('#as-info-close');
    if (infoClose) infoClose.addEventListener('click', function () { showInfo(''); });

    // Dynamic Drive banner actions
    var driveBanner = $('#as-drive-banner');
    if (driveBanner) {
      driveBanner.addEventListener('click', function (ev) {
        var t = ev.target && ev.target.closest ? ev.target.closest('button') : null;
        if (!t) return;
        if (t.id === 'as-drive-refresh-btn') {
          loadDriveStatus();
          return;
        }
        if (t.id === 'as-drive-auth-btn') {
          if (T.isStub) { showInfo('Offline demo mode: simulated Google Drive authorization.'); return; }
          t.disabled = true;
          t.classList.add('busy');
          T.api('/api/drive/auth/start', { method: 'POST', body: {} }).then(function () {
            loadDriveStatus();
          }, function (e) {
            showErr('Failed to start Google Drive authorization: ' + (e.message || String(e)));
          }).then(function () {
            t.disabled = false;
            t.classList.remove('busy');
          });
          return;
        }
        if (t.id === 'as-drive-disconnect-btn') {
          $('#as-dc-err').hidden = true;
          var dcDlg = $('#as-disconnect-dialog');
          if (dcDlg && !dcDlg.open) dcDlg.showModal();
        }
      });
    }

    // Disconnect confirmation dialog
    var dcDlg = $('#as-disconnect-dialog');
    if (dcDlg) {
      $('#as-dc-cancel').addEventListener('click', function () { dcDlg.close(); });
      $('#as-dc-confirm').addEventListener('click', function () {
        var btn = $('#as-dc-confirm');
        var errBox = $('#as-dc-err');
        errBox.hidden = true;
        btn.disabled = true;
        if (T.isStub) {
          btn.disabled = false;
          dcDlg.close();
          showInfo('Offline demo mode: simulated Drive disconnect.');
          return;
        }
        T.api('/api/drive/disconnect', { method: 'POST', body: {} }).then(function (res) {
          btn.disabled = false;
          dcDlg.close();
          showInfo((res && res.message) || 'Disconnected Google Drive and deleted local token.');
          loadDriveStatus();
        }, function (e) {
          btn.disabled = false;
          errBox.textContent = 'Disconnect failed: ' + (e.message || String(e));
          errBox.hidden = false;
        });
      });
    }

    // Toolbar Action 1: Upload local asset dialog
    var upDlg = $('#as-upload-dialog');
    var btnUploadOpen = $('#as-btn-upload');
    if (btnUploadOpen && upDlg) {
      var upCatSel = $('#as-up-cat');
      var upKeepRaw = $('#as-up-keep-raw');
      function syncKeepRawVisibility() {
        if (!upCatSel || !upKeepRaw) return;
        var isRaw = upCatSel.value === 'raw_original';
        upKeepRaw.disabled = isRaw;
        if (isRaw) upKeepRaw.checked = false;
      }
      if (upCatSel) upCatSel.addEventListener('change', syncKeepRawVisibility);

      btnUploadOpen.addEventListener('click', function () {
        populateTaskOptions('#as-up-task', state.selectedTaskId);
        $('#as-up-err').hidden = true;
        $('#as-up-file').value = '';
        syncKeepRawVisibility();
        if (!upDlg.open) upDlg.showModal();
      });
      $('#as-up-cancel').addEventListener('click', function () { upDlg.close(); });
      $('#as-upload-form').addEventListener('submit', function (ev) {
        ev.preventDefault();
        var errBox = $('#as-up-err');
        errBox.hidden = true;
        var tid = $('#as-up-task').value;
        var cat = $('#as-up-cat').value;
        var roleKey = $('#as-up-role').value.trim();
        var fileInput = $('#as-up-file');
        var keepRaw = $('#as-up-keep-raw').checked;
        if (!tid) {
          errBox.textContent = 'Select a target task first (create one in Task Queue if none exist).';
          errBox.hidden = false;
          return;
        }
        if (!fileInput.files || !fileInput.files[0]) {
          errBox.textContent = 'Choose a local file to upload.';
          errBox.hidden = false;
          return;
        }
        var subBtn = $('#as-up-submit');
        subBtn.disabled = true;
        subBtn.classList.add('busy');

        if (T.isStub) {
          subBtn.disabled = false;
          subBtn.classList.remove('busy');
          upDlg.close();
          showInfo('Offline demo mode: simulated upload of "' + fileInput.files[0].name + '".');
          return;
        }

        var fd = new FormData();
        fd.append('task_id', tid);
        fd.append('category', cat);
        if (roleKey) fd.append('role_key', roleKey);
        fd.append('keep_raw_copy', keepRaw ? 'true' : 'false');
        fd.append('file', fileInput.files[0]);

        fetch('/api/assets/upload-local', {
          method: 'POST',
          headers: { 'Accept': 'application/json', 'X-Colab-Panel': '1' },
          body: fd,
          cache: 'no-store'
        }).then(function (r) {
          return r.text().then(function (txt) {
            var parsed = null;
            try { parsed = txt ? JSON.parse(txt) : null; } catch (_) {}
            if (!r.ok || (parsed && parsed.error)) {
              var msg = (parsed && (parsed.error || parsed.detail || parsed.message)) || ('HTTP ' + r.status + ': ' + txt.slice(0, 300));
              if (typeof msg !== 'string') msg = JSON.stringify(msg);
              throw new Error(msg);
            }
            return parsed || {};
          });
        }).then(function () {
          subBtn.disabled = false;
          subBtn.classList.remove('busy');
          upDlg.close();
          showInfo('Asset uploaded, validated, and added to the local library.');
          loadAssets();
        }, function (e) {
          subBtn.disabled = false;
          subBtn.classList.remove('busy');
          errBox.textContent = 'Asset upload failed: ' + (e.message || String(e));
          errBox.hidden = false;
        });
      });
    }

    // Toolbar Action 2: Import from Drive dialog
    var brDlg = $('#as-browse-dialog');
    var btnImportOpen = $('#as-btn-import');
    if (btnImportOpen && brDlg) {
      btnImportOpen.addEventListener('click', function () {
        populateTaskOptions('#as-br-task', state.selectedTaskId);
        if (!brDlg.open) brDlg.showModal();
        loadBrowseFolder('');
      });
      $('#as-br-cancel').addEventListener('click', function () { brDlg.close(); });
      $('#as-br-refresh').addEventListener('click', function () { loadBrowseFolder(state.browse.currentFolderId); });
      $('#as-br-up').addEventListener('click', function () {
        if (state.browse.parentId) loadBrowseFolder(state.browse.parentId);
      });

      brDlg.addEventListener('click', function (ev) {
        var enterBtn = ev.target && ev.target.closest ? ev.target.closest('[data-br-enter]') : null;
        if (enterBtn) {
          loadBrowseFolder(enterBtn.getAttribute('data-br-enter') || '');
        }
      });

      $('#as-br-list').addEventListener('change', function (ev) {
        var chk = ev.target;
        if (chk && chk.hasAttribute('data-br-pick')) {
          var fid = chk.getAttribute('data-br-pick');
          if (chk.checked) state.browse.selectedIds[fid] = true;
          else delete state.browse.selectedIds[fid];
          updateBrowseImportBtn();
        }
      });

      $('#as-br-import').addEventListener('click', function () {
        var errBox = $('#as-br-err');
        errBox.hidden = true;
        var tid = $('#as-br-task').value;
        var cat = $('#as-br-cat').value;
        var fids = Object.keys(state.browse.selectedIds).filter(function (k) { return !!state.browse.selectedIds[k]; });
        if (!tid) {
          errBox.textContent = 'Select a target task first.';
          errBox.hidden = false;
          return;
        }
        if (!fids.length) return;

        var btn = $('#as-br-import');
        btn.disabled = true;
        if (T.isStub) {
          btn.disabled = false;
          brDlg.close();
          showInfo('Offline demo mode: simulated import of ' + fids.length + ' file(s).');
          return;
        }
        var items = fids.map(function (fid) { return { file_id: fid, category: cat }; });
        T.api('/api/drive/import', {
          method: 'POST',
          body: { task_id: tid, items: items }
        }).then(function (res) {
          btn.disabled = false;
          brDlg.close();
          var cnt = (res && res.count !== undefined) ? res.count : fids.length;
          showInfo('Imported ' + cnt + ' file(s) from Google Drive and completed local hash & spec validation.');
          loadAssets();
        }, function (e) {
          btn.disabled = false;
          errBox.textContent = 'Import from Drive failed: ' + (e.message || String(e));
          errBox.hidden = false;
        });
      });
    }

    // Toolbar Action 3: Run first-frame precheck (0 CCU)
    var btnPrecheck = $('#as-btn-precheck');
    if (btnPrecheck) {
      btnPrecheck.addEventListener('click', function () {
        showErr('');
        var tid = state.selectedTaskId;
        if (!tid && state.tasks.length === 1) {
          tid = String(state.tasks[0].id || state.tasks[0].task_id);
        }
        if (!tid) {
          showErr('Select a specific task from the filter dropdown above before running 0-CCU precheck.');
          if (taskSel) taskSel.focus();
          return;
        }
        btnPrecheck.disabled = true;
        btnPrecheck.classList.add('busy');
        if (T.isStub) {
          btnPrecheck.disabled = false;
          btnPrecheck.classList.remove('busy');
          showInfo('Offline demo mode: completed 0-CCU first-frame precheck.');
          return;
        }
        T.api('/api/assets/precheck', {
          method: 'POST',
          body: { task_id: tid }
        }).then(function (res) {
          state.precheckBust = Date.now();
          if (res && res.precheck) {
            state.precheck = res.precheck;
            renderPrecheck();
          }
          showInfo('0-CCU first-frame precheck completed and source zero-mutation verification updated.');
          loadAssets();
        }, function (e) {
          showErr('First-frame precheck failed: ' + (e.message || String(e)));
        }).then(function () {
          btnPrecheck.disabled = false;
          btnPrecheck.classList.remove('busy');
        });
      });
    }

    // Upload precheck report & zoom contact sheet
    var preUpBtn = $('#as-btn-precheck-upload');
    if (preUpBtn) {
      preUpBtn.addEventListener('click', function () {
        var tid = preUpBtn.getAttribute('data-precheck-task-id') || state.selectedTaskId;
        if (!tid) return;
        performDriveUpload({ task_id: tid, scope: 'precheck' }, preUpBtn);
      });
    }

    var preImgBtn = $('#as-precheck-img-btn');
    var zmDlg = $('#as-zoom-dialog');
    if (preImgBtn && zmDlg) {
      preImgBtn.addEventListener('click', function () {
        var src = $('#as-precheck-img').src;
        if (!src) return;
        $('#as-zm-img').src = src;
        if (!zmDlg.open) zmDlg.showModal();
      });
      $('#as-zm-close').addEventListener('click', function () { zmDlg.close(); });
    }

    // Delegated card & table actions (Upload / Upload First 2 / Resume / Copy Link / Version / Star / Studio)
    document.addEventListener('click', function (ev) {
      var target = ev.target && ev.target.closest ? ev.target.closest('button') : null;
      if (!target) return;

      if (target.hasAttribute('data-copy-url')) {
        var url = target.getAttribute('data-copy-url');
        if (isSafeDriveUrl(url)) copyText(url, target);
        return;
      }

      if (target.hasAttribute('data-upload-asset')) {
        var aid = target.getAttribute('data-upload-asset');
        var tid = target.getAttribute('data-task-id') || state.selectedTaskId;
        performDriveUpload({ asset_id: aid, task_id: tid }, target);
        return;
      }

      if (target.hasAttribute('data-upload-two')) {
        var taskId2 = target.getAttribute('data-upload-two');
        performDriveUpload({ task_id: taskId2, scope: 'outputs', limit: 2 }, target);
        return;
      }

      if (target.hasAttribute('data-resume-task')) {
        var taskIdR = target.getAttribute('data-resume-task');
        resumeJobs({ task_id: taskIdR }, target);
        return;
      }

      if (target.hasAttribute('data-resume-job')) {
        var jid = target.getAttribute('data-resume-job');
        resumeJobs({ job_id: jid }, target);
        return;
      }

      if (target.hasAttribute('data-as-ver-id')) {
        var vid = target.getAttribute('data-as-ver-id');
        var allItems = (state.assets || []).concat(state.studioAssets || []);
        for (var vi = 0; vi < allItems.length; vi++) {
          if (String(allItems[vi].asset_id) === String(vid) && allItems[vi].version_group_id) {
            state.activeVerByGroup[allItems[vi].version_group_id] = vid;
            renderAssetsCols();
            break;
          }
        }
        return;
      }

      if (target.hasAttribute('data-as-star') && global.FGStudio) {
        var starAid = target.getAttribute('data-as-star');
        global.FGStudio.starAsset(starAid, true).then(function () {
          showInfo('Marked asset version as ★ Final.');
          refreshAll();
        }, function (e) {
          showErr('Failed to mark final: ' + (e.message || String(e)));
        });
        return;
      }

      if (target.hasAttribute('data-as-edit-studio') && global.FGStudio) {
        var editAid = target.getAttribute('data-as-edit-studio');
        global.FGStudio.openDrawer({
          taskId: state.selectedTaskId,
          initialAssetId: editAid,
          useInitialAsRef: true,
          onAssetsChanged: refreshAll
        });
        return;
      }

      if (target.hasAttribute('data-as-open-subject') && global.FGStudio) {
        var subId = target.getAttribute('data-as-open-subject');
        var foundSub = null;
        (state.studioSubjects || []).forEach(function (s) {
          if (String(s.subject_id) === String(subId)) foundSub = s;
        });
        global.FGStudio.openDrawer({
          taskId: state.selectedTaskId,
          initialPrompt: foundSub ? ((foundSub.at_tag || ('@' + foundSub.short_name)) + ' ') : '',
          initialRefAsset: (foundSub && Array.isArray(foundSub.anchor_assets) && foundSub.anchor_assets[0]) || null,
          onAssetsChanged: refreshAll
        });
      }
    });

    ['#as-btn-studio', '#as-btn-open-drawer'].forEach(function (sel) {
      var b = $(sel);
      if (b) {
        b.addEventListener('click', function () {
          if (global.FGStudio) {
            global.FGStudio.openDrawer({
              taskId: state.selectedTaskId,
              onAssetsChanged: refreshAll
            });
          }
        });
      }
    });

    var seedDemoBtn = $('#as-btn-seed-demo');
    if (seedDemoBtn) {
      seedDemoBtn.addEventListener('click', function () {
        seedDemoBtn.disabled = true;
        T.api('/api/studio/subjects/seed-demo', { method: 'POST', body: {} }).then(function () {
          showInfo('Seeded global subject @Nova (with front-face + full-body anchors and voice sample).');
          refreshAll();
        }, function (e) {
          showErr('Failed to seed @Nova: ' + (e.message || String(e)));
        }).finally(function () {
          seedDemoBtn.disabled = false;
        });
      });
    }

    var resumeAllBtn = $('#as-btn-resume-all');
    if (resumeAllBtn) {
      resumeAllBtn.addEventListener('click', function () {
        resumeJobs(state.selectedTaskId ? { task_id: state.selectedTaskId } : {}, resumeAllBtn);
      });
    }

    function resumeJobs(body, btn) {
      return DRV.resume(body, {
        button: btn,
        taskId: state.selectedTaskId,
        onInfo: showInfo,
        onError: showErr,
        onRefresh: refreshAll
      });
    }

    // ---------------------------------------------------------------- Initial load & SSE
    refreshAll();
    T.subscribe(function (p) {
      if (p && (p.drive || p.drive_status || p.drive_jobs || p.assets || p.studio)) {
        refreshAll();
      }
    });
  }

  global.FGAssets = {
    initAssetsPage: initAssetsPage
  };
})(window);
