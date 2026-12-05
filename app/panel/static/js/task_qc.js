/* =========================================================================
   FrameGrid Studio - Shot QC, Multi-Take Compare, Rerun, BT.709 Delivery & Cloud Upload
   API Contract (qc.py / drive.py):
   - GET  /api/tasks/{id}/qc
   - PUT  /api/tasks/{id}/shots/{shot_id}/checks
   - POST /api/tasks/{id}/shots/{shot_id}/finalize
   - POST /api/tasks/{id}/shots/{shot_id}/reroll
   - POST /api/tasks/{id}/deliver
   - POST /api/drive/upload & POST /api/drive/jobs/resume
   Rules: zero hardcoded color literals; never inline checkbox checked attrs;
          tag all estimates with FG.estTag().
   ========================================================================= */
(function (global) {
  'use strict';

  var T = global.FG;
  if (!T) return;
  var $ = T.$, esc = T.esc, D = T.DASH, DRV = T.drive;

  var SPEED_RERUN_POLICY = 'Speed rerun (speed profile) is reserved for hard defects such as glitches or anatomical distortion; use Standard rerun for all other cases.';

  function fmtDur(sec) {
    if (sec === null || sec === undefined || isNaN(Number(sec))) return D;
    var s = Math.max(0, Math.round(Number(sec)));
    if (s < 60) return s + 's';
    return Math.floor(s / 60) + 'm ' + (s % 60) + 's';
  }

  function createController(opts) {
    opts = opts || {};
    var taskId = opts.taskId || T.parseTaskId();
    var qcData = null;
    var qcLoadErr = null;
    var uiState = {};          // shot_id -> local UI state (selected take, drawer toggle, inputs, feedback)
    var shotFingerprints = {}; // shot_id -> last rendered fingerprint to avoid breaking video playback or typing focus
    var deliveryFingerprint = '';
    var delivering = false;
    var deliveryDriveBusy = false;
    var deliveryDriveMsg = null;
    var deliveryDriveMsgCls = 'bg-green-soft';
    var drivePollTimer = null;

    function getUi(shotId, shotObj) {
      if (!uiState[shotId]) {
        uiState[shotId] = {
          selectedTakeRunId: null,
          drawerOpen: false,
          reasonType: 'seed_only',
          defectClass: 'hard_defect',
          fixNote: '',
          newPrompt: (shotObj && shotObj.prompt) || '',
          promptInitialized: !!(shotObj && shotObj.prompt),
          refImageName: '',
          refImageFile: null,
          ccuCap: '',
          confirmedOver30: false,
          extractedAsset: null,
          busyAction: null,
          msg: null,
          msgCls: 'bg-red-soft'
        };
      }
      var st = uiState[shotId];
      if (shotObj && !st.promptInitialized && shotObj.prompt) {
        st.newPrompt = shotObj.prompt;
        st.promptInitialized = true;
      }
      if (shotObj && !st.refImageName && Array.isArray(shotObj.available_ref_images) && shotObj.available_ref_images.length) {
        var curRefs = Array.isArray(shotObj.ref_images) ? shotObj.ref_images : [];
        var first = shotObj.available_ref_images[0];
        st.refImageName = curRefs[0] || (typeof first === 'string' ? first : (first.filename || first.name || ''));
      }
      return st;
    }

    function pickActiveTake(shotObj, st) {
      var takes = Array.isArray(shotObj.takes) ? shotObj.takes : [];
      if (!takes.length) return null;
      var targetId = st.selectedTakeRunId || shotObj.selected_shot_run_id;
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

    function shotStatusBadge(s) {
      if (s.finalized || s.status === 'finalized') return { text: 'Finalized', cls: 'bg-green' };
      var st = s.status || '';
      if (st === 'running' || st === 'downloading') return { text: 'Rendering', cls: 'bg-yellow' };
      if (st === 'pending_review' || (Array.isArray(s.takes) && s.takes.length)) return { text: 'Needs Human Review', cls: 'bg-pink' };
      if (st === 'failed' || st === 'qc_failed') return { text: 'Failed', cls: 'bg-red' };
      return { text: 'Queued', cls: 'bg-white' };
    }

    function badgeInfo(checkObj, fallbackOkText, fallbackWarnText, isColorDrift) {
      if (!checkObj || checkObj.status === 'na' || checkObj.status === 'skipped' || checkObj.status === 'unknown') {
        return { cls: 'is-na', text: (checkObj && checkObj.label) || (fallbackOkText + ' (N/A)') };
      }
      var st = String(checkObj.status || '').toLowerCase();
      var warnFlag = !!checkObj.drift_warn || st === 'warn' || st === 'warning';
      var failFlag = checkObj.ok === false || st === 'fail' || st === 'failed' || st === 'error';
      if (isColorDrift && (warnFlag || failFlag)) {
        return { cls: 'is-warn', text: checkObj.label || 'High start/end color drift (likely framing shift)' };
      }
      if (failFlag) {
        return { cls: 'is-fail', text: checkObj.label || fallbackWarnText };
      }
      if (warnFlag) {
        return { cls: 'is-warn', text: checkObj.label || fallbackWarnText };
      }
      return { cls: 'is-ok', text: checkObj.label || fallbackOkText };
    }

    function buildTakeBadgesHTML(take) {
      if (!take) return '<span class="qc-badge is-na">4 automated checks run after render</span>';
      var checks = take.qc_checks || {};
      var b1 = badgeInfo(checks.frames_res, 'Frames & resolution OK', 'Frames/resolution mismatch', false);
      var b2 = badgeInfo(checks.subtitle, 'No burned-in subtitles', 'Possible burned-in subtitles', false);
      var b3 = badgeInfo(checks.audio_truncation, 'Dialogue complete', 'Possible audio truncation', false);
      var cdObj = take.color_drift || checks.color_drift;
      var b4 = badgeInfo(cdObj, 'Color drift OK', 'High start/end color drift (likely framing shift)', true);
      return [b1, b2, b3, b4].map(function (b) {
        return '<span class="qc-badge ' + b.cls + '">' + esc(b.text) + '</span>';
      }).join('');
    }

    function computeShotFingerprint(s, st, machineStatus) {
      var curTake = pickActiveTake(s, st);
      var driveSt = qcData && qcData.drive_status ? qcData.drive_status : null;
      return JSON.stringify({
        profile: qcData && qcData.profile,
        shot_id: s.shot_id,
        status: s.status,
        finalized: !!s.finalized,
        finalized_at: s.finalized_at,
        selected_shot_run_id: s.selected_shot_run_id,
        active_take: curTake ? [curTake.shot_run_id, curTake.version, curTake.seed, curTake.completed_at, curTake.media_9x16_url, curTake.raw_url, curTake.qc_checks, curTake.color_drift, curTake.drive] : null,
        takes_len: (s.takes || []).length,
        takes_ids: (s.takes || []).map(function (tk) { return tk.shot_run_id + ':' + (tk.is_selected ? 1 : 0) + ':' + (tk.seed !== undefined && tk.seed !== null ? tk.seed : ''); }),
        hc: s.human_checks,
        rem: s.rerolls_remaining,
        est: s.reroll_estimate,
        can_reuse: !!(machineStatus && (machineStatus.can_reuse_machine || machineStatus.takeover_active)),
        drive_st: driveSt ? [driveSt.status, !!driveSt.connected, driveSt.drive_folder_id] : null,
        ui: [
          st.selectedTakeRunId,
          st.drawerOpen,
          st.reasonType,
          st.defectClass,
          st.busyAction,
          st.extractedAsset ? (st.extractedAsset.asset_id || st.extractedAsset.filename || '1') : '',
          st.msg,
          st.msgCls
        ]
      });
    }

    function buildRerollDrawerHTML(s, st, machineStatus) {
      if (!st.drawerOpen) return '';
      var rem = s.rerolls_remaining !== undefined && s.rerolls_remaining !== null ? Number(s.rerolls_remaining) : 0;
      var reuse = !!(machineStatus && (machineStatus.can_reuse_machine || machineStatus.takeover_active));
      var submitText = st.busyAction === 'reroll'
        ? '<span class="spin" aria-hidden="true"></span>Submitting rerun...'
        : (reuse ? 'Rerun on Active Runtime' : 'Boot Runtime & Rerun Shot');

      var reasons = [
        { key: 'prompt_ambiguity', label: 'Prompt needs clarification' },
        { key: 'bad_ref_image', label: 'Swap reference image' },
        { key: 'seed_only', label: 'Looks fine, change seed only' }
      ];

      var reasonBtns = reasons.map(function (r) {
        var act = st.reasonType === r.key ? ' active' : '';
        return '<button type="button" class="choice-btn' + act + '" data-rr-reason="' + r.key + '">' + esc(r.label) + '</button>';
      }).join('');

      var subPanel = '';
      if (st.reasonType === 'prompt_ambiguity') {
        subPanel = '<div class="reroll-subpanel">' +
          '<div class="field">' +
            '<label class="lab-sm" for="rr-note-' + esc(s.shot_id) + '">Change Note (saved to rerun log)</label>' +
            '<input id="rr-note-' + esc(s.shot_id) + '" type="text" class="input rr-fix-note" value="' + esc(st.fixNote || '') + '" placeholder="e.g. Clarify motion direction and pacing">' +
          '</div>' +
          '<div class="field">' +
            '<label class="lab-sm" for="rr-prompt-' + esc(s.shot_id) + '">Full Prompt (editable)</label>' +
            '<textarea id="rr-prompt-' + esc(s.shot_id) + '" class="textarea rr-new-prompt" rows="4">' + esc(st.newPrompt || '') + '</textarea>' +
          '</div>' +
        '</div>';
      } else if (st.reasonType === 'bad_ref_image') {
        var availImgs = Array.isArray(s.available_ref_images) ? s.available_ref_images.slice() : [];
        if (st.refImageName && availImgs.every(function (im) { var nm = typeof im === 'string' ? im : (im.filename || im.name || ''); return nm !== st.refImageName; })) {
          availImgs.unshift({ filename: st.refImageName, role: 'Added from Studio' });
        }
        var optsHTML = availImgs.map(function (im) {
          var name = typeof im === 'string' ? im : (im.filename || im.name || '');
          var role = (im && im.role) ? (' · ' + im.role) : '';
          return '<option value="' + esc(name) + '">' + esc(name + role) + '</option>';
        }).join('');
        subPanel = '<div class="reroll-subpanel">' +
          '<div class="wrap between g8">' +
            '<span class="small strong">Use Image Gen to create or restyle a reference image inline for rerun:</span>' +
            '<button type="button" class="btn btn-sm bg-pink" data-rr-open-studio="1">Open Image Gen / Restyle Drawer</button>' +
          '</div>' +
          (availImgs.length
            ? ('<div class="field"><label class="lab-sm" for="rr-refsel-' + esc(s.shot_id) + '">Choose Existing Project Reference Image</label>' +
               '<select id="rr-refsel-' + esc(s.shot_id) + '" class="select rr-ref-select">' + optsHTML + '</select></div>')
            : '') +
          '<div class="field">' +
            '<label class="lab-sm" for="rr-reffile-' + esc(s.shot_id) + '">Or Upload New Local Reference Image (PNG/JPG/WEBP)</label>' +
            '<input id="rr-reffile-' + esc(s.shot_id) + '" type="file" accept="image/*" class="file-pick rr-ref-file">' +
            (st.refImageFile ? '<span class="small strong">Selected file: ' + esc(st.refImageFile.name) + '</span>' : '') +
          '</div>' +
        '</div>';
      }

      var est = s.reroll_estimate || {};
      var estMinTxt = est.est_minutes !== undefined && est.est_minutes !== null
        ? ('~<span class="num">' + esc(T.num(est.est_minutes, 1)) + '</span>' + T.estTag() + ' min')
        : ('Estimating' + T.estTag());
      var estCcuTxt = est.est_ccu !== undefined && est.est_ccu !== null
        ? ('~<span class="num">' + esc(T.num(est.est_ccu)) + '</span>' + T.estTag() + ' CCU')
        : ('Estimating' + T.estTag());

      var over30 = Number(st.ccuCap) > 30;
      var canSubmit = rem > 0 && st.busyAction !== 'reroll';
      var curProfile = String((qcData && qcData.profile) || 'speed').toLowerCase();
      var isSpeedProfile = curProfile === 'speed';
      var activeDefect = isSpeedProfile ? 'hard_defect' : st.defectClass;
      var policyBannerHTML = isSpeedProfile
        ? '<div class="banner bg-yellow-soft small">' + esc(SPEED_RERUN_POLICY) + '</div>'
        : '<span class="small sub">Standard/Quality profile active: select Hard Defect or QC False Positive as appropriate.</span>';
      var fpBtnAttrs = isSpeedProfile
        ? ' disabled aria-disabled="true" title="' + esc(SPEED_RERUN_POLICY) + '"'
        : '';
      var fpBtnCls = 'choice-btn' + (isSpeedProfile ? ' btn-disabled-phase' : (activeDefect === 'qc_false_positive' ? ' active' : ''));

      return '<div class="reroll-drawer" data-reroll-drawer="' + esc(s.shot_id) + '">' +
        '<div class="wrap between g8">' +
          '<span class="strong">Rerun Shot · Reason &amp; Budget</span>' +
          '<div class="wrap g6">' +
            '<button type="button" class="btn btn-sm bg-white" data-rr-open-studio="1">Image Gen / Restyle</button>' +
            '<span class="pill bg-white"><b class="num">' + esc(rem) + '</b> reruns left</span>' +
          '</div>' +
        '</div>' +
        '<div class="col g6">' +
          '<span class="lab-sm">1. Rerun Reason (choose 1 of 3)</span>' +
          '<div class="reroll-reasons">' + reasonBtns + '</div>' +
        '</div>' +
        subPanel +
        '<div class="col g6">' +
          '<span class="lab-sm">2. Ledger Classification</span>' +
          policyBannerHTML +
          '<div class="reroll-defect-row">' +
            '<button type="button" class="choice-btn' + (activeDefect === 'hard_defect' ? ' active' : '') + '" data-rr-defect="hard_defect">Hard Defect (glitches, anatomical distortion)</button>' +
            '<button type="button" class="' + fpBtnCls + '" data-rr-defect="qc_false_positive"' + fpBtnAttrs + '>QC False Positive (Standard rerun only)</button>' +
          '</div>' +
        '</div>' +
        '<div class="col g6">' +
          '<label class="lab-sm" for="rr-cap-' + esc(s.shot_id) + '">3. Single-Shot Rerun Budget Approval CCU Cap (required, enter manually)</label>' +
          '<div class="cap-input-row">' +
            '<input id="rr-cap-' + esc(s.shot_id) + '" type="number" min="0.1" step="0.1" class="input num-input rr-ccu-cap" value="' + esc(st.ccuCap || '') + '" placeholder="Enter cap, e.g. 5">' +
            '<span class="small">Ref: ' + estMinTxt + ' · ' + estCcuTxt + '</span>' +
          '</div>' +
          '<div class="cap-warn-box rr-over30-box"' + (over30 ? '' : ' hidden') + '>' +
            '<span class="strong">High-Budget Warning: single-shot rerun CCU cap exceeds 30. Verify before continuing!</span>' +
            '<label class="check-row" for="rr-over30-' + esc(s.shot_id) + '">' +
              '<input id="rr-over30-' + esc(s.shot_id) + '" type="checkbox" class="rr-over30-chk">' +
              '<span>I confirm this single-shot rerun CCU cap exceeds 30</span>' +
            '</label>' +
          '</div>' +
        '</div>' +
        '<div class="wrap between g10">' +
          '<span class="small sub">Previous takes stay archived until you finalize a take</span>' +
          '<div class="wrap g8">' +
            '<button type="button" class="btn btn-sm bg-white" data-rr-close="1">Collapse</button>' +
            '<button type="button" class="btn bg-yellow" data-rr-submit="1"' + (canSubmit ? '' : ' disabled') + '>' + submitText + '</button>' +
          '</div>' +
        '</div>' +
      '</div>';
    }

    function buildShotDriveActionHTML(curTake, st, driveSt) {
      var assetsHref = DRV ? DRV.assetsUrl(taskId) : '/assets';
      if (!driveSt) {
        return '<button type="button" class="btn" disabled>Checking Cloud Storage...</button>';
      }
      if (!driveSt.connected) {
        if (driveSt.status === 'authorizing') {
          return '<a class="btn bg-yellow" href="' + esc(assetsHref) + '" data-page="assets" data-task-id="' + esc(taskId) + '">Authorizing Cloud Storage...</a>';
        }
        return '<a class="btn" href="' + esc(assetsHref) + '" data-page="assets" data-task-id="' + esc(taskId) + '" title="Cloud Storage not connected; click to authorize">Cloud Storage Disconnected · Authorize</a>';
      }
      var td = curTake ? curTake.drive : null;
      if (!curTake || !td || !td.asset_id) {
        return '<button type="button" class="btn" disabled title="No source clip available to upload for this take">Cloud · No Source Clip</button>';
      }
      if (st.busyAction === 'drive_upload' || st.busyAction === 'drive_resume') {
        return '<button type="button" class="btn bg-yellow" disabled><span class="spin" aria-hidden="true"></span>Uploading to Cloud...</button>';
      }
      var syncSt = String(td.sync_status || 'local_only').toLowerCase();
      var safeUrl = DRV && DRV.isSafeDriveUrl(td.drive_web_url) ? td.drive_web_url : '';
      if ((syncSt === 'synced' || syncSt === 'verified') && td.can_open_drive !== false && safeUrl) {
        var algoTxt = td.checksum_algo ? (' (verified ' + td.checksum_algo + ')') : ' (verified)';
        return '<a class="btn bg-green-soft" href="' + esc(safeUrl) + '" target="_blank" rel="noopener noreferrer" title="Shot clip synced to Cloud Storage' + esc(algoTxt) + '; click to open">Open Cloud File</a>';
      }
      if (syncSt === 'uploading' || syncSt === 'queued' || syncSt === 'pending' || syncSt === 'verifying') {
        return '<button type="button" class="btn bg-yellow" disabled><span class="spin" aria-hidden="true"></span>Syncing to Cloud...</button>';
      }
      if (syncSt === 'paused') {
        return '<button type="button" class="btn bg-yellow" data-qc-drive-resume="' + esc(td.asset_id) + '">Resume Cloud Upload</button>';
      }
      if (syncSt === 'unverified' || syncSt === 'mismatch') {
        return '<button type="button" class="btn bg-yellow" data-qc-drive-upload="' + esc(td.asset_id) + '" title="Cloud checksum unverified or mismatched; open link blocked until re-uploaded">Re-Upload to Cloud</button>';
      }
      return '<button type="button" class="btn bg-yellow" data-qc-drive-upload="' + esc(td.asset_id) + '">Upload to Cloud</button>';
    }

    function buildShotCardInnerHTML(s, st, machineStatus) {
      var curTake = pickActiveTake(s, st);
      var takes = Array.isArray(s.takes) ? s.takes : [];
      var badge = shotStatusBadge(s);
      var rem = s.rerolls_remaining !== undefined && s.rerolls_remaining !== null ? Number(s.rerolls_remaining) : 0;
      var maxReroll = qcData && qcData.max_rerolls !== undefined ? qcData.max_rerolls : null;

      // Take selector tabs (show real seed, or clear placeholder if missing)
      var takeTabsHTML = '';
      if (takes.length > 0) {
        takeTabsHTML = '<div class="take-tabs">' + takes.map(function (tk, idx) {
          var isAct = curTake && String(curTake.shot_run_id) === String(tk.shot_run_id);
          var ver = tk.version !== undefined && tk.version !== null ? tk.version : (takes.length - idx);
          var hasSeed = tk.seed !== undefined && tk.seed !== null && String(tk.seed) !== '';
          var seedTxt = hasSeed ? ('seed ' + tk.seed) : 'seed not recorded';
          var tagStr = tk.is_selected ? 'Finalized' : (tk.is_latest && takes.length > 1 ? 'Latest' : 'Take');
          return '<button type="button" class="take-tab' + (isAct ? ' active' : '') + '" data-take-id="' + esc(tk.shot_run_id) + '">' +
            'Version ' + esc(ver) + ' · ' + esc(seedTxt) + ' (' + esc(tagStr) + ')' +
          '</button>';
        }).join('') + '</div>';
      }

      // Left 9:16 video player
      var videoHTML = '';
      if (curTake && (curTake.media_9x16_url || curTake.shot_run_id)) {
        var vUrl = curTake.media_9x16_url || ('/api/tasks/' + encodeURIComponent(taskId) + '/media/' + encodeURIComponent(curTake.shot_run_id) + '/9x16');
        videoHTML = '<div class="video-box-9x16">' +
          '<video controls preload="metadata" playsinline src="' + esc(vUrl) + '"></video>' +
        '</div>';
      } else {
        var isRun = s.status === 'running' || s.status === 'downloading';
        videoHTML = '<div class="video-box-9x16"><div class="video-placeholder">' +
          (isRun ? '<span class="spin" aria-hidden="true"></span><span>Rendering this shot...</span>' : '<span>No clip yet (queued)</span>') +
        '</div></div>';
      }

      // 0-CCU lossless frame extraction controls (first / last / current frame) & refine/canvas handoff
      var extractBarHTML = '';
      if (curTake && curTake.shot_run_id) {
        var exBusy = st.busyAction === 'extract_frame';
        var exCard = '';
        if (st.extractedAsset) {
          var ea = st.extractedAsset;
          var eaid = ea.asset_id || ea.id || '';
          var eThumb = (global.FGStudio && global.FGStudio.assetThumbUrl(ea)) || ea.thumb_url || ea.file_url || '';
          var cvHref = T.canvasUrl ? T.canvasUrl({ taskId: taskId, appendAssetId: eaid }) : '/canvas';
          exCard = '<div class="qc-extract-card">' +
            '<div class="qc-extract-thumb">' + (eThumb ? '<img src="' + esc(eThumb) + '" alt="Extracted frame preview">' : '') + '</div>' +
            '<div class="col g4 grow">' +
              '<span class="small strong">Saved frame: ' + esc(ea.filename || eaid) + '</span>' +
              '<div class="wrap g6">' +
                '<button type="button" class="btn btn-sm bg-pink" data-qc-refine-frame="' + esc(eaid) + '">Refine via Image Gen</button>' +
                '<a class="btn btn-sm bg-yellow" href="' + esc(cvHref) + '" data-page="canvas">Continue on Canvas</a>' +
              '</div>' +
            '</div>' +
          '</div>';
        }
        extractBarHTML = '<div class="col g6">' +
          '<div class="qc-extract-bar">' +
            '<button type="button" class="btn btn-sm bg-white" data-qc-extract="first"' + (exBusy ? ' disabled' : '') + '>First Frame</button>' +
            '<button type="button" class="btn btn-sm bg-white" data-qc-extract="last"' + (exBusy ? ' disabled' : '') + '>Last Frame</button>' +
            '<button type="button" class="btn btn-sm bg-yellow-soft" data-qc-extract="timestamp"' + (exBusy ? ' disabled' : '') + '>Current Frame</button>' +
          '</div>' +
          exCard +
        '</div>';
      }

      // Start / mid / end thumbnail strip
      var thumbHTML = '';
      if (curTake && curTake.thumb_urls && (curTake.thumb_urls.start || curTake.thumb_urls.mid || curTake.thumb_urls.end)) {
        var thumbs = [
          { key: 'start', label: 'Start', url: curTake.thumb_urls.start },
          { key: 'mid', label: 'Mid', url: curTake.thumb_urls.mid },
          { key: 'end', label: 'End', url: curTake.thumb_urls.end }
        ].filter(function (x) { return !!x.url; });
        if (thumbs.length) {
          thumbHTML = '<details><summary>Show Start / Mid / End Thumbnails</summary><div class="thumb-strip">' +
            thumbs.map(function (t) {
              return '<div class="thumb-item"><img src="' + esc(t.url) + '" alt="' + esc(s.shot_id + ' ' + t.label) + '" loading="lazy"><span>' + esc(t.label) + '</span></div>';
            }).join('') +
          '</div></details>';
        }
      }

      // Download link (raw clip preferred, fallback 9:16)
      var dlUrl = '';
      if (curTake) {
        if (curTake.has_raw && curTake.raw_url) {
          dlUrl = curTake.raw_url + (curTake.raw_url.indexOf('?') >= 0 ? '&' : '?') + 'download=1';
        } else if (curTake.download_9x16_url) {
          dlUrl = curTake.download_9x16_url;
        } else if (curTake.media_9x16_url) {
          dlUrl = curTake.media_9x16_url + (curTake.media_9x16_url.indexOf('?') >= 0 ? '&' : '?') + 'download=1';
        }
      }

      // Right metadata line: frames, duration, seed, render elapsed
      var metaParts = [];
      if (curTake) {
        if (curTake.frames) metaParts.push(curTake.frames + ' frames');
        var sec = curTake.duration_sec || (curTake.frames ? curTake.frames / (curTake.fps || 24) : null);
        if (sec) metaParts.push(Number(sec).toFixed(2) + 's');
        var curSeedTxt = (curTake.seed !== undefined && curTake.seed !== null && String(curTake.seed) !== '')
          ? ('seed ' + curTake.seed)
          : 'seed not recorded';
        metaParts.push(curSeedTxt);
        if (curTake.elapsed_sec !== undefined && curTake.elapsed_sec !== null) metaParts.push('elapsed ' + fmtDur(curTake.elapsed_sec));
      } else {
        metaParts.push('Waiting to render');
      }

      var hc = s.human_checks || {};
      var allChecked = !!(hc.lip_sync && hc.tone_emotion && hc.motion_feel);
      var hasTake = !!curTake;
      var canReroll = rem > 0 && s.status !== 'running' && s.status !== 'downloading';
      var isFinalOnThisTake = !!(s.finalized && curTake && String(s.selected_shot_run_id) === String(curTake.shot_run_id));
      var finBtnText = st.busyAction === 'finalize'
        ? '<span class="spin" aria-hidden="true"></span>Finalizing...'
        : (isFinalOnThisTake ? 'Finalized (Current Version)' : 'Finalize Shot');

      var feedbackHTML = st.msg
        ? '<div class="banner ' + esc(st.msgCls || 'bg-red-soft') + '">' + esc(st.msg) + '</div>'
        : '';

      return '<div class="qc-shot-head">' +
          '<div class="wrap g10">' +
            '<span class="shot-id-box">' + esc(s.shot_id || '?') + '</span>' +
            '<div class="col g4">' +
              '<span class="h3">' + esc(s.title || ('Shot ' + (s.shot_id || ''))) + '</span>' +
              (s.speaker ? '<span class="small sub">Speaker ' + esc(s.speaker) + '</span>' : '') +
            '</div>' +
          '</div>' +
          '<div class="wrap g8">' +
            (maxReroll !== null ? '<span class="tag">Reruns Left ' + esc(rem) + '/' + esc(maxReroll) + '</span>' : '') +
            '<span class="pill ' + badge.cls + '">' + esc(badge.text) + '</span>' +
          '</div>' +
        '</div>' +

        '<div class="qc-shot-body">' +
          '<div class="qc-media-col">' +
            takeTabsHTML +
            videoHTML +
            extractBarHTML +
            thumbHTML +
          '</div>' +

          '<div class="qc-info-col">' +
            '<div class="qc-meta-line num">' + esc(metaParts.join(' · ')) + '</div>' +
            '<div class="qc-dialogue-box">' + esc(s.dialogue || '(Silent shot, no dialogue)') + '</div>' +
            '<div class="col g6">' +
              '<span class="lab-sm">4 Automated QC Screening Checks</span>' +
              '<div class="qc-badges">' + buildTakeBadgesHTML(curTake) + '</div>' +
            '</div>' +

            '<section class="human-check-box" aria-label="Human verification checks">' +
              '<div class="wrap between g8">' +
                '<span class="strong">Human Verification Required</span>' +
                '<span class="small sub">' + (st.busyAction === 'checks' ? 'Saving...' : (allChecked ? 'All 3 verified' : 'Check all 3 before finalizing')) + '</span>' +
              '</div>' +
              '<label class="human-check-row" for="hc-lip-' + esc(s.shot_id) + '">' +
                '<input id="hc-lip-' + esc(s.shot_id) + '" type="checkbox" data-hc-key="lip_sync"' + (hasTake ? '' : ' disabled') + '>' +
                '<span>Lip sync accuracy</span>' +
              '</label>' +
              '<label class="human-check-row" for="hc-tone-' + esc(s.shot_id) + '">' +
                '<input id="hc-tone-' + esc(s.shot_id) + '" type="checkbox" data-hc-key="tone_emotion"' + (hasTake ? '' : ' disabled') + '>' +
                '<span>Tone, emphasis, and emotion</span>' +
              '</label>' +
              '<label class="human-check-row" for="hc-motion-' + esc(s.shot_id) + '">' +
                '<input id="hc-motion-' + esc(s.shot_id) + '" type="checkbox" data-hc-key="motion_feel"' + (hasTake ? '' : ' disabled') + '>' +
                '<span>Motion naturalness</span>' +
              '</label>' +
            '</section>' +

            '<div class="qc-action-row">' +
              '<button type="button" class="btn bg-green" data-qc-finalize="1"' + ((!hasTake || st.busyAction === 'finalize') ? ' disabled' : '') + '>' + finBtnText + '</button>' +
              '<button type="button" class="btn bg-pink" data-qc-reroll-toggle="1"' + (canReroll ? '' : ' disabled title="Rerun limit reached or shot is currently rendering"') + '>' + (rem <= 0 ? 'Rerun Limit Reached' : (st.drawerOpen ? 'Close Rerun' : 'Rerun Shot (' + rem + ' left)')) + '</button>' +
              (dlUrl ? '<a class="btn" href="' + esc(dlUrl) + '" download>Download Clip</a>' : '<button type="button" class="btn" disabled>Download Clip</button>') +
              buildShotDriveActionHTML(curTake, st, qcData && qcData.drive_status ? qcData.drive_status : null) +
            '</div>' +
            feedbackHTML +
            buildRerollDrawerHTML(s, st, machineStatus) +
          '</div>' +
        '</div>';
    }

    function applyDomProperties(cardEl, s, st) {
      var hc = s.human_checks || {};
      ['lip_sync', 'tone_emotion', 'motion_feel'].forEach(function (k) {
        var inp = cardEl.querySelector('input[data-hc-key="' + k + '"]');
        if (inp) inp.checked = !!hc[k];
      });
      if (st.drawerOpen) {
        var refSel = cardEl.querySelector('.rr-ref-select');
        if (refSel && st.refImageName) refSel.value = st.refImageName;
        var o30 = cardEl.querySelector('.rr-over30-chk');
        if (o30) o30.checked = !!st.confirmedOver30;
      }
    }

    function syncSingleCard(container, s, machineStatus) {
      var sid = String(s.shot_id || '');
      var st = getUi(sid, s);
      var fp = computeShotFingerprint(s, st, machineStatus);
      var existing = container.querySelector('[data-qc-shot-id="' + CSS.escape(sid) + '"]');

      // Preserve DOM while the user is typing in this card unless an action is busy
      var activeInside = existing && global.document.activeElement && existing.contains(global.document.activeElement);
      var activeTag = activeInside ? global.document.activeElement.tagName : '';
      var isTyping = activeTag === 'INPUT' || activeTag === 'TEXTAREA' || activeTag === 'SELECT';

      if (existing && shotFingerprints[sid] === fp) {
        return;
      }
      if (existing && isTyping && st.drawerOpen && !st.busyAction) {
        return;
      }

      shotFingerprints[sid] = fp;
      var cardCls = 'card qc-shot-card' +
        (s.finalized ? ' is-finalized' : ((s.status === 'running' || s.status === 'downloading') ? ' is-running' : ''));

      if (!existing) {
        existing = global.document.createElement('article');
        existing.setAttribute('data-qc-shot-id', sid);
        container.appendChild(existing);
      }
      existing.className = cardCls;
      existing.innerHTML = buildShotCardInnerHTML(s, st, machineStatus);
      applyDomProperties(existing, s, st);
    }

    function renderFallback(task, run, shots) {
      var box = $('#tr-shots-qc-list');
      if (!box) return;
      var list = Array.isArray(shots) ? shots : [];
      if (!list.length) {
        box.innerHTML = '<div class="card empty">No shot records yet</div>';
        return;
      }
      box.innerHTML = list.map(function (s, idx) {
        var sid = s.shot_id || ('S' + (idx + 1));
        var isCur = run && run.current_shot_id === sid && task && task.status === 'running';
        var seedArr = Array.isArray(s.seeds) ? s.seeds : [];
        var seedInfo = seedArr.length ? ('seed ' + seedArr.join(', ')) : 'seed not recorded';
        return '<article class="card qc-shot-card' + (isCur ? ' is-running' : '') + '">' +
          '<div class="qc-shot-head">' +
            '<div class="wrap g10"><span class="shot-id-box">' + esc(sid) + '</span><span class="h3">' + esc(s.description || ('Shot ' + sid)) + '</span></div>' +
            '<div class="wrap g8"><span class="tag num">' + esc(seedInfo) + '</span><span class="pill ' + (isCur ? 'bg-yellow' : 'bg-white') + '">' + (isCur ? 'Rendering' : 'Pending') + '</span></div>' +
          '</div>' +
          '<div class="qc-dialogue-box">' + esc(s.dialogue_text || '(Pending render or silent shot)') + '</div>' +
        '</article>';
      }).join('');
    }

    function buildDeliveryDriveHTML(del, driveSt) {
      var dd = (del && del.drive) || {};
      var assetsHref = DRV ? DRV.assetsUrl(taskId) : '/assets';
      var dirDisplay = dd.drive_folder_display || (driveSt && driveSt.drive_folder_display) || 'Cloud Storage / Video Projects / <Pending>';
      var totalFiles = Number(dd.total_files || 0);
      var syncedFiles = Number(dd.synced_files || 0);
      var pausedFiles = Number(dd.paused_files || 0);
      var unverifiedFiles = Number(dd.unverified_files || 0);
      var sumSt = String(dd.status || 'local_only').toLowerCase();

      var badgeHTML;
      if (sumSt === 'mismatch') {
        badgeHTML = '<span class="tag bg-red">Checksum Mismatch</span>';
      } else if (dd.has_unverified || unverifiedFiles > 0 || sumSt === 'unverified') {
        badgeHTML = '<span class="tag bg-pink">Unverified (' + esc(unverifiedFiles || 1) + ')</span>';
      } else if (sumSt === 'empty' || totalFiles === 0) {
        badgeHTML = '<span class="tag bg-white">Pending Delivery Index</span>';
      } else if (sumSt === 'verified' || sumSt === 'synced' || (totalFiles > 0 && syncedFiles >= totalFiles)) {
        badgeHTML = '<span class="tag bg-green-soft">Synced to Cloud · Verified</span>';
      } else if (totalFiles > 0 && syncedFiles > 0 && syncedFiles < totalFiles) {
        badgeHTML = '<span class="tag bg-yellow">Partial Sync ' + esc(syncedFiles) + '/' + esc(totalFiles) + '</span>';
      } else if (pausedFiles > 0 || sumSt === 'paused') {
        badgeHTML = '<span class="tag bg-pink-soft">Paused</span>';
      } else if (sumSt === 'uploading' || sumSt === 'queued' || sumSt === 'pending' || sumSt === 'verifying') {
        badgeHTML = '<span class="tag bg-yellow">' + esc((DRV ? DRV.syncBadgeMeta(sumSt).text : 'Uploading')) + '</span>';
      } else {
        badgeHTML = '<span class="tag bg-white">Local Only</span>';
      }

      var btns = [];
      if (!driveSt) {
        btns.push('<button type="button" class="btn btn-sm" disabled>Checking Cloud Storage...</button>');
      } else if (!driveSt.connected) {
        btns.push('<a class="btn btn-sm" href="' + esc(assetsHref) + '">' + (driveSt.status === 'authorizing' ? 'Authorizing Cloud Storage...' : 'Cloud Storage Disconnected · Authorize') + '</a>');
      } else if (deliveryDriveBusy) {
        btns.push('<button type="button" class="btn btn-sm bg-yellow" disabled><span class="spin" aria-hidden="true"></span>Uploading delivery files...</button>');
      } else {
        var inProg = sumSt === 'uploading' || sumSt === 'queued' || sumSt === 'pending' || sumSt === 'verifying';
        if (inProg) {
          btns.push('<button type="button" class="btn btn-sm bg-yellow" disabled><span class="spin" aria-hidden="true"></span>Cloud sync running...</button>');
        } else {
          if (pausedFiles > 0 || sumSt === 'paused') {
            btns.push('<button type="button" class="btn btn-sm bg-yellow" id="tr-btn-deliver-resume">Resume Delivery Upload</button>');
          }
          if (totalFiles === 0 || syncedFiles < totalFiles) {
            var upLabel = (sumSt === 'unverified' || sumSt === 'mismatch') ? 'Re-Upload Delivery Cut' : (syncedFiles > 0 ? 'Upload Remaining Files' : 'Upload Delivery to Cloud');
            btns.push('<button type="button" class="btn btn-sm bg-yellow" id="tr-btn-deliver-upload">' + esc(upLabel) + '</button>');
          }
          var safeUrl = DRV && DRV.isSafeDriveUrl(dd.drive_web_url) ? dd.drive_web_url : '';
          if (dd.can_open_drive && safeUrl) {
            btns.push('<button type="button" class="btn btn-sm" data-copy-drive-url="' + esc(safeUrl) + '">Copy Cloud Link</button>');
            btns.push('<a class="btn btn-sm bg-green-soft" href="' + esc(safeUrl) + '" target="_blank" rel="noopener noreferrer">Open in Cloud</a>');
          } else if (dd.has_unverified) {
            btns.push('<span class="small sub">Open link blocked while unverified or mismatched files exist</span>');
          }
        }
      }

      var msgBanner = deliveryDriveMsg
        ? '<div class="banner ' + esc(deliveryDriveMsgCls || 'bg-green-soft') + '">' + esc(deliveryDriveMsg) + '</div>'
        : '';

      return '<div class="flat col g8">' +
        '<div class="wrap between g10">' +
          '<div class="col g4">' +
            '<div class="wrap g8"><span class="strong">Cloud Storage Delivery</span>' + badgeHTML + '</div>' +
            '<span class="small sub path-text">' + esc(dirDisplay) + '</span>' +
          '</div>' +
          '<div class="wrap g8">' + btns.join('') + '</div>' +
        '</div>' +
        msgBanner +
      '</div>';
    }

    function renderDelivery() {
      var data = qcData;
      var btn = $('#tr-btn-deliver');
      var hint = $('#tr-deliver-hint');
      var badge = $('#tr-bt709-badge');
      var resBox = $('#tr-delivery-result');
      var errBox = $('#tr-deliver-err');
      if (!data || !btn) return;

      var del = data.delivery || {};
      var sum = data.summary || {};
      var driveSt = data.drive_status || null;
      var allFin = !!(sum.all_finalized || del.can_deliver);
      var pendingCnt = Number(sum.pending_review_shots || 0);

      btn.disabled = delivering || !allFin;
      if (delivering) {
        btn.classList.add('busy');
        btn.innerHTML = '<span class="spin" aria-hidden="true"></span>Assembling &amp; encoding BT.709...';
      } else {
        btn.classList.remove('busy');
        btn.textContent = del.delivered ? 'Re-Assemble & Deliver' : 'Assemble & Deliver';
      }

      if (badge) badge.hidden = !(del.delivered && del.bt709_verified);
      if (hint) {
        if (del.delivered) {
          hint.textContent = 'Delivery cut assembled and exported' + (del.created_at ? (' · Delivered ' + T.fullTime(del.created_at)) : '') + '.';
        } else if (allFin) {
          hint.textContent = 'All target shots are finalized! Click the button on the right to build the preview and 9:16 BT.709 delivery cut.';
        } else {
          hint.textContent = (pendingCnt > 0 ? String(pendingCnt) : 'Some') + ' shot(s) still need finalization. Assemble & Deliver unlocks once all shots are finalized.';
        }
      }

      var delFp = JSON.stringify([
        del.delivered, del.delivery_id, del.preview_url, del.final_9x16_url, del.contact_sheet_url,
        del.bt709_verified, del.preview_sha256, del.final_9x16_sha256, del.drive,
        driveSt ? [driveSt.status, !!driveSt.connected, driveSt.drive_folder_id] : null,
        deliveryDriveBusy, deliveryDriveMsg, deliveryDriveMsgCls
      ]);
      if (resBox && delFp !== deliveryFingerprint) {
        deliveryFingerprint = delFp;
        if (!del.delivered) {
          resBox.hidden = true;
          resBox.innerHTML = '';
        } else {
          var dlHref = del.final_9x16_download_url || (del.final_9x16_url ? (del.final_9x16_url + (del.final_9x16_url.indexOf('?') >= 0 ? '&' : '?') + 'download=1') : '');
          resBox.innerHTML = '<div class="delivery-media-grid">' +
            (del.preview_url
              ? '<div class="delivery-player-card">' +
                  '<div class="wrap between g8"><span class="strong">Full Preview Cut</span><span class="tag">Quick Check</span></div>' +
                  '<div class="delivery-video-wrap"><video controls preload="metadata" playsinline src="' + esc(del.preview_url) + '"></video></div>' +
                '</div>'
              : '') +
            (del.final_9x16_url
              ? '<div class="delivery-player-card">' +
                  '<div class="wrap between g8"><span class="strong">9:16 Final Delivery Cut</span>' +
                    (del.bt709_verified ? '<span class="pill bg-green">BT.709 Color Verified</span>' : '<span class="tag">Encoded</span>') +
                  '</div>' +
                  '<div class="delivery-video-wrap"><video controls preload="metadata" playsinline src="' + esc(del.final_9x16_url) + '"></video></div>' +
                  (dlHref ? '<a class="btn bg-green" href="' + esc(dlHref) + '" download>Download 9:16 Delivery Cut</a>' : '') +
                '</div>'
              : '') +
            (del.contact_sheet_url
              ? '<div class="delivery-player-card">' +
                  '<div class="wrap between g8"><span class="strong">Cut-Point Contact Sheet</span><span class="tag">Click to Zoom</span></div>' +
                  '<button type="button" class="contact-sheet-btn" data-zoom-cs="' + esc(del.contact_sheet_url) + '">' +
                    '<img src="' + esc(del.contact_sheet_url) + '" alt="Cut-point contact sheet thumbnail" loading="lazy">' +
                  '</button>' +
                  '<span class="small sub">Inspect transition cut points and start/end color continuity</span>' +
                '</div>'
              : '') +
          '</div>' +
          buildDeliveryDriveHTML(del, driveSt);
          resBox.hidden = false;
        }
      }
      if (errBox && !errBox.textContent) errBox.hidden = true;
    }

    function renderBill() {
      var box = $('#tr-bill-body');
      var tag = $('#tr-bill-tag');
      if (!box) return;
      var b = qcData && qcData.bill ? qcData.bill : null;
      if (!b) {
        if (qcLoadErr) {
          box.innerHTML = '<div class="empty small">Failed to load billing: ' + esc(qcLoadErr) + '</div>';
        } else {
          box.innerHTML = '<div class="empty small">No billing record for this task yet</div>';
        }
        return;
      }

      if (tag) {
        tag.className = 'tag ' + (b.bill_pending_stop ? 'bg-yellow' : (b.actual_ccu_is_estimate ? 'bg-pink-soft' : 'bg-green-soft'));
        tag.textContent = b.bill_pending_stop ? 'Pending Stop' : (b.actual_ccu_is_estimate ? 'Takeover Est' : 'Measured');
      }

      var capTxt = b.ccu_cap !== null && b.ccu_cap !== undefined ? (T.num(b.ccu_cap) + ' CCU') : 'Unset';
      var estTxt = b.estimated_ccu !== null && b.estimated_ccu !== undefined
        ? (esc(T.num(b.estimated_ccu)) + (b.estimated_is_estimate !== false ? T.estTag() : '') + ' CCU')
        : D;

      var shotRows = Array.isArray(b.shot_durations) && b.shot_durations.length
        ? ('<div class="bill-shot-list">' + b.shot_durations.map(function (sd) {
            return '<div class="kv"><span>' + esc(sd.shot_id || '?') + '</span><span class="num">' + esc(fmtDur(sd.elapsed_sec)) + '</span></div>';
          }).join('') + '</div>')
        : '<div class="small sub">No per-shot timing details yet</div>';

      var actualHTML = '';
      if (b.bill_pending_stop || b.actual_ccu === null || b.actual_ccu === undefined) {
        actualHTML = '<span class="pill bg-yellow">Settled after stop</span>';
      } else {
        actualHTML = '<span class="num">' + esc(T.num(b.actual_ccu)) + '</span>' + (b.actual_ccu_is_estimate ? T.estTag() : '') + ' CCU';
      }

      var unitHTML = D;
      if (b.bill_pending_stop) {
        unitHTML = 'Settled after stop';
      } else if (b.unit_cost_per_shot !== null && b.unit_cost_per_shot !== undefined) {
        unitHTML = '<span class="num">' + esc(T.num(b.unit_cost_per_shot)) + '</span>' + (b.unit_cost_is_estimate ? T.estTag() : '') + ' CCU/shot';
      }

      box.innerHTML =
        '<div class="kv"><span>Approved Cap / Est.</span><span><strong class="num">' + esc(capTxt) + '</strong> / ' + estTxt + '</span></div>' +
        '<div class="kv"><span>Boot &amp; Prep Time</span><span class="num">' + esc(fmtDur(b.prep_duration_sec)) + '</span></div>' +
        '<div class="col g4"><span class="lab-sm">Per-Shot Render Time</span>' + shotRows + '</div>' +
        '<div class="kv"><span>Reruns: Hard / False Pos.</span><span class="num">' + esc(b.rerolls_hard_defect || 0) + ' / ' + esc(b.rerolls_qc_false_positive || 0) + '</span></div>' +
        '<div class="bill-total-box">' +
          '<div class="kv"><span class="strong">Actual CCU Spend</span><strong>' + actualHTML + '</strong></div>' +
          '<div class="kv"><span class="strong">Effective Unit Cost (' + esc(b.finalized_shot_count || 0) + ' finalized)</span><strong>' + unitHTML + '</strong></div>' +
        '</div>';
    }

    function renderQC() {
      var box = $('#tr-shots-qc-list');
      if (!box || !qcData) return;
      var shots = Array.isArray(qcData.shots) ? qcData.shots : [];
      var sum = qcData.summary || {};
      var hint = $('#tr-qc-summary-hint');
      if (hint && sum.total_shots !== undefined) {
        hint.textContent = 'Rendered ' + (sum.finished_shots || 0) + '/' + (sum.total_shots || 0) + ' shots · Finalized ' + (sum.finalized_shots || 0);
      }

      if (!shots.length) {
        box.innerHTML = '<div class="card empty">No shot records for this task yet</div>';
        renderDelivery();
        renderBill();
        return;
      }

      // Clear stale empty placeholder or fallback cards
      var first = box.firstElementChild;
      if (first && !first.hasAttribute('data-qc-shot-id')) {
        box.innerHTML = '';
        shotFingerprints = {};
      }

      // Remove DOM nodes for shots removed on the backend
      var validMap = {};
      shots.forEach(function (s) { validMap[String(s.shot_id)] = true; });
      box.querySelectorAll('[data-qc-shot-id]').forEach(function (el) {
        var sid = el.getAttribute('data-qc-shot-id');
        if (!validMap[sid]) {
          el.remove();
          delete shotFingerprints[sid];
        }
      });

      shots.forEach(function (s) {
        syncSingleCard(box, s, qcData.machine_status || {});
      });

      renderDelivery();
      renderBill();
    }

    function hasActiveDriveSync() {
      if (!qcData) return false;
      var ds = qcData.drive_status || {};
      if (ds.authorizing) return true;
      var inProg = { uploading: 1, queued: 1, pending: 1, verifying: 1 };
      var delDrive = (qcData.delivery && qcData.delivery.drive) || {};
      if (inProg[String(delDrive.status || '').toLowerCase()]) return true;
      var shots = Array.isArray(qcData.shots) ? qcData.shots : [];
      for (var i = 0; i < shots.length; i++) {
        var takes = Array.isArray(shots[i].takes) ? shots[i].takes : [];
        for (var j = 0; j < takes.length; j++) {
          var td = takes[j] && takes[j].drive;
          if (td && inProg[String(td.sync_status || '').toLowerCase()]) return true;
        }
      }
      return false;
    }

    function syncDrivePollLoop() {
      if (T.isStub) {
        if (drivePollTimer) { clearInterval(drivePollTimer); drivePollTimer = null; }
        return;
      }
      if (hasActiveDriveSync()) {
        if (!drivePollTimer) {
          drivePollTimer = setInterval(loadQC, 2500);
        }
      } else if (drivePollTimer) {
        clearInterval(drivePollTimer);
        drivePollTimer = null;
      }
    }

    function loadQC() {
      if (!taskId) return Promise.resolve(null);
      return T.api('/api/tasks/' + encodeURIComponent(taskId) + '/qc').then(function (d) {
        qcLoadErr = null;
        qcData = d;
        renderQC();
        syncDrivePollLoop();
        if (opts.onQcUpdated) opts.onQcUpdated(d);
        return d;
      }, function (e) {
        qcLoadErr = e.message || String(e);
        if (!qcData) renderBill();
        return null;
      });
    }

    function rerenderCard(shotId) {
      if (!qcData || !Array.isArray(qcData.shots)) return;
      var box = $('#tr-shots-qc-list');
      if (!box) return;
      for (var i = 0; i < qcData.shots.length; i++) {
        if (String(qcData.shots[i].shot_id) === String(shotId)) {
          syncSingleCard(box, qcData.shots[i], qcData.machine_status || {});
          break;
        }
      }
    }

    function findShot(shotId) {
      if (!qcData || !Array.isArray(qcData.shots)) return null;
      for (var i = 0; i < qcData.shots.length; i++) {
        if (String(qcData.shots[i].shot_id) === String(shotId)) return qcData.shots[i];
      }
      return null;
    }

    function submitChecks(shotId, cardEl) {
      var s = findShot(shotId);
      if (!s) return;
      var st = getUi(shotId, s);
      var curTake = pickActiveTake(s, st);
      var lip = !!(cardEl.querySelector('input[data-hc-key="lip_sync"]') || {}).checked;
      var tone = !!(cardEl.querySelector('input[data-hc-key="tone_emotion"]') || {}).checked;
      var motion = !!(cardEl.querySelector('input[data-hc-key="motion_feel"]') || {}).checked;

      s.human_checks = {
        lip_sync: lip,
        tone_emotion: tone,
        motion_feel: motion,
        all_checked: lip && tone && motion
      };
      st.busyAction = 'checks';
      st.msg = null;
      rerenderCard(shotId);

      T.api('/api/tasks/' + encodeURIComponent(taskId) + '/shots/' + encodeURIComponent(shotId) + '/checks', {
        method: 'PUT',
        body: {
          selected_shot_run_id: curTake ? curTake.shot_run_id : undefined,
          lip_sync: lip,
          tone_emotion: tone,
          motion_feel: motion
        }
      }).then(function (res) {
        st.busyAction = null;
        if (res && res.human_checks) s.human_checks = res.human_checks;
        if (res && res.selected_shot_run_id) s.selected_shot_run_id = res.selected_shot_run_id;
        if (res && res.finalized !== undefined) s.finalized = !!res.finalized;
        rerenderCard(shotId);
      }, function (e) {
        st.busyAction = null;
        st.msg = 'Failed to save human checks: ' + (e.message || String(e));
        st.msgCls = 'bg-red-soft';
        rerenderCard(shotId);
      });
    }

    function submitFinalize(shotId, cardEl) {
      var s = findShot(shotId);
      if (!s) return;
      var st = getUi(shotId, s);
      var curTake = pickActiveTake(s, st);
      if (!curTake) {
        st.msg = 'No rendered clip is available for this shot yet.';
        st.msgCls = 'bg-red-soft';
        rerenderCard(shotId);
        return;
      }

      var lip = !!(cardEl.querySelector('input[data-hc-key="lip_sync"]') || {}).checked;
      var tone = !!(cardEl.querySelector('input[data-hc-key="tone_emotion"]') || {}).checked;
      var motion = !!(cardEl.querySelector('input[data-hc-key="motion_feel"]') || {}).checked;
      if (!lip || !tone || !motion) {
        var missing = [];
        if (!lip) missing.push('Lip sync accuracy');
        if (!tone) missing.push('Tone, emphasis, and emotion');
        if (!motion) missing.push('Motion naturalness');
        st.msg = 'Check all 3 human verification items (' + missing.join(', ') + ') before clicking Finalize Shot.';
        st.msgCls = 'bg-yellow-soft';
        rerenderCard(shotId);
        return;
      }

      st.busyAction = 'finalize';
      st.msg = null;
      rerenderCard(shotId);

      T.api('/api/tasks/' + encodeURIComponent(taskId) + '/shots/' + encodeURIComponent(shotId) + '/finalize', {
        method: 'POST',
        body: { selected_shot_run_id: curTake.shot_run_id }
      }).then(function (res) {
        st.busyAction = null;
        var pruned = res && Array.isArray(res.pruned_run_ids) ? res.pruned_run_ids.length : 0;
        st.msg = 'Shot finalized!' + (pruned ? (' Cleaned up ' + pruned + ' unselected take(s).') : '');
        st.msgCls = 'bg-green-soft';
        loadQC();
        if (opts.onActionSuccess) opts.onActionSuccess();
      }, function (e) {
        st.busyAction = null;
        st.msg = 'Finalize failed: ' + (e.message || String(e));
        st.msgCls = 'bg-red-soft';
        rerenderCard(shotId);
      });
    }

    function sendRerollRequest(shotId, st, formDataOrJson, isMultipart) {
      var url = '/api/tasks/' + encodeURIComponent(taskId) + '/shots/' + encodeURIComponent(shotId) + '/reroll';
      if (!isMultipart || T.isStub) {
        return T.api(url, { method: 'POST', body: isMultipart ? {} : formDataOrJson });
      }
      return fetch(url, {
        method: 'POST',
        headers: { 'X-Colab-Panel': '1' },
        body: formDataOrJson
      }).then(function (r) {
        return r.text().then(function (txt) {
          var parsed = null;
          try { parsed = txt ? JSON.parse(txt) : {}; } catch (_) {}
          if (!r.ok || (parsed && typeof parsed === 'object' && !Array.isArray(parsed) && parsed.error)) {
            var msg = null;
            if (parsed && typeof parsed === 'object') {
              if (typeof parsed.error === 'string' && parsed.error) msg = parsed.error;
              else if (typeof parsed.detail === 'string' && parsed.detail) msg = parsed.detail;
              else if (typeof parsed.message === 'string' && parsed.message) msg = parsed.message;
              else if (parsed.error && typeof parsed.error.message === 'string') msg = parsed.error.message;
              else msg = parsed.error || parsed.detail || parsed.message;
            }
            if (!msg) msg = txt || ('HTTP ' + r.status);
            if (typeof msg !== 'string') msg = JSON.stringify(msg);
            throw new Error(msg);
          }
          return parsed || {};
        });
      });
    }

    function submitReroll(shotId, cardEl) {
      var s = findShot(shotId);
      if (!s) return;
      var st = getUi(shotId, s);
      var isSpeedProfile = String((qcData && qcData.profile) || 'speed').toLowerCase() === 'speed';
      if (isSpeedProfile && st.defectClass !== 'hard_defect') {
        st.msg = SPEED_RERUN_POLICY;
        st.msgCls = 'bg-red-soft';
        rerenderCard(shotId);
        return;
      }
      var capRaw = String(st.ccuCap || '').trim();
      var capVal = Number(capRaw);
      if (!capRaw || isNaN(capVal) || capVal <= 0) {
        st.msg = 'Enter a positive single-shot rerun CCU cap manually (empty by default, required).';
        st.msgCls = 'bg-red-soft';
        rerenderCard(shotId);
        var inp = $('#tr-shots-qc-list [data-qc-shot-id="' + CSS.escape(shotId) + '"] .rr-ccu-cap');
        if (inp) inp.focus();
        return;
      }
      if (capVal > 30 && !st.confirmedOver30) {
        st.msg = 'Single-shot rerun CCU cap exceeds 30. Check the high-budget confirmation box below before submitting.';
        st.msgCls = 'bg-red-soft';
        rerenderCard(shotId);
        return;
      }
      if (st.reasonType === 'prompt_ambiguity' && !(st.newPrompt || '').trim()) {
        st.msg = 'Prompt edit is selected. Please provide the full updated prompt.';
        st.msgCls = 'bg-red-soft';
        rerenderCard(shotId);
        return;
      }

      st.busyAction = 'reroll';
      st.msg = null;
      rerenderCard(shotId);

      var useMultipart = st.reasonType === 'bad_ref_image' && !!st.refImageFile;
      var payload;
      if (useMultipart) {
        payload = new FormData();
        payload.append('reason_type', st.reasonType);
        payload.append('defect_class', st.defectClass);
        payload.append('ccu_cap', String(capVal));
        payload.append('confirmed_over_30', st.confirmedOver30 ? 'true' : 'false');
        if (st.refImageName) payload.append('ref_image_name', st.refImageName);
        payload.append('ref_image_file', st.refImageFile);
      } else {
        payload = {
          reason_type: st.reasonType,
          defect_class: st.defectClass,
          ccu_cap: capVal,
          confirmed_over_30: !!st.confirmedOver30
        };
        if (st.reasonType === 'prompt_ambiguity') {
          payload.fix_note = st.fixNote || '';
          payload.new_prompt = st.newPrompt || '';
        } else if (st.reasonType === 'bad_ref_image') {
          payload.ref_image_name = st.refImageName || '';
        }
      }

      sendRerollRequest(shotId, st, payload, useMultipart).then(function (res) {
        st.busyAction = null;
        st.drawerOpen = false;
        st.ccuCap = '';
        st.confirmedOver30 = false;
        st.refImageFile = null;
        st.msg = 'Rerun triggered!' + (res && res.new_seed ? (' New seed ' + res.new_seed + ' · ') : ' ') + 'Previous takes remain archived until finalization.';
        st.msgCls = 'bg-yellow-soft';
        loadQC();
        if (opts.onActionSuccess) opts.onActionSuccess();
      }, function (e) {
        st.busyAction = null;
        st.msg = 'Rerun submission failed: ' + (e.message || String(e));
        st.msgCls = 'bg-red-soft';
        rerenderCard(shotId);
      });
    }

    function bindEvents() {
      var listEl = $('#tr-shots-qc-list');
      if (listEl) {
        listEl.addEventListener('click', function (ev) {
          var target = ev.target;
          if (!target || !target.closest) return;
          var cardEl = target.closest('[data-qc-shot-id]');
          if (!cardEl) return;
          var sid = cardEl.getAttribute('data-qc-shot-id');
          var s = findShot(sid);
          if (!s) return;
          var st = getUi(sid, s);

          var takeBtn = target.closest('[data-take-id]');
          if (takeBtn) {
            st.selectedTakeRunId = takeBtn.getAttribute('data-take-id');
            st.msg = null;
            rerenderCard(sid);
            return;
          }

          if (target.closest('[data-qc-finalize]')) {
            submitFinalize(sid, cardEl);
            return;
          }

          if (target.closest('[data-qc-reroll-toggle]')) {
            st.drawerOpen = !st.drawerOpen;
            st.msg = null;
            rerenderCard(sid);
            return;
          }

          if (target.closest('[data-rr-close]')) {
            st.drawerOpen = false;
            rerenderCard(sid);
            return;
          }

          var reasonBtn = target.closest('[data-rr-reason]');
          if (reasonBtn) {
            st.reasonType = reasonBtn.getAttribute('data-rr-reason') || 'seed_only';
            rerenderCard(sid);
            return;
          }

          var defectBtn = target.closest('[data-rr-defect]');
          if (defectBtn) {
            var nextDefect = defectBtn.getAttribute('data-rr-defect') || 'hard_defect';
            var isSpeed = String((qcData && qcData.profile) || 'speed').toLowerCase() === 'speed';
            if (isSpeed && nextDefect !== 'hard_defect') {
              st.defectClass = 'hard_defect';
              st.msg = SPEED_RERUN_POLICY;
              st.msgCls = 'bg-yellow-soft';
              rerenderCard(sid);
              return;
            }
            st.defectClass = nextDefect;
            rerenderCard(sid);
            return;
          }

          if (target.closest('[data-rr-submit]')) {
            submitReroll(sid, cardEl);
            return;
          }

          if (target.closest('[data-rr-open-studio]') && global.FGStudio) {
            st.reasonType = 'bad_ref_image';
            rerenderCard(sid);
            global.FGStudio.openDrawer({
              taskId: taskId,
              shotId: sid,
              applyLabel: 'Apply to Rerun (' + sid + ')',
              onApplyAsset: function (asset) {
                st.reasonType = 'bad_ref_image';
                st.refImageName = asset.filename || asset.asset_id || '';
                st.refImageFile = null;
                st.msg = 'Selected new reference "' + st.refImageName + '" from Image Gen. Enter your rerun CCU cap to submit.';
                st.msgCls = 'bg-green-soft';
                rerenderCard(sid);
              },
              onAssetsChanged: function () { loadQC(); }
            });
            return;
          }

          var refineBtn = target.closest('[data-qc-refine-frame]');
          if (refineBtn && global.FGStudio) {
            var rafId = refineBtn.getAttribute('data-qc-refine-frame');
            global.FGStudio.openDrawer({
              taskId: taskId,
              shotId: sid,
              initialAssetId: rafId,
              useInitialAsRef: true,
              applyLabel: 'Apply to Rerun (' + sid + ')',
              onApplyAsset: function (asset) {
                st.drawerOpen = true;
                st.reasonType = 'bad_ref_image';
                st.refImageName = asset.filename || asset.asset_id || '';
                rerenderCard(sid);
              },
              onAssetsChanged: function () { loadQC(); }
            });
            return;
          }

          var extBtn = target.closest('[data-qc-extract]');
          if (extBtn) {
            var posMode = extBtn.getAttribute('data-qc-extract') || 'first';
            var curTakeEx = pickActiveTake(s, st);
            if (!curTakeEx || !curTakeEx.shot_run_id) return;
            var vidEl = cardEl.querySelector('video');
            var tsSec = (posMode === 'timestamp' && vidEl && !isNaN(vidEl.currentTime)) ? Number(vidEl.currentTime) : 0;
            st.busyAction = 'extract_frame';
            st.msg = null;
            rerenderCard(sid);
            T.api('/api/studio/extract-frame', {
              method: 'POST',
              body: {
                task_id: taskId,
                shot_run_id: curTakeEx.shot_run_id,
                video_variant: curTakeEx.has_raw ? 'raw' : '9x16',
                position: posMode,
                timestamp_sec: tsSec,
                target_task_id: taskId
              }
            }).then(function (res) {
              st.busyAction = null;
              st.extractedAsset = (res && res.asset) || null;
              st.msg = '0-CCU lossless frame extracted and saved! Send it to Image Gen or continue on the 2D Canvas.';
              st.msgCls = 'bg-green-soft';
              rerenderCard(sid);
            }, function (e) {
              st.busyAction = null;
              st.msg = 'Frame extraction failed: ' + (e && e.message ? e.message : String(e));
              st.msgCls = 'bg-red-soft';
              rerenderCard(sid);
            });
            return;
          }

          var driveUpBtn = target.closest('[data-qc-drive-upload]');
          var driveResBtn = target.closest('[data-qc-drive-resume]');
          if ((driveUpBtn || driveResBtn) && DRV) {
            var aid = driveUpBtn ? driveUpBtn.getAttribute('data-qc-drive-upload') : null;
            if (driveUpBtn && !aid) return;
            st.busyAction = driveUpBtn ? 'drive_upload' : 'drive_resume';
            st.msg = null;
            rerenderCard(sid);
            var shotDriveOpts = {
              taskId: taskId,
              onInfo: function (msg) {
                st.busyAction = null;
                st.msg = msg;
                st.msgCls = 'bg-green-soft';
                rerenderCard(sid);
              },
              onError: function (msg) {
                st.busyAction = null;
                if (msg) {
                  st.msg = msg;
                  st.msgCls = 'bg-red-soft';
                }
                rerenderCard(sid);
              },
              onCancel: function () {
                st.busyAction = null;
                rerenderCard(sid);
              },
              onRefresh: function () {
                st.busyAction = null;
                loadQC();
                if (opts.onActionSuccess) opts.onActionSuccess();
              }
            };
            if (driveUpBtn) {
              DRV.upload({ asset_id: aid, task_id: taskId }, shotDriveOpts);
            } else {
              DRV.resume({ task_id: taskId }, shotDriveOpts);
            }
          }
        });

        listEl.addEventListener('input', function (ev) {
          var t = ev.target;
          if (!t || !t.closest) return;
          var cardEl = t.closest('[data-qc-shot-id]');
          if (!cardEl) return;
          var sid = cardEl.getAttribute('data-qc-shot-id');
          var s = findShot(sid);
          if (!s) return;
          var st = getUi(sid, s);

          if (t.classList.contains('rr-fix-note')) {
            st.fixNote = t.value;
          } else if (t.classList.contains('rr-new-prompt')) {
            st.newPrompt = t.value;
          } else if (t.classList.contains('rr-ccu-cap')) {
            st.ccuCap = t.value;
            var warnBox = cardEl.querySelector('.rr-over30-box');
            var over = Number(t.value) > 30;
            if (warnBox) warnBox.hidden = !over;
            if (!over) {
              st.confirmedOver30 = false;
              var chk = cardEl.querySelector('.rr-over30-chk');
              if (chk) chk.checked = false;
            }
          }
        });

        listEl.addEventListener('change', function (ev) {
          var t = ev.target;
          if (!t || !t.closest) return;
          var cardEl = t.closest('[data-qc-shot-id]');
          if (!cardEl) return;
          var sid = cardEl.getAttribute('data-qc-shot-id');
          var s = findShot(sid);
          if (!s) return;
          var st = getUi(sid, s);

          if (t.hasAttribute('data-hc-key')) {
            submitChecks(sid, cardEl);
          } else if (t.classList.contains('rr-ref-select')) {
            st.refImageName = t.value;
          } else if (t.classList.contains('rr-ref-file')) {
            st.refImageFile = (t.files && t.files[0]) ? t.files[0] : null;
            rerenderCard(sid);
          } else if (t.classList.contains('rr-over30-chk')) {
            st.confirmedOver30 = !!t.checked;
          }
        });
      }

      var deliverBtn = $('#tr-btn-deliver');
      if (deliverBtn) {
        deliverBtn.addEventListener('click', function () {
          if (deliverBtn.disabled || delivering) return;
          var errBox = $('#tr-deliver-err');
          if (errBox) { errBox.hidden = true; errBox.textContent = ''; }
          deliveryDriveMsg = null;
          delivering = true;
          renderDelivery();
          T.api('/api/tasks/' + encodeURIComponent(taskId) + '/deliver', {
            method: 'POST',
            body: {}
          }).then(function () {
            delivering = false;
            loadQC();
            if (opts.onActionSuccess) opts.onActionSuccess();
          }, function (e) {
            delivering = false;
            if (errBox) {
              errBox.textContent = 'Assembly & delivery failed: ' + (e.message || String(e));
              errBox.hidden = false;
            }
            renderDelivery();
          });
        });
      }

      var delResBox = $('#tr-delivery-result');
      if (delResBox && DRV) {
        delResBox.addEventListener('click', function (ev) {
          var target = ev.target && ev.target.closest ? ev.target.closest('button') : null;
          if (!target) return;
          var errBox = $('#tr-deliver-err');

          if (target.hasAttribute('data-copy-drive-url')) {
            var url = target.getAttribute('data-copy-drive-url');
            if (DRV.isSafeDriveUrl(url)) DRV.copyText(url, target);
            return;
          }

          if (target.id === 'tr-btn-deliver-upload' || target.id === 'tr-btn-deliver-resume') {
            if (deliveryDriveBusy) return;
            if (errBox) { errBox.hidden = true; errBox.textContent = ''; }
            deliveryDriveBusy = true;
            deliveryDriveMsg = null;
            renderDelivery();
            var delivDriveOpts = {
              taskId: taskId,
              onInfo: function (msg) {
                deliveryDriveBusy = false;
                deliveryDriveMsg = msg;
                deliveryDriveMsgCls = 'bg-green-soft';
                renderDelivery();
              },
              onError: function (msg) {
                deliveryDriveBusy = false;
                if (msg && errBox) {
                  errBox.textContent = msg;
                  errBox.hidden = false;
                }
                renderDelivery();
              },
              onCancel: function () {
                deliveryDriveBusy = false;
                renderDelivery();
              },
              onRefresh: function () {
                deliveryDriveBusy = false;
                loadQC();
                if (opts.onActionSuccess) opts.onActionSuccess();
              }
            };
            if (target.id === 'tr-btn-deliver-upload') {
              DRV.upload({ task_id: taskId, scope: 'deliveries' }, delivDriveOpts);
            } else {
              DRV.resume({ task_id: taskId }, delivDriveOpts);
            }
          }
        });
      }

      var csDlg = $('#contact-sheet-dialog');
      var csClose = $('#cs-dlg-close');
      if (csClose && csDlg) {
        csClose.addEventListener('click', function () { csDlg.close(); });
      }
      document.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-zoom-cs]') : null;
        if (btn && csDlg) {
          var img = $('#cs-dlg-img');
          if (img) img.src = btn.getAttribute('data-zoom-cs') || '';
          if (!csDlg.open) csDlg.showModal();
        }
      });
    }

    bindEvents();

    return {
      loadQC: loadQC,
      renderFallback: renderFallback,
      getData: function () { return qcData; },
      getMachineStatus: function () { return qcData ? qcData.machine_status : null; }
    };
  }

  global.FGTaskQC = {
    create: createController
  };
})(window);
