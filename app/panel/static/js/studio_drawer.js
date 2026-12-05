/* =========================================================================
   FrameGrid Studio · Shared Studio Drawer & @ Mention Capsule Engine
   Provides:
   - Cross-project global subject shelf (@Nova idempotent seeding, new subjects, face + full-body anchor loading)
   - Dual-channel isolated prompt workflow (Primary Image Gen vs. External 0-CCU prompt template)
   - Encoder selection & 32px-aligned aspect presets (1440x2560 / 2880x5120 / 3072x5472 / 4096x4096)
   - Live @ thumbnail capsule autocomplete + / slash command chips + compiled English prompt inspector
   - Budget Approval Gate per batch + hot-runtime takeover + SSE live refresh
   - Version-folded result gallery (v1 | v2 | v3 ★) + 0-CCU media utilities (2x2/3x3 split, feathered paste-back,
     Cloud Drive upload, apply to shot)
   Rules: zero hardcoded color literals; all dynamic HTML escaped via FG.esc(); all estimates tagged via FG.estTag().
   ========================================================================= */
(function (global) {
  'use strict';

  var T = global.FG;
  if (!T) return;
  var $ = T.$, esc = T.esc, D = T.DASH, DRV = T.drive;

  var ROLE_LABELS = {
    first_frame: 'First Frame',
    subject: 'Subject',
    portrait: 'Portrait',
    character: 'Subject',
    scene: 'Scene',
    style: 'Style',
    voice: 'Voice',
    audio: 'Voice'
  };

  var CIRCLE_NUMS = ['①', '②', '③', '④', '⑤', '⑥'];

  var SIZE_PRESETS = [
    { key: '1440x2560', w: 1440, h: 2560, title: '1440×2560', sub: '4MP Portrait · Exact 32px 9:16' },
    { key: '2880x5120', w: 2880, h: 5120, title: '2880×5120', sub: '14.7MP Hi-Res Vertical · 9:16' },
    { key: '3072x5472', w: 3072, h: 5472, title: '3072×5472', sub: '16.8MP Master Poster · 9:16' },
    { key: '4096x4096', w: 4096, h: 4096, title: '4096×4096', sub: '16.8MP Grid Square · 2×2 / 3×3' }
  ];

  var SLASH_COMMANDS = [
    { cmd: '/2x2-storyboard', insert: '/2x2-storyboard Keep the same person and outfit consistent across a 2x2 four-panel sequential storyboard: top-left close-up intro, top-right half-body explanation, bottom-left hand product close-up, bottom-right medium shot outro.', suggestSquare: true },
    { cmd: '/3x3-multiview', insert: '/3x3-multiview Keep the same facial features, hairstyle, and outfit consistent across a 3x3 nine-panel multi-angle reference sheet (front face, side profile, half-body, full-body, high/low angle, dynamic close-up).', suggestSquare: true },
    { cmd: '/natural-portrait', insert: '/natural-portrait Natural authentic daylight lighting, realistic fine skin texture, crisp hair strands and fabric weave, strictly no over-smoothed plastic skin or flat gray studio backdrop.', suggestSquare: false }
  ];

  function roleLabel(role, fallbackCat) {
    var k = String(role || fallbackCat || 'portrait').toLowerCase();
    return ROLE_LABELS[k] || 'Subject';
  }

  function circleBadge(idxZeroBased) {
    return CIRCLE_NUMS[idxZeroBased] || ('#' + (idxZeroBased + 1));
  }

  function assetThumbUrl(a) {
    if (!a || typeof a !== 'object') return '';
    var u = a.thumb_url || a.file_url || '';
    if (u && /^\/[^/]/.test(String(u).trim())) return String(u).trim();
    var aid = a.asset_id || a.id || '';
    if (aid && !T.isStub) return '/api/studio/assets/' + encodeURIComponent(String(aid)) + '/file';
    return '';
  }

  function assetDisplayName(a) {
    if (!a) return 'Untitled Asset';
    return a.short_alias || a.role_key || a.filename || a.asset_id || 'Asset';
  }

  function assetAtTag(a) {
    if (!a) return '';
    if (a.at_tag) {
      return String(a.at_tag).charAt(0) === '@' ? String(a.at_tag) : ('@' + a.at_tag);
    }
    var raw = a.short_alias || a.short_name || a.role_key || a.filename || '';
    raw = String(raw).replace(/\.[a-z0-9]{2,5}$/i, '').replace(/\s+/g, '_');
    return raw ? ('@' + raw) : '';
  }

  function renderVersionFoldHTML(versions, activeAssetId, attrPrefix) {
    var list = Array.isArray(versions) ? versions : [];
    if (!list.length) return '';
    var pref = attrPrefix || 'data-sd-ver-id';
    return '<div class="ver-fold-tabs" role="group" aria-label="Switch version">' +
      list.map(function (v, idx) {
        var vid = String(v.asset_id || v.id || '');
        var vNum = v.version_num !== undefined && v.version_num !== null ? v.version_num : (idx + 1);
        var isAct = activeAssetId && String(activeAssetId) === vid;
        var isStar = !!v.is_starred;
        var cls = 'ver-fold-btn' + (isAct ? ' active' : '') + (isStar ? ' is-starred' : '');
        return '<button type="button" class="' + cls + '" ' + pref + '="' + esc(vid) + '" title="Switch to version v' + esc(vNum) + (isStar ? ' (Final)' : '') + '">' +
          'v' + esc(vNum) + (isStar ? ' ★' : '') +
        '</button>';
      }).join('') +
    '</div>';
  }

  // =========================================================================
  // Shared `@` thumbnail capsule autocomplete (Drawer, Shot Editor, 2D Canvas)
  // =========================================================================
  function attachAtMention(inputEl, getCandidatesFn, opts) {
    if (!inputEl || inputEl.getAttribute('data-fg-at-bound') === '1') return null;
    inputEl.setAttribute('data-fg-at-bound', '1');
    opts = opts || {};

    var wrap = inputEl.closest('.at-input-wrap');
    if (!wrap) {
      wrap = document.createElement('div');
      wrap.className = 'at-input-wrap';
      inputEl.parentNode.insertBefore(wrap, inputEl);
      wrap.appendChild(inputEl);
    }

    var capsulesRow = opts.capsulesContainer || wrap.querySelector('.at-capsules-row');
    if (!capsulesRow && opts.showCapsules !== false) {
      capsulesRow = document.createElement('div');
      capsulesRow.className = 'at-capsules-row';
      wrap.insertBefore(capsulesRow, inputEl);
    }

    var popup = document.createElement('div');
    popup.className = 'at-suggest-popup';
    popup.hidden = true;
    wrap.appendChild(popup);

    var menuItems = [];
    var activeIdx = 0;
    var triggerStart = -1;
    var triggerEnd = -1;

    function buildNormalizedCandidates() {
      var raw = typeof getCandidatesFn === 'function' ? (getCandidatesFn() || []) : [];
      return raw.map(function (c, idx) {
        var isSubj = c.kind === 'subject' || !!c.subject_id;
        var tag = c.at_tag || (isSubj ? ('@' + (c.short_name || 'Subject')) : assetAtTag(c));
        if (tag && tag.charAt(0) !== '@') tag = '@' + tag;
        var thumb = c.thumb_url || '';
        if (!thumb && isSubj && Array.isArray(c.anchor_assets) && c.anchor_assets[0]) {
          thumb = assetThumbUrl(c.anchor_assets[0]);
        } else if (!thumb && !isSubj) {
          thumb = assetThumbUrl(c);
        }
        var roleTxt = c.role_label || (isSubj ? 'Subject' : roleLabel(c.asset_usage_role || c.role, c.category));
        var slotBadge = c.slot_index ? circleBadge(c.slot_index - 1) : circleBadge(idx);
        return {
          raw: c,
          kind: isSubj ? 'subject' : 'asset',
          id: isSubj ? c.subject_id : (c.asset_id || c.filename || ''),
          tag: tag,
          label: c.label || (isSubj ? (c.short_name || tag) : assetDisplayName(c)),
          thumb: thumb,
          roleText: roleTxt,
          slotBadge: slotBadge
        };
      }).filter(function (x) { return !!x.tag; });
    }

    function renderCapsules() {
      if (!capsulesRow) return;
      var text = String(inputEl.value || '');
      var cands = buildNormalizedCandidates();
      var matched = [];
      var seen = {};
      var re = /@([^\s@,.!?;:'"()\[\]{}\u3000-\u303f\uff00-\uffef]+)/g;
      var m;
      while ((m = re.exec(text)) !== null) {
        var tok = '@' + m[1];
        if (seen[tok]) continue;
        seen[tok] = true;
        var found = null;
        for (var i = 0; i < cands.length; i++) {
          if (cands[i].tag === tok || '@' + cands[i].label === tok) {
            found = cands[i];
            break;
          }
        }
        matched.push({
          tok: tok,
          cand: found,
          orderIdx: matched.length
        });
      }
      if (!matched.length) {
        capsulesRow.innerHTML = '<span class="small sub">Type <b>@</b> to mention subjects and reference images</span>';
        if (opts.onRefsChange) opts.onRefsChange([]);
        return;
      }
      capsulesRow.innerHTML = matched.map(function (it, idx) {
        var c = it.cand;
        var badge = circleBadge(idx);
        var thumbHtml = (c && c.thumb)
          ? '<img class="at-capsule-thumb" src="' + esc(c.thumb) + '" alt="">'
          : '';
        var rTxt = c ? c.roleText : 'Ref';
        return '<span class="at-capsule">' +
          '<span class="at-capsule-idx">' + esc(badge) + '</span>' +
          thumbHtml +
          '<span>' + esc(it.tok) + '</span>' +
          '<span class="at-capsule-role">' + esc(rTxt) + '</span>' +
        '</span>';
      }).join('');
      if (opts.onRefsChange) {
        opts.onRefsChange(matched.map(function (it, idx) {
          return {
            tag: it.tok,
            order: idx + 1,
            kind: it.cand ? it.cand.kind : 'tag',
            id: it.cand ? it.cand.id : '',
            role: it.cand ? it.cand.roleText : 'Subject',
            raw: it.cand ? it.cand.raw : null
          };
        }));
      }
    }

    function closePopup() {
      popup.hidden = true;
      popup.innerHTML = '';
      menuItems = [];
      triggerStart = -1;
      triggerEnd = -1;
    }

    function selectItem(idx) {
      var item = menuItems[idx];
      if (!item) return;
      var val = String(inputEl.value || '');
      var before = triggerStart >= 0 ? val.slice(0, triggerStart) : val;
      var after = triggerEnd >= 0 ? val.slice(triggerEnd) : '';
      var insertStr = item.tag + ' ';
      inputEl.value = before + insertStr + after;
      var nextPos = (before + insertStr).length;
      try {
        inputEl.focus();
        inputEl.setSelectionRange(nextPos, nextPos);
      } catch (_) {}
      closePopup();
      renderCapsules();
      inputEl.dispatchEvent(new Event('input', { bubbles: true }));
      if (opts.onPickCandidate) opts.onPickCandidate(item.raw, item);
    }

    function renderPopup() {
      if (!menuItems.length) {
        closePopup();
        return;
      }
      if (activeIdx >= menuItems.length) activeIdx = 0;
      if (activeIdx < 0) activeIdx = menuItems.length - 1;
      popup.innerHTML = menuItems.map(function (it, i) {
        var thumbInner = it.thumb
          ? '<img src="' + esc(it.thumb) + '" alt="">'
          : esc(it.roleText.slice(0, 1));
        return '<button type="button" class="at-suggest-item' + (i === activeIdx ? ' is-active' : '') + '" data-at-pick-idx="' + i + '">' +
          '<span class="at-capsule-idx">' + esc(it.slotBadge) + '</span>' +
          '<span class="at-suggest-thumb">' + thumbInner + '</span>' +
          '<span class="col g4 grow">' +
            '<span class="strong small">' + esc(it.tag) + ' <span class="sub">(' + esc(it.label) + ')</span></span>' +
          '</span>' +
          '<span class="tag bg-yellow-soft">' + esc(it.roleText) + '</span>' +
        '</button>';
      }).join('');
      popup.hidden = false;
    }

    function checkAtTrigger() {
      var val = String(inputEl.value || '');
      var pos = typeof inputEl.selectionStart === 'number' ? inputEl.selectionStart : val.length;
      var left = val.slice(0, pos);
      var m = left.match(/(?:^|[\s,.!?;:(\[\u3000-\u303f\uff00-\uffef])@([^\s@,.!?;:()\[\]\u3000-\u303f\uff00-\uffef]*)$/);
      if (!m) {
        closePopup();
        return;
      }
      var query = String(m[1] || '').toLowerCase();
      var atPos = left.lastIndexOf('@');
      triggerStart = atPos;
      triggerEnd = pos;
      var cands = buildNormalizedCandidates();
      menuItems = cands.filter(function (c) {
        if (!query) return true;
        return c.tag.toLowerCase().indexOf(query) >= 0 || c.label.toLowerCase().indexOf(query) >= 0 || c.roleText.toLowerCase().indexOf(query) >= 0;
      }).slice(0, 12);
      activeIdx = 0;
      renderPopup();
    }

    inputEl.addEventListener('input', function () {
      renderCapsules();
      checkAtTrigger();
    });
    inputEl.addEventListener('click', checkAtTrigger);
    inputEl.addEventListener('keydown', function (ev) {
      if (popup.hidden || !menuItems.length) return;
      if (ev.key === 'ArrowDown') {
        ev.preventDefault();
        activeIdx = (activeIdx + 1) % menuItems.length;
        renderPopup();
      } else if (ev.key === 'ArrowUp') {
        ev.preventDefault();
        activeIdx = (activeIdx - 1 + menuItems.length) % menuItems.length;
        renderPopup();
      } else if (ev.key === 'Enter' || ev.key === 'Tab') {
        ev.preventDefault();
        selectItem(activeIdx);
      } else if (ev.key === 'Escape') {
        ev.preventDefault();
        closePopup();
      }
    });

    popup.addEventListener('pointerdown', function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest('[data-at-pick-idx]') : null;
      if (btn) {
        ev.preventDefault();
        selectItem(parseInt(btn.getAttribute('data-at-pick-idx'), 10) || 0);
      }
    });

    document.addEventListener('pointerdown', function (ev) {
      if (!popup.hidden && !wrap.contains(ev.target)) {
        closePopup();
      }
    });

    renderCapsules();
    return {
      refresh: renderCapsules,
      closePopup: closePopup
    };
  }

  // =========================================================================
  // Global Singleton Image Gen / Face-Lock Studio Drawer Controller
  // =========================================================================
  var drawerState = {
    initialized: false,
    openOpts: {},
    subjects: [],
    assets: [],
    batches: [],
    activeBatch: null,
    powerState: null,
    channel: 'h3_image', // 'h3_image' | 'external_image'
    encoderProfile: 'shared_heretic_nvfp4',
    width: 1440,
    height: 2560,
    seedCount: 1,
    refSlots: [null, null, null], // Up to 3 ordered reference asset objects
    atRefs: [],
    compiledByChannel: {
      h3_image: { prompt: '', stripped: [], warnings: [], backend: '' },
      external_image: { prompt: '', stripped: [], warnings: [], backend: '' }
    },
    selectedAssetId: '',
    activeGroupAssetIds: [],
    splitGridMode: '2x2',
    splitChildren: [],
    pastePanelOpen: false,
    pasteOrigAssetId: '',
    pasteBboxStr: '0,0,512,512',
    pasteFeather: 16,
    newSubjOpen: false,
    pickerSlotIdx: -1,
    busyCompile: false,
    busyRun: false,
    busyTool: false,
    pollTimer: null,
    atCtrl: null
  };

  function findAsset(assetId) {
    if (!assetId) return null;
    for (var i = 0; i < drawerState.assets.length; i++) {
      var a = drawerState.assets[i];
      if (a && String(a.asset_id || a.id) === String(assetId)) return a;
    }
    for (var j = 0; j < drawerState.subjects.length; j++) {
      var anchs = drawerState.subjects[j].anchor_assets || [];
      for (var k = 0; k < anchs.length; k++) {
        if (anchs[k] && String(anchs[k].asset_id || anchs[k].id) === String(assetId)) return anchs[k];
      }
    }
    return null;
  }

  function showDrawerErr(msg) {
    var el = $('#sd-err-banner');
    if (!el) return;
    if (!msg) { el.hidden = true; el.textContent = ''; return; }
    el.textContent = msg;
    el.hidden = false;
  }

  function showDrawerInfo(msg, cls) {
    var el = $('#sd-info-banner');
    if (!el) return;
    if (!msg) { el.hidden = true; el.textContent = ''; return; }
    el.className = 'banner ' + (cls || 'bg-green-soft');
    el.textContent = msg;
    el.hidden = false;
  }

  function ensureDrawerDOM() {
    if ($('#sd-drawer-dialog')) return $('#sd-drawer-dialog');
    var holder = document.createElement('div');
    holder.innerHTML =
      '<dialog id="sd-drawer-dialog" class="po-dialog sd-drawer" aria-labelledby="sd-drawer-title">' +
        '<div class="po-body">' +
          '<div class="wrap between g10">' +
            '<div class="wrap g10">' +
              '<h2 class="h1" id="sd-drawer-title">Studio Drawer · Image Gen &amp; Face-Lock</h2>' +
              '<span class="pill bg-yellow" id="sd-ctx-pill">Global Studio</span>' +
              '<span class="pill bg-white" id="sd-machine-pill">Checking runtime...</span>' +
            '</div>' +
            '<div class="wrap g8">' +
              '<a class="btn btn-sm bg-yellow" href="/canvas" data-page="canvas" id="sd-open-canvas-link">Open 2D Canvas</a>' +
              '<button type="button" class="btn btn-sm" id="sd-close-btn">Close Drawer</button>' +
            '</div>' +
          '</div>' +

          '<div class="banner bg-red-soft mono" id="sd-err-banner" hidden></div>' +
          '<div class="banner bg-green-soft" id="sd-info-banner" hidden></div>' +

          '<!-- Global Subject Shelf -->' +
          '<section class="flat bg-yellow-soft col g8" aria-label="Global Subject Shelf">' +
            '<div class="wrap between g8">' +
              '<div class="wrap g8">' +
                '<span class="h3">Global Subject Shelf</span>' +
                '<span class="small sub">Click a subject card to load front-face + full-body anchors for consistent outfit &amp; scene edits (locks identity without copying flat studio backdrops)</span>' +
              '</div>' +
              '<div class="wrap g6">' +
                '<button type="button" class="btn btn-sm bg-pink" id="sd-btn-seed-demo">Seed @Nova Subject</button>' +
                '<button type="button" class="btn btn-sm bg-white" id="sd-btn-toggle-new-subj">+ New Subject</button>' +
              '</div>' +
            '</div>' +
            '<div class="sd-subject-shelf" id="sd-subject-shelf"><span class="small sub">Loading global subjects...</span></div>' +
            '<form class="flat bg-white col g8" id="sd-new-subj-form" hidden>' +
              '<div class="po-fields">' +
                '<div class="field">' +
                  '<label class="lab-sm" for="sd-ns-name">Subject Short Name (generates @tag)</label>' +
                  '<input id="sd-ns-name" class="input" type="text" placeholder="e.g., Nova, Atlas"> ' +
                '</div>' +
                '<div class="field">' +
                  '<label class="lab-sm" for="sd-ns-desc">Identity Anchor Description (optional)</label>' +
                  '<input id="sd-ns-desc" class="input" type="text" placeholder="Young woman, shoulder-length dark hair, warm smile...">' +
                '</div>' +
              '</div>' +
              '<span class="small sub">Reference slots ① and ② below will be saved as anchor images for this subject.</span>' +
              '<div class="wrap g8">' +
                '<button type="submit" class="btn btn-sm bg-green">Save Global Subject</button>' +
                '<button type="button" class="btn btn-sm" id="sd-ns-cancel">Cancel</button>' +
              '</div>' +
            '</form>' +
          '</section>' +

          '<div class="sd-layout">' +
            '<!-- Left Column: Channel Switch, Ref Slots, @Prompt, Encoder/Size, Budget Approval Gate -->' +
            '<div class="sd-col">' +
              '<div class="col g6">' +
                '<span class="lab-sm">1. Generation Channel (isolated prompt templates)</span>' +
                '<div class="sd-channel-tabs" role="tablist">' +
                  '<button type="button" class="sd-channel-btn active" data-sd-channel="h3_image">' +
                    '<span class="strong">Primary Image Gen (Uses CCU)</span>' +
                    '<span class="small">Single-paragraph Picture+Subject compiler · auto-strips 16MP soft-skin tokens</span>' +
                  '</button>' +
                  '<button type="button" class="sd-channel-btn is-external" data-sd-channel="external_image">' +
                    '<span class="strong">External Single-Image Fallback (0 CCU)</span>' +
                    '<span class="small">Isolated external prompt template · one-click copy &amp; upload result</span>' +
                  '</button>' +
                '</div>' +
              '</div>' +

              '<!-- Ordered Reference Slots 1-3 -->' +
              '<div class="col g6">' +
                '<div class="wrap between g8">' +
                  '<span class="lab-sm">2. Ordered Reference Slots (① Face/First Frame · ② Full Body/Outfit · ③ Scene/Style)</span>' +
                  '<div class="wrap g6">' +
                    '<label class="btn btn-sm bg-white" for="sd-upload-file-inp">Upload Local Ref</label>' +
                    '<input id="sd-upload-file-inp" type="file" accept="image/*" hidden>' +
                  '</div>' +
                '</div>' +
                '<div class="ref-slots-grid" id="sd-ref-slots"></div>' +
              '</div>' +

              '<!-- @ Prompt + / Slash Commands -->' +
              '<div class="col g6">' +
                '<label class="lab-sm" for="sd-raw-prompt">3. Creative Prompt (type @ for capsule picker, or click / presets below)</label>' +
                '<div class="at-input-wrap" id="sd-at-wrap">' +
                  '<div class="at-capsules-row" id="sd-at-capsules"></div>' +
                  '<textarea id="sd-raw-prompt" class="textarea" rows="3" placeholder="e.g., Put @Nova in a beige knit cardigan smiling naturally in a bright produce market, 9:16 candid vertical portrait"></textarea>' +
                '</div>' +
                '<div class="slash-chip-bar" id="sd-slash-bar"></div>' +
              '</div>' +

              '<!-- Primary Image Gen Encoder & Size Presets -->' +
              '<div class="col g10" id="sd-img-options-box">' +
                '<div class="po-fields">' +
                  '<div class="field">' +
                    '<label class="lab-sm" for="sd-encoder-sel">Text Encoder Profile</label>' +
                    '<select id="sd-encoder-sel" class="select">' +
                      '<option value="shared_heretic_nvfp4">Shared Fast NVFP4 (Saves 20GB Download)</option>' +
                      '<option value="official_nvfp4">Official Comfy-Org NVFP4</option>' +
                    '</select>' +
                  '</div>' +
                  '<div class="field">' +
                    '<label class="lab-sm" for="sd-seed-count">Candidates per Batch</label>' +
                    '<select id="sd-seed-count" class="select">' +
                      '<option value="1">1 Image (Quick Portrait)</option>' +
                      '<option value="2">2 Images (Compare Stack)</option>' +
                      '<option value="4">4 Images (Multi-Seed Roll)</option>' +
                    '</select>' +
                  '</div>' +
                '</div>' +
                '<div class="col g6">' +
                  '<span class="lab-sm">Resolution Presets (32px aligned)</span>' +
                  '<div class="sd-size-grid" id="sd-size-grid"></div>' +
                '</div>' +
              '</div>' +

              '<!-- Prompt Compiler & Inspector -->' +
              '<div class="flat col g8">' +
                '<div class="wrap between g8">' +
                  '<span class="strong small" id="sd-compile-label">English Prompt Compiler (0 CCU)</span>' +
                  '<button type="button" class="btn btn-sm bg-blue-soft" id="sd-btn-compile">Compile &amp; Inspect Prompt</button>' +
                '</div>' +
                '<div id="sd-stripped-tags" class="wrap g6" hidden></div>' +
                '<details id="sd-compile-details">' +
                  '<summary>Expand to review or tweak compiled English prompt</summary>' +
                  '<div class="col g6">' +
                    '<textarea id="sd-compiled-prompt" class="textarea mono" rows="4" placeholder="Click Compile above to preview the compiled prompt, or leave blank to auto-compile on run..."></textarea>' +
                    '<div class="wrap g8">' +
                      '<button type="button" class="btn btn-sm" id="sd-btn-copy-compiled">Copy Prompt</button>' +
                    '</div>' +
                  '</div>' +
                '</details>' +
              '</div>' +

              '<!-- Channel A: Budget Approval Gate & Batch Run -->' +
              '<div class="card tight bg-yellow col g10" id="sd-approval-box">' +
                '<div class="wrap between g8">' +
                  '<span class="h3">Budget Approval Gate · Run Batch</span>' +
                  '<span class="small strong" id="sd-est-line">Est. ~<span class="num">3.5</span>' + T.estTag() + ' min · ~<span class="num">0.65</span>' + T.estTag() + ' CCU</span>' +
                '</div>' +
                '<div class="cap-input-row">' +
                  '<input id="sd-ccu-cap" class="input num-input" type="number" min="0.1" step="0.1" value="" placeholder="Required CCU cap (empty by default)">' +
                  '<button type="button" class="btn btn-sm bg-white" data-sd-cap-preset="1.5">Suggested 1.5 CCU</button>' +
                  '<button type="button" class="btn btn-sm bg-white" data-sd-cap-preset="3.0">3.0 CCU</button>' +
                '</div>' +
                '<div class="cap-warn-box" id="sd-over30-box" hidden>' +
                  '<span class="strong">Warning: Single-batch Image Gen CCU cap exceeds 30. Double-check before confirming!</span>' +
                  '<label class="check-row" for="sd-over30-chk">' +
                    '<input id="sd-over30-chk" type="checkbox">' +
                    '<span>I confirm this Image Gen batch CCU cap exceeds 30</span>' +
                  '</label>' +
                '</div>' +
                '<button type="button" class="btn bg-green" id="sd-btn-approve-run">Approve &amp; Run Image Batch</button>' +
                '<div class="flat bg-white small" id="sd-batch-live-box" hidden></div>' +
              '</div>' +

              '<!-- Channel B: External 0-CCU Single-Image Fallback Panel -->' +
              '<div class="card tight bg-blue-soft col g10" id="sd-external-box" hidden>' +
                '<span class="h3">External Fallback Channel (0 CCU · Import Result)</span>' +
                '<span class="small">Compiles an isolated standalone English prompt (preserving natural matte skin texture, 9:16 framing, and no-text/no-collage guards), strictly separated from the primary Image Gen template.</span>' +
                '<div class="wrap g8">' +
                  '<button type="button" class="btn bg-yellow" id="sd-btn-ext-compile-copy">Compile &amp; Copy External Prompt</button>' +
                  '<label class="btn bg-pink" for="sd-ext-upload-inp">Upload External Image</label>' +
                  '<input id="sd-ext-upload-inp" type="file" accept="image/*" hidden>' +
                '</div>' +
              '</div>' +
            '</div>' +

            '<!-- Right Column: Version-Folded Result Gallery + 0-CCU Utilities -->' +
            '<div class="sd-col">' +
              '<div class="card col g12">' +
                '<div class="wrap between g8">' +
                  '<span class="h2">Result Gallery &amp; Versions</span>' +
                  '<button type="button" class="btn btn-sm" id="sd-btn-refresh-assets">Refresh Gallery</button>' +
                '</div>' +
                '<div class="wrap between g8" id="sd-ver-header">' +
                  '<span class="small strong" id="sd-cur-asset-title">Select or generate an image</span>' +
                  '<div id="sd-ver-tabs-wrap"></div>' +
                '</div>' +

                '<!-- Neutral light-gray inspection stage -->' +
                '<div class="sd-stage-box" id="sd-stage-box">' +
                  '<span class="small sub">Neutral inspection frame · no image selected</span>' +
                '</div>' +
                '<div class="small sub" id="sd-cur-asset-meta"></div>' +

                '<!-- Primary asset actions & 0-CCU utilities -->' +
                '<div class="wrap g8" id="sd-asset-actions">' +
                  '<button type="button" class="btn btn-sm bg-yellow" id="sd-btn-star" disabled>★ Mark Final</button>' +
                  '<button type="button" class="btn btn-sm bg-green" id="sd-btn-apply-shot" hidden>Apply to Shot</button>' +
                  '<button type="button" class="btn btn-sm bg-white" id="sd-btn-use-as-ref" disabled>Use as ① Ref</button>' +
                  '<button type="button" class="btn btn-sm bg-yellow-soft" id="sd-btn-upload-drive" disabled>Upload to Drive</button>' +
                '</div>' +

                '<div class="flat bg-page col g8">' +
                  '<span class="lab-sm">0-CCU Local Lossless Tools</span>' +
                  '<div class="wrap g8">' +
                    '<select id="sd-split-mode-sel" class="select" style="width:auto;min-width:110px;height:38px;min-height:38px;padding:2px 8px;">' +
                      '<option value="2x2">2×2 Grid (4)</option>' +
                      '<option value="3x3">3×3 Grid (9)</option>' +
                    '</select>' +
                    '<button type="button" class="btn btn-sm bg-blue-soft" id="sd-btn-split-grid" disabled>0-CCU Split Grid</button>' +
                    '<button type="button" class="btn btn-sm bg-pink-soft" id="sd-btn-toggle-paste" disabled>Feathered Paste-Back</button>' +
                  '</div>' +

                  '<div id="sd-split-result-box" class="col g6" hidden></div>' +

                  '<div id="sd-paste-panel" class="flat bg-white col g8" hidden>' +
                    '<span class="strong small">Feathered Paste-Back to Base Image (0 CCU · Zero Background Drift)</span>' +
                    '<div class="field">' +
                      '<label class="lab-sm" for="sd-paste-orig-sel">Select Original Base Image</label>' +
                      '<select id="sd-paste-orig-sel" class="select"></select>' +
                    '</div>' +
                    '<div class="po-fields">' +
                      '<div class="field">' +
                        '<label class="lab-sm" for="sd-paste-bbox">Region x1,y1,x2,y2 (blank for full-frame align)</label>' +
                        '<input id="sd-paste-bbox" class="input" type="text" value="" placeholder="e.g., 240,180,1200,1400">' +
                      '</div>' +
                      '<div class="field">' +
                        '<label class="lab-sm" for="sd-paste-feather">Feather Radius (px)</label>' +
                        '<input id="sd-paste-feather" class="input num-input" type="number" min="0" max="128" value="16">' +
                      '</div>' +
                    '</div>' +
                    '<button type="button" class="btn btn-sm bg-green" id="sd-btn-exec-paste">Run Paste-Back &amp; Save Version</button>' +
                  '</div>' +
                '</div>' +

                '<!-- Version-folded Studio asset pool -->' +
                '<div class="col g6">' +
                  '<span class="lab-sm">Asset Pool (grouped by version)</span>' +
                  '<div class="picker-grid" id="sd-gallery-grid"></div>' +
                '</div>' +
              '</div>' +
            '</div>' +
          '</div>' +
        '</div>' +
      '</dialog>' +

      '<!-- Slot reference asset picker dialog -->' +
      '<dialog id="sd-slot-picker-dialog" class="po-dialog browse-dialog-wide" aria-labelledby="sd-sp-title">' +
        '<div class="po-body">' +
          '<div class="wrap between g8">' +
            '<h2 class="h2" id="sd-sp-title">Select Reference Image for Slot</h2>' +
            '<button type="button" class="btn btn-sm" id="sd-sp-close">Close</button>' +
          '</div>' +
          '<div class="picker-grid" id="sd-sp-grid"></div>' +
        '</div>' +
      '</dialog>';

    while (holder.firstElementChild) {
      document.body.appendChild(holder.firstElementChild);
    }
    bindDrawerEvents();
    T.fixLinks();
    return $('#sd-drawer-dialog');
  }

  function buildDrawerCandidates() {
    var out = [];
    (drawerState.subjects || []).forEach(function (sub) {
      out.push({
        kind: 'subject',
        subject_id: sub.subject_id,
        short_name: sub.short_name,
        at_tag: sub.at_tag || ('@' + sub.short_name),
        anchor_assets: sub.anchor_assets || [],
        role_label: 'Subject'
      });
    });
    drawerState.refSlots.forEach(function (slotAsset, idx) {
      if (!slotAsset) return;
      out.push(Object.assign({}, slotAsset, {
        kind: 'asset',
        slot_index: idx + 1,
        role_label: idx === 0 ? 'First / Face' : (idx === 1 ? 'Body / Outfit' : 'Scene / Style')
      }));
    });
    (drawerState.assets || []).forEach(function (a) {
      if (!a) return;
      out.push(Object.assign({}, a, {
        kind: 'asset',
        role_label: roleLabel(a.asset_usage_role, a.category)
      }));
    });
    return out;
  }

  function renderSubjectShelf() {
    var shelf = $('#sd-subject-shelf');
    if (!shelf) return;
    var list = drawerState.subjects || [];
    var hasNova = list.some(function (s) { return s && (s.short_name === 'Nova' || s.at_tag === '@Nova'); });
    var seedBtn = $('#sd-btn-seed-demo');
    if (seedBtn) {
      seedBtn.textContent = hasNova ? 'Verify @Nova Anchors' : 'Seed @Nova Subject';
    }
    if (!list.length) {
      shelf.innerHTML = '<span class="small sub">No global subjects yet. Click "Seed @Nova Subject" above to create the front-face + full-body + voice starter pack.</span>';
      return;
    }
    shelf.innerHTML = list.map(function (sub) {
      var anchs = Array.isArray(sub.anchor_assets) ? sub.anchor_assets : [];
      var avatars = anchs.slice(0, 2).map(function (a, i) {
        var u = assetThumbUrl(a);
        return '<span class="sd-subject-avatar">' +
          (u ? '<img src="' + esc(u) + '" alt="">' : esc(i === 0 ? 'F' : 'B')) +
        '</span>';
      }).join('');
      if (!avatars) avatars = '<span class="sd-subject-avatar">S</span>';
      var tag = sub.at_tag || ('@' + (sub.short_name || 'Subject'));
      var voiceBadge = (sub.default_voice_asset_id || sub.default_voice_asset) ? '<span class="tag bg-white">Voice</span>' : '';
      return '<button type="button" class="sd-subject-card" data-sd-pick-subject="' + esc(sub.subject_id) + '">' +
        '<div class="sd-subject-avatars">' + avatars + '</div>' +
        '<div class="col g4">' +
          '<div class="wrap g6"><span class="strong">' + esc(tag) + '</span>' + voiceBadge + '</div>' +
          '<span class="small sub">Load face + full-body anchors</span>' +
        '</div>' +
      '</button>';
    }).join('');
  }

  function renderRefSlots() {
    var box = $('#sd-ref-slots');
    if (!box) return;
    var slotTitles = ['First Frame / Face Anchor', 'Full Body / Outfit Ref', 'Scene / Style Ref'];
    box.innerHTML = [0, 1, 2].map(function (idx) {
      var a = drawerState.refSlots[idx];
      var numStr = circleBadge(idx);
      if (!a) {
        return '<div class="ref-slot-card is-empty">' +
          '<div class="ref-slot-head"><span class="ref-slot-num">' + esc(numStr) + '</span><span class="small sub">' + esc(slotTitles[idx]) + '</span></div>' +
          '<div class="ref-slot-thumb">Empty Slot</div>' +
          '<div class="ref-slot-acts">' +
            '<button type="button" class="btn btn-xs bg-white grow" data-sd-slot-pick="' + idx + '">Pick Asset</button>' +
          '</div>' +
        '</div>';
      }
      var u = assetThumbUrl(a);
      var name = assetDisplayName(a);
      return '<div class="ref-slot-card">' +
        '<div class="ref-slot-head">' +
          '<span class="ref-slot-num">' + esc(numStr) + '</span>' +
          '<span class="small strong path-text">' + esc(name) + '</span>' +
        '</div>' +
        '<div class="ref-slot-thumb">' +
          (u ? '<img src="' + esc(u) + '" alt="' + esc(name) + '">' : esc(name)) +
        '</div>' +
        '<div class="ref-slot-acts">' +
          '<button type="button" class="btn btn-xs" data-sd-slot-pick="' + idx + '">Swap</button>' +
          (idx > 0 ? '<button type="button" class="btn btn-xs" data-sd-slot-move="' + idx + '" data-dir="-1" title="Move left">◀</button>' : '') +
          (idx < 2 ? '<button type="button" class="btn btn-xs" data-sd-slot-move="' + idx + '" data-dir="1" title="Move right">▶</button>' : '') +
          '<button type="button" class="btn btn-xs bg-red-soft" data-sd-slot-clear="' + idx + '">×</button>' +
        '</div>' +
      '</div>';
    }).join('');
    if (drawerState.atCtrl) drawerState.atCtrl.refresh();
  }

  function renderSlashAndPresets() {
    var slashBar = $('#sd-slash-bar');
    if (slashBar) {
      slashBar.innerHTML = SLASH_COMMANDS.map(function (sc, i) {
        return '<button type="button" class="slash-chip" data-sd-slash="' + i + '">' + esc(sc.cmd) + '</button>';
      }).join('');
    }
    var sizeGrid = $('#sd-size-grid');
    if (sizeGrid) {
      var curKey = drawerState.width + 'x' + drawerState.height;
      sizeGrid.innerHTML = SIZE_PRESETS.map(function (sp) {
        var act = sp.key === curKey;
        return '<button type="button" class="sd-size-btn' + (act ? ' active' : '') + '" data-sd-size="' + esc(sp.key) + '">' +
          '<span class="strong num small">' + esc(sp.title) + '</span>' +
          '<span class="small sub">' + esc(sp.sub) + '</span>' +
        '</button>';
      }).join('');
    }
  }

  function renderChannelAndEstimate() {
    var ch = drawerState.channel;
    document.querySelectorAll('[data-sd-channel]').forEach(function (btn) {
      var k = btn.getAttribute('data-sd-channel');
      var cls = 'sd-channel-btn' + (k === 'external_image' ? ' is-external' : '') + (k === ch ? ' active' : '');
      btn.className = cls;
    });
    var imgOpts = $('#sd-img-options-box');
    var approvalBox = $('#sd-approval-box');
    var extBox = $('#sd-external-box');
    if (imgOpts) imgOpts.hidden = (ch !== 'h3_image');
    if (approvalBox) approvalBox.hidden = (ch !== 'h3_image');
    if (extBox) extBox.hidden = (ch !== 'external_image');

    var compObj = drawerState.compiledByChannel[ch] || { prompt: '', stripped: [], warnings: [] };
    var compTa = $('#sd-compiled-prompt');
    if (compTa && document.activeElement !== compTa) {
      compTa.value = compObj.prompt || '';
    }
    var stripBox = $('#sd-stripped-tags');
    if (stripBox) {
      var terms = Array.isArray(compObj.stripped) ? compObj.stripped : [];
      if (terms.length) {
        stripBox.innerHTML = '<span class="tag bg-green-soft">Auto-stripped 16MP forbidden terms: ' + esc(terms.join(', ')) + '</span>';
        stripBox.hidden = false;
      } else {
        stripBox.hidden = true;
        stripBox.innerHTML = '';
      }
    }

    // Runtime & cost estimate line
    var ps = drawerState.powerState || {};
    var tk = ps.takeover && ps.takeover.takeover_active ? ps.takeover : null;
    var mp = $('#sd-machine-pill');
    if (mp) {
      if (tk) {
        mp.className = 'pill bg-green';
        mp.textContent = 'Hot Runtime Online: ' + (tk.session_name || 'G4') + ' (instant reuse)';
      } else {
        mp.className = 'pill bg-white';
        mp.textContent = 'Runtime Offline (auto-boots G4 on run)';
      }
    }

    var mpixels = (drawerState.width * drawerState.height) / 1000000;
    var perSeedMin = mpixels > 10 ? 1.8 : 0.8;
    var bootMin = tk ? 0.4 : 4.5;
    var estMin = Math.round((bootMin + perSeedMin * drawerState.seedCount) * 10) / 10;
    var estCcu = Math.round((estMin / 60 * 10.05) * 100) / 100;
    T.setHTML('#sd-est-line',
      'Est. ~<span class="num">' + esc(T.num(estMin, 1)) + '</span>' + T.estTag() + ' min · ~<span class="num">' + esc(T.num(estCcu, 2)) + '</span>' + T.estTag() + ' CCU' +
      (tk ? ' (hot reuse)' : ' (incl. cold boot)'));

    // Live batch progress
    var liveBox = $('#sd-batch-live-box');
    var ab = drawerState.activeBatch;
    if (liveBox) {
      if (ab) {
        var bst = String(ab.status || '').toLowerCase();
        var spin = bst === 'running' ? '<span class="spin" aria-hidden="true"></span> ' : '';
        liveBox.innerHTML = spin + '<span class="strong">Latest Batch ' + esc(ab.batch_id || ab.id || '') + ': ' + esc(ab.status || '') + '</span>' +
          (ab.completed_count !== undefined && ab.total_count !== undefined ? (' · Progress ' + esc(ab.completed_count) + '/' + esc(ab.total_count)) : '') +
          (ab.error ? (' · <span class="mono">' + esc(ab.error) + '</span>') : '');
        liveBox.hidden = false;
      } else {
        liveBox.hidden = true;
      }
    }

    updateDrawerRunBtnState();
  }

  function updateDrawerRunBtnState() {
    var capInp = $('#sd-ccu-cap');
    var o30Box = $('#sd-over30-box');
    var o30Chk = $('#sd-over30-chk');
    var runBtn = $('#sd-btn-approve-run');
    if (!capInp || !runBtn) return;
    var raw = String(capInp.value || '').trim();
    var cap = Number(raw);
    var over30 = !isNaN(cap) && cap > 30;
    if (o30Box) o30Box.hidden = !over30;
    if (!over30 && o30Chk) o30Chk.checked = false;

    var okCap = raw !== '' && !isNaN(cap) && cap > 0;
    var ok30 = !over30 || !!(o30Chk && o30Chk.checked);
    runBtn.disabled = drawerState.busyRun || !okCap || !ok30;
    if (drawerState.busyRun) {
      runBtn.innerHTML = '<span class="spin" aria-hidden="true"></span>Submitting batch and starting run...';
    } else if (!okCap) {
      runBtn.textContent = 'Enter a CCU cap above to approve & run';
    } else {
      var tk = drawerState.powerState && drawerState.powerState.takeover && drawerState.powerState.takeover.takeover_active;
      runBtn.textContent = tk
        ? ('Approve ' + raw + ' CCU Cap · Render Now (Hot)')
        : ('Approve ' + raw + ' CCU Cap · Boot & Render');
    }
  }

  // Group assets by version_group_id for horizontal version folding
  function buildVersionGroups(assetsList) {
    var groupsMap = {};
    var order = [];
    (assetsList || []).forEach(function (a) {
      if (!a) return;
      var cat = String(a.category || '').toLowerCase();
      if (cat === 'voice' || cat === 'shot_raw' || cat === 'delivery_9x16' || cat === 'preview') return;
      var gid = a.version_group_id || ('single_' + (a.asset_id || a.id));
      if (!groupsMap[gid]) {
        groupsMap[gid] = [];
        order.push(gid);
      }
      groupsMap[gid].push(a);
    });
    return order.map(function (gid) {
      var vers = groupsMap[gid].slice().sort(function (x, y) {
        return Number(x.version_num || 1) - Number(y.version_num || 1);
      });
      var head = vers[vers.length - 1];
      for (var i = 0; i < vers.length; i++) {
        if (vers[i].is_starred) { head = vers[i]; break; }
      }
      return {
        group_id: gid,
        versions: vers,
        head: head
      };
    });
  }

  function renderGalleryAndStage() {
    var groups = buildVersionGroups(drawerState.assets);
    var cur = findAsset(drawerState.selectedAssetId);
    if (!cur && groups.length && groups[0].head) {
      cur = groups[0].head;
      drawerState.selectedAssetId = String(cur.asset_id || cur.id);
    }

    var stageBox = $('#sd-stage-box');
    var titleEl = $('#sd-cur-asset-title');
    var verWrap = $('#sd-ver-tabs-wrap');
    var metaEl = $('#sd-cur-asset-meta');
    var starBtn = $('#sd-btn-star');
    var applyBtn = $('#sd-btn-apply-shot');
    var useRefBtn = $('#sd-btn-use-as-ref');
    var driveBtn = $('#sd-btn-upload-drive');
    var splitBtn = $('#sd-btn-split-grid');
    var pasteToggleBtn = $('#sd-btn-toggle-paste');

    var canApply = typeof (drawerState.openOpts && drawerState.openOpts.onApplyAsset) === 'function';
    if (applyBtn) {
      applyBtn.hidden = !canApply;
      applyBtn.textContent = (drawerState.openOpts && drawerState.openOpts.applyLabel) || 'Apply to Shot';
      applyBtn.disabled = !cur;
    }

    if (!cur) {
      if (titleEl) titleEl.textContent = 'No generated or uploaded images yet';
      if (verWrap) verWrap.innerHTML = '';
      if (stageBox) {
        stageBox.className = 'sd-stage-box';
        stageBox.innerHTML = '<span class="small sub">Neutral inspection frame · generate or upload an image to preview</span>';
      }
      if (metaEl) metaEl.textContent = '';
      [starBtn, useRefBtn, driveBtn, splitBtn, pasteToggleBtn].forEach(function (b) { if (b) b.disabled = true; });
    } else {
      var curId = String(cur.asset_id || cur.id);
      var curGroup = null;
      for (var g = 0; g < groups.length; g++) {
        if (groups[g].versions.some(function (v) { return String(v.asset_id || v.id) === curId; })) {
          curGroup = groups[g];
          break;
        }
      }
      var vers = curGroup ? curGroup.versions : (Array.isArray(cur.versions) && cur.versions.length ? cur.versions : [cur]);
      if (titleEl) titleEl.textContent = assetDisplayName(cur) + (cur.is_starred ? ' ★ Final' : '');
      if (verWrap) verWrap.innerHTML = renderVersionFoldHTML(vers, curId, 'data-sd-ver-id');

      var imgUrl = assetThumbUrl(cur);
      var w = (cur.media_meta && cur.media_meta.width) || cur.width || 0;
      var h = (cur.media_meta && cur.media_meta.height) || cur.height || 0;
      var isSq = w > 0 && h > 0 && Math.abs(w - h) < 64;
      if (stageBox) {
        stageBox.className = 'sd-stage-box' + (isSq ? ' is-square' : '');
        stageBox.innerHTML = imgUrl
          ? '<img src="' + esc(imgUrl) + '" alt="' + esc(assetDisplayName(cur)) + '">'
          : '<span class="small">' + esc(assetDisplayName(cur)) + '</span>';
      }
      var mParts = [];
      if (w && h) mParts.push(w + '×' + h);
      if (cur.version_num) mParts.push('Version v' + cur.version_num);
      if (cur.sync_status) mParts.push((DRV ? DRV.syncBadgeMeta(cur.sync_status, cur.checksum_algo).text : cur.sync_status));
      if (metaEl) metaEl.textContent = mParts.join(' · ');

      if (starBtn) {
        starBtn.disabled = drawerState.busyTool;
        starBtn.textContent = cur.is_starred ? '★ Final Version' : '★ Mark Final';
      }
      [useRefBtn, driveBtn, splitBtn, pasteToggleBtn].forEach(function (b) {
        if (b) b.disabled = drawerState.busyTool;
      });
    }

    // Paste-back base image dropdown
    var origSel = $('#sd-paste-orig-sel');
    if (origSel) {
      var imgAssets = (drawerState.assets || []).filter(function (a) {
        return a && (!cur || String(a.asset_id || a.id) !== String(cur.asset_id || cur.id));
      });
      origSel.innerHTML = imgAssets.length
        ? imgAssets.map(function (a) {
            return '<option value="' + esc(a.asset_id || a.id) + '">' + esc(assetDisplayName(a)) + '</option>';
          }).join('')
        : '<option value="">Prepare at least 2 images (base image + local edit)</option>';
    }

    // Grid split children preview
    var splitBox = $('#sd-split-result-box');
    if (splitBox) {
      if (drawerState.splitChildren && drawerState.splitChildren.length) {
        splitBox.innerHTML = '<span class="small strong">0-CCU split produced ' + drawerState.splitChildren.length + ' tiles (click to inspect):</span>' +
          '<div class="sd-split-children">' +
            drawerState.splitChildren.map(function (ch, idx) {
              var cu = assetThumbUrl(ch);
              var cid = ch.asset_id || ch.id || '';
              return '<button type="button" class="sd-split-child" data-sd-select-asset="' + esc(cid) + '">' +
                (cu ? '<img src="' + esc(cu) + '" alt="">' : '') +
                '<span>#' + (idx + 1) + '</span>' +
              '</button>';
            }).join('') +
          '</div>';
        splitBox.hidden = false;
      } else {
        splitBox.hidden = true;
        splitBox.innerHTML = '';
      }
    }

    // Bottom version-folded asset pool
    var grid = $('#sd-gallery-grid');
    if (grid) {
      if (!groups.length) {
        grid.innerHTML = '<div class="empty small">No image assets yet</div>';
      } else {
        grid.innerHTML = groups.map(function (grp) {
          var a = grp.head;
          var aid = String(a.asset_id || a.id || '');
          var isSel = cur && String(cur.asset_id || cur.id) === aid;
          var u = assetThumbUrl(a);
          var verCnt = grp.versions.length;
          return '<button type="button" class="picker-card' + (isSel ? ' is-selected' : '') + '" data-sd-select-asset="' + esc(aid) + '">' +
            '<div class="picker-card-thumb">' +
              (u ? '<img src="' + esc(u) + '" alt="" loading="lazy">' : '<span class="small">Img</span>') +
            '</div>' +
            '<span class="small strong path-text">' + esc(assetDisplayName(a)) + (a.is_starred ? ' ★' : '') + '</span>' +
            (verCnt > 1 ? '<span class="tag bg-yellow-soft">' + verCnt + ' vers (v' + (a.version_num || verCnt) + ')</span>' : '') +
          '</button>';
        }).join('');
      }
    }
  }

  function refreshDrawerData() {
    var tid = (drawerState.openOpts && drawerState.openOpts.taskId) || '';
    var qs = tid ? ('?task_id=' + encodeURIComponent(tid)) : '';
    var pSubj = T.api('/api/studio/subjects').then(function (d) {
      drawerState.subjects = (d && Array.isArray(d.subjects)) ? d.subjects : (Array.isArray(d) ? d : []);
    }, function () {});

    var pAssets = T.api('/api/studio/assets' + qs).then(function (d) {
      drawerState.assets = (d && Array.isArray(d.assets)) ? d.assets : (Array.isArray(d) ? d : []);
      if (d && Array.isArray(d.subjects) && d.subjects.length) {
        drawerState.subjects = d.subjects;
      }
    }, function () {});

    var pBatches = T.api('/api/studio/batches' + qs).then(function (d) {
      drawerState.batches = (d && Array.isArray(d.batches)) ? d.batches : [];
      drawerState.activeBatch = (d && d.active_batch) || drawerState.batches[0] || null;
    }, function () {});

    var pPower = T.api('/api/power/state').then(function (p) {
      drawerState.powerState = p;
    }, function () {});

    return Promise.all([pSubj, pAssets, pBatches, pPower]).then(function () {
      renderSubjectShelf();
      renderRefSlots();
      renderChannelAndEstimate();
      renderGalleryAndStage();
      syncDrawerPoll();
    });
  }

  function syncDrawerPoll() {
    var dlg = $('#sd-drawer-dialog');
    var running = !!(dlg && dlg.open && drawerState.activeBatch && drawerState.activeBatch.status === 'running');
    if (running && !drawerState.pollTimer && !T.isStub) {
      drawerState.pollTimer = setInterval(function () {
        refreshDrawerData();
      }, 2500);
    } else if (!running && drawerState.pollTimer) {
      clearInterval(drawerState.pollTimer);
      drawerState.pollTimer = null;
    }
  }

  function compileCurrentPrompt(openDetails) {
    var rawPrompt = ($('#sd-raw-prompt') && $('#sd-raw-prompt').value || '').trim();
    if (!rawPrompt) {
      showDrawerErr('Enter a creative prompt first (e.g., Put @Nova in a casual outfit smiling in daylight).');
      return Promise.reject(new Error('empty_prompt'));
    }
    showDrawerErr('');
    var ch = drawerState.channel;
    var btn = $('#sd-btn-compile');
    drawerState.busyCompile = true;
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Compiling...';
    }
    var refAssetIds = drawerState.refSlots.filter(Boolean).map(function (a) { return a.asset_id || a.id; }).filter(Boolean);
    var atRefsPayload = (drawerState.atRefs || []).map(function (r) {
      return { tag: r.tag, kind: r.kind, id: r.id, role: r.role };
    });
    return T.api('/api/studio/compile-prompt', {
      method: 'POST',
      body: {
        target: ch,
        raw_prompt: rawPrompt,
        at_refs: atRefsPayload,
        ref_asset_ids: refAssetIds,
        task_id: (drawerState.openOpts && drawerState.openOpts.taskId) || 'studio_workspace',
        width: drawerState.width,
        height: drawerState.height
      }
    }).then(function (res) {
      var cp = (res && res.compiled_prompt) || '';
      drawerState.compiledByChannel[ch] = {
        prompt: cp,
        stripped: (res && res.stripped_forbidden_terms) || [],
        warnings: (res && res.warnings) || [],
        backend: (res && res.compiler_backend) || ''
      };
      var compTa = $('#sd-compiled-prompt');
      if (compTa) compTa.value = cp;
      if (openDetails && $('#sd-compile-details')) {
        $('#sd-compile-details').open = true;
      }
      renderChannelAndEstimate();
      return cp;
    }, function (e) {
      showDrawerErr('Prompt compilation failed: ' + (e && e.message ? e.message : String(e)));
      throw e;
    }).finally(function () {
      drawerState.busyCompile = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = 'Compile & Inspect Prompt';
      }
    });
  }

  function uploadStudioAssetFile(fileObj, extraRole) {
    if (!fileObj) return Promise.resolve(null);
    showDrawerErr('');
    var tid = (drawerState.openOpts && drawerState.openOpts.taskId) || 'studio_workspace';
    if (T.isStub) {
      showDrawerInfo('Offline demo mode: simulated upload of ' + fileObj.name);
      return Promise.resolve(null);
    }
    var fd = new FormData();
    fd.append('file', fileObj);
    fd.append('task_id', tid);
    fd.append('category', 'portrait');
    if (extraRole) fd.append('asset_usage_role', extraRole);
    return fetch('/api/studio/assets/upload', {
      method: 'POST',
      headers: { 'Accept': 'application/json', 'X-Colab-Panel': '1' },
      body: fd,
      cache: 'no-store'
    }).then(function (r) {
      return r.text().then(function (txt) {
        var parsed = null;
        try { parsed = txt ? JSON.parse(txt) : null; } catch (_) {}
        if (!r.ok || (parsed && parsed.error)) {
          var msg = (parsed && (parsed.error || parsed.detail || parsed.message)) || ('HTTP ' + r.status);
          if (typeof msg !== 'string') msg = JSON.stringify(msg);
          throw new Error(msg);
        }
        return (parsed && parsed.asset) || parsed;
      });
    }).then(function (asset) {
      if (asset && (asset.asset_id || asset.id)) {
        drawerState.selectedAssetId = String(asset.asset_id || asset.id);
        for (var i = 0; i < 3; i++) {
          if (!drawerState.refSlots[i]) {
            drawerState.refSlots[i] = asset;
            break;
          }
        }
      }
      showDrawerInfo('Image added to Studio asset pool.');
      if (drawerState.openOpts && drawerState.openOpts.onAssetsChanged) {
        drawerState.openOpts.onAssetsChanged(asset);
      }
      return refreshDrawerData();
    }, function (e) {
      showDrawerErr('Failed to upload reference image: ' + (e && e.message ? e.message : String(e)));
      return null;
    });
  }

  function approveAndRunStudioBatch() {
    if (drawerState.busyRun) return;
    var rawPrompt = ($('#sd-raw-prompt') && $('#sd-raw-prompt').value || '').trim();
    if (!rawPrompt) {
      showDrawerErr('Enter a creative prompt first.');
      return;
    }
    var capRaw = String(($('#sd-ccu-cap') && $('#sd-ccu-cap').value) || '').trim();
    var capVal = Number(capRaw);
    if (!capRaw || isNaN(capVal) || capVal <= 0) {
      showDrawerErr('Enter a batch CCU cap greater than 0 (Budget Approval Gate required).');
      if ($('#sd-ccu-cap')) $('#sd-ccu-cap').focus();
      return;
    }
    var over30 = capVal > 30;
    var over30Confirmed = !!($('#sd-over30-chk') && $('#sd-over30-chk').checked);
    if (over30 && !over30Confirmed) {
      showDrawerErr('CCU cap exceeds 30. Check the confirmation checkbox first.');
      return;
    }

    showDrawerErr('');
    showDrawerInfo('');
    drawerState.busyRun = true;
    updateDrawerRunBtnState();

    var curCompiled = ($('#sd-compiled-prompt') && $('#sd-compiled-prompt').value || '').trim();
    var ensureCompile = curCompiled ? Promise.resolve(curCompiled) : compileCurrentPrompt(false);

    ensureCompile.then(function (compiledText) {
      var seeds = [];
      var baseSeed = Math.floor(Date.now() / 1000) % 100000000 + 20260000;
      for (var i = 0; i < drawerState.seedCount; i++) seeds.push(baseSeed + i);

      var refIds = drawerState.refSlots.filter(Boolean).map(function (a) { return a.asset_id || a.id; }).filter(Boolean);
      var curSelected = findAsset(drawerState.selectedAssetId);
      var vGroupId = (drawerState.openOpts && drawerState.openOpts.versionGroupId) || (curSelected && curSelected.version_group_id) || undefined;

      return T.api('/api/studio/batches', {
        method: 'POST',
        body: {
          title: rawPrompt.slice(0, 36),
          task_id: (drawerState.openOpts && drawerState.openOpts.taskId) || 'studio_workspace',
          canvas_id: (drawerState.openOpts && drawerState.openOpts.canvasId) || undefined,
          canvas_node_id: (drawerState.openOpts && drawerState.openOpts.canvasNodeId) || undefined,
          encoder_profile: drawerState.encoderProfile,
          max_minutes: 30,
          items: [{
            raw_prompt: rawPrompt,
            compiled_prompt: compiledText,
            at_refs: drawerState.atRefs || [],
            ref_asset_ids: refIds,
            width: drawerState.width,
            height: drawerState.height,
            seeds: seeds,
            version_group_id: vGroupId
          }]
        }
      });
    }).then(function (createRes) {
      var batch = (createRes && createRes.batch) || createRes;
      var bid = batch && (batch.batch_id || batch.id);
      if (!bid) throw new Error('Missing batch_id in response');
      return T.api('/api/studio/batches/' + encodeURIComponent(bid) + '/approve', {
        method: 'POST',
        body: { ccu_cap: capVal, confirmed_over_30: over30Confirmed }
      }).then(function () {
        return T.api('/api/studio/batches/' + encodeURIComponent(bid) + '/run', {
          method: 'POST',
          body: { reuse_session: true }
        });
      });
    }).then(function (runRes) {
      drawerState.busyRun = false;
      if ($('#sd-ccu-cap')) $('#sd-ccu-cap').value = '';
      if ($('#sd-over30-chk')) $('#sd-over30-chk').checked = false;
      var b = (runRes && runRes.batch) || null;
      if (b) drawerState.activeBatch = b;
      var outAssets = (b && Array.isArray(b.output_assets) && b.output_assets) || (runRes && runRes.output_assets) || [];
      if (outAssets[0] && (outAssets[0].asset_id || outAssets[0].id)) {
        drawerState.selectedAssetId = String(outAssets[0].asset_id || outAssets[0].id);
      }
      showDrawerInfo('Image batch approved and started. Outputs will appear in the version gallery on the right.');
      if (drawerState.openOpts && drawerState.openOpts.onAssetsChanged) {
        drawerState.openOpts.onAssetsChanged();
      }
      return refreshDrawerData();
    }).catch(function (e) {
      drawerState.busyRun = false;
      if (e && e.message !== 'empty_prompt') {
        showDrawerErr('Batch approval or run failed: ' + (e && e.message ? e.message : String(e)));
      }
      updateDrawerRunBtnState();
    });
  }

  function openSlotPicker(slotIdx) {
    drawerState.pickerSlotIdx = slotIdx;
    var dlg = $('#sd-slot-picker-dialog');
    var grid = $('#sd-sp-grid');
    if (!dlg || !grid) return;
    var groups = buildVersionGroups(drawerState.assets);
    var all = groups.map(function (g) { return g.head; });
    if (!all.length) {
      grid.innerHTML = '<div class="empty">No images in the asset pool yet. Upload a local reference or click "Seed @Nova Subject".</div>';
    } else {
      grid.innerHTML = all.map(function (a) {
        var aid = String(a.asset_id || a.id || '');
        var u = assetThumbUrl(a);
        return '<button type="button" class="picker-card" data-sd-sp-pick="' + esc(aid) + '">' +
          '<div class="picker-card-thumb">' + (u ? '<img src="' + esc(u) + '" alt="">' : 'Img') + '</div>' +
          '<span class="small strong path-text">' + esc(assetDisplayName(a)) + '</span>' +
        '</button>';
      }).join('');
    }
    if (!dlg.open) dlg.showModal();
  }

  function bindDrawerEvents() {
    var dlg = $('#sd-drawer-dialog');
    if (!dlg || drawerState.initialized) return;
    drawerState.initialized = true;

    drawerState.atCtrl = attachAtMention($('#sd-raw-prompt'), buildDrawerCandidates, {
      capsulesContainer: $('#sd-at-capsules'),
      onRefsChange: function (refs) { drawerState.atRefs = refs; },
      onPickCandidate: function (rawCand) {
        if (rawCand && rawCand.subject_id && Array.isArray(rawCand.anchor_assets)) {
          rawCand.anchor_assets.slice(0, 2).forEach(function (a, i) {
            drawerState.refSlots[i] = a;
          });
          renderRefSlots();
        } else if (rawCand && (rawCand.asset_id || rawCand.id)) {
          var exists = drawerState.refSlots.some(function (s) { return s && String(s.asset_id || s.id) === String(rawCand.asset_id || rawCand.id); });
          if (!exists) {
            for (var i = 0; i < 3; i++) {
              if (!drawerState.refSlots[i]) { drawerState.refSlots[i] = rawCand; break; }
            }
            renderRefSlots();
          }
        }
      }
    });

    $('#sd-close-btn').addEventListener('click', function () { dlg.close(); });
    dlg.addEventListener('close', function () {
      dlg.returnValue = '';
      if (drawerState.pollTimer) {
        clearInterval(drawerState.pollTimer);
        drawerState.pollTimer = null;
      }
    });

    // Seed demo subject @Nova
    $('#sd-btn-seed-demo').addEventListener('click', function () {
      var btn = $('#sd-btn-seed-demo');
      btn.disabled = true;
      showDrawerErr('');
      T.api('/api/studio/subjects/seed-demo', { method: 'POST', body: {} }).then(function (res) {
        var subj = (res && res.subject) || null;
        showDrawerInfo('Global subject @Nova is ready (with face + full-body anchors and background-safe face-lock rules).');
        return refreshDrawerData().then(function () {
          if (subj) applySubjectToDrawer(subj);
        });
      }, function (e) {
        showDrawerErr('Failed to seed @Nova: ' + (e && e.message ? e.message : String(e)));
      }).finally(function () {
        btn.disabled = false;
      });
    });

    // New subject form
    $('#sd-btn-toggle-new-subj').addEventListener('click', function () {
      var f = $('#sd-new-subj-form');
      if (f) f.hidden = !f.hidden;
    });
    $('#sd-ns-cancel').addEventListener('click', function () {
      $('#sd-new-subj-form').hidden = true;
    });
    $('#sd-new-subj-form').addEventListener('submit', function (ev) {
      ev.preventDefault();
      var sName = ($('#sd-ns-name').value || '').trim().replace(/^@/, '');
      if (!sName) { showDrawerErr('Enter a subject short name.'); return; }
      var anchIds = drawerState.refSlots.slice(0, 2).filter(Boolean).map(function (a) { return a.asset_id || a.id; }).filter(Boolean);
      T.api('/api/studio/subjects', {
        method: 'POST',
        body: {
          short_name: sName,
          subject_type: 'person',
          anchor_asset_ids: anchIds,
          identity_desc_en: ($('#sd-ns-desc').value || '').trim()
        }
      }).then(function () {
        $('#sd-ns-name').value = '';
        $('#sd-ns-desc').value = '';
        $('#sd-new-subj-form').hidden = true;
        showDrawerInfo('Created global subject @' + sName + '.');
        refreshDrawerData();
      }, function (e) {
        showDrawerErr('Failed to create subject: ' + (e && e.message ? e.message : String(e)));
      });
    });

    // Local ref upload & external fallback upload
    $('#sd-upload-file-inp').addEventListener('change', function (ev) {
      var f = ev.target.files && ev.target.files[0];
      ev.target.value = '';
      if (f) uploadStudioAssetFile(f, 'portrait');
    });
    $('#sd-ext-upload-inp').addEventListener('change', function (ev) {
      var f = ev.target.files && ev.target.files[0];
      ev.target.value = '';
      if (f) uploadStudioAssetFile(f, 'first_frame');
    });

    // Encoder & candidate count
    $('#sd-encoder-sel').addEventListener('change', function (ev) {
      drawerState.encoderProfile = ev.target.value || 'shared_heretic_nvfp4';
    });
    $('#sd-seed-count').addEventListener('change', function (ev) {
      drawerState.seedCount = parseInt(ev.target.value, 10) || 1;
      renderChannelAndEstimate();
    });

    // Compile & copy
    $('#sd-btn-compile').addEventListener('click', function () {
      compileCurrentPrompt(true).catch(function () {});
    });
    $('#sd-compiled-prompt').addEventListener('input', function (ev) {
      var ch = drawerState.channel;
      if (drawerState.compiledByChannel[ch]) {
        drawerState.compiledByChannel[ch].prompt = ev.target.value;
      }
    });
    $('#sd-btn-copy-compiled').addEventListener('click', function () {
      var txt = ($('#sd-compiled-prompt').value || '').trim();
      if (txt && DRV) DRV.copyText(txt, $('#sd-btn-copy-compiled'));
    });
    $('#sd-btn-ext-compile-copy').addEventListener('click', function () {
      compileCurrentPrompt(true).then(function (cp) {
        if (cp && DRV) DRV.copyText(cp, $('#sd-btn-ext-compile-copy'));
        showDrawerInfo('Compiled and copied standalone external prompt (0 CCU).');
      }).catch(function () {});
    });

    // Budget Approval Gate input & run
    $('#sd-ccu-cap').addEventListener('input', updateDrawerRunBtnState);
    $('#sd-over30-chk').addEventListener('change', updateDrawerRunBtnState);
    $('#sd-btn-approve-run').addEventListener('click', approveAndRunStudioBatch);
    $('#sd-btn-refresh-assets').addEventListener('click', refreshDrawerData);

    // Right column actions: Star / Apply / Use as Ref / Drive Upload / Grid Split / Paste-Back
    $('#sd-btn-star').addEventListener('click', function () {
      var cur = findAsset(drawerState.selectedAssetId);
      if (!cur) return;
      var aid = cur.asset_id || cur.id;
      drawerState.busyTool = true;
      renderGalleryAndStage();
      T.api('/api/studio/assets/' + encodeURIComponent(aid) + '/star', {
        method: 'POST',
        body: { starred: true, exclusive: true }
      }).then(function () {
        drawerState.busyTool = false;
        showDrawerInfo('Marked version as ★ Final.');
        if (drawerState.openOpts && drawerState.openOpts.onAssetsChanged) drawerState.openOpts.onAssetsChanged();
        refreshDrawerData();
      }, function (e) {
        drawerState.busyTool = false;
        showDrawerErr('Failed to mark final: ' + (e && e.message ? e.message : String(e)));
        renderGalleryAndStage();
      });
    });

    $('#sd-btn-apply-shot').addEventListener('click', function () {
      var cur = findAsset(drawerState.selectedAssetId);
      if (!cur) return;
      if (drawerState.openOpts && typeof drawerState.openOpts.onApplyAsset === 'function') {
        drawerState.openOpts.onApplyAsset(cur, drawerState.openOpts);
        dlg.close();
      }
    });

    $('#sd-btn-use-as-ref').addEventListener('click', function () {
      var cur = findAsset(drawerState.selectedAssetId);
      if (!cur) return;
      drawerState.refSlots[0] = cur;
      renderRefSlots();
      showDrawerInfo('Loaded into slot ①. Enter an edit prompt to run a derived variation or outfit swap.');
    });

    $('#sd-btn-upload-drive').addEventListener('click', function () {
      var cur = findAsset(drawerState.selectedAssetId);
      if (!cur || !DRV) return;
      var aid = cur.asset_id || cur.id;
      var tid = cur.task_id || (drawerState.openOpts && drawerState.openOpts.taskId) || 'studio_workspace';
      DRV.upload({ asset_id: aid, task_id: tid }, {
        button: $('#sd-btn-upload-drive'),
        taskId: tid,
        onInfo: function (m) { showDrawerInfo(m); },
        onError: function (m) { showDrawerErr(m); },
        onRefresh: refreshDrawerData
      });
    });

    $('#sd-btn-split-grid').addEventListener('click', function () {
      var cur = findAsset(drawerState.selectedAssetId);
      if (!cur) return;
      var gridMode = $('#sd-split-mode-sel').value || '2x2';
      drawerState.busyTool = true;
      renderGalleryAndStage();
      T.api('/api/studio/split-grid', {
        method: 'POST',
        body: {
          asset_id: cur.asset_id || cur.id,
          grid: gridMode,
          task_id: (drawerState.openOpts && drawerState.openOpts.taskId) || cur.task_id || 'studio_workspace'
        }
      }).then(function (res) {
        drawerState.busyTool = false;
        drawerState.splitChildren = (res && Array.isArray(res.children)) ? res.children : [];
        if (drawerState.splitChildren[0]) {
          drawerState.selectedAssetId = String(drawerState.splitChildren[0].asset_id || drawerState.splitChildren[0].id);
        }
        showDrawerInfo('0-CCU ' + gridMode + ' grid split complete — saved ' + drawerState.splitChildren.length + ' individual assets.');
        if (drawerState.openOpts && drawerState.openOpts.onAssetsChanged) drawerState.openOpts.onAssetsChanged();
        refreshDrawerData();
      }, function (e) {
        drawerState.busyTool = false;
        showDrawerErr('Grid split failed: ' + (e && e.message ? e.message : String(e)));
        renderGalleryAndStage();
      });
    });

    $('#sd-btn-toggle-paste').addEventListener('click', function () {
      var p = $('#sd-paste-panel');
      if (p) p.hidden = !p.hidden;
    });

    $('#sd-btn-exec-paste').addEventListener('click', function () {
      var cur = findAsset(drawerState.selectedAssetId);
      var origId = $('#sd-paste-orig-sel').value;
      if (!cur || !origId) {
        showDrawerErr('Select an original base image and a locally edited image first.');
        return;
      }
      var bboxRaw = ($('#sd-paste-bbox').value || '').trim();
      var bbox = undefined;
      if (bboxRaw) {
        var nums = bboxRaw.split(',').map(function (x) { return parseInt(x.trim(), 10); });
        if (nums.length === 4 && nums.every(function (n) { return !isNaN(n); })) {
          bbox = nums;
        } else {
          showDrawerErr('Paste region must be 4 integers (x1,y1,x2,y2), or leave blank for full-frame alignment.');
          return;
        }
      }
      var feather = parseInt($('#sd-paste-feather').value, 10);
      if (isNaN(feather) || feather < 0) feather = 16;

      drawerState.busyTool = true;
      renderGalleryAndStage();
      T.api('/api/studio/paste-back', {
        method: 'POST',
        body: {
          orig_asset_id: origId,
          edited_asset_id: cur.asset_id || cur.id,
          bbox: bbox,
          feather_radius: feather,
          task_id: (drawerState.openOpts && drawerState.openOpts.taskId) || cur.task_id || 'studio_workspace'
        }
      }).then(function (res) {
        drawerState.busyTool = false;
        var outAsset = res && res.asset;
        if (outAsset && (outAsset.asset_id || outAsset.id)) {
          drawerState.selectedAssetId = String(outAsset.asset_id || outAsset.id);
        }
        $('#sd-paste-panel').hidden = true;
        showDrawerInfo('0-CCU feathered paste-back complete with zero background pixel drift.');
        if (drawerState.openOpts && drawerState.openOpts.onAssetsChanged) drawerState.openOpts.onAssetsChanged();
        refreshDrawerData();
      }, function (e) {
        drawerState.busyTool = false;
        showDrawerErr('Feathered paste-back failed: ' + (e && e.message ? e.message : String(e)));
        renderGalleryAndStage();
      });
    });

    // Delegated clicks inside drawer
    dlg.addEventListener('click', function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest('button') : null;
      if (!btn) return;

      if (btn.hasAttribute('data-sd-pick-subject')) {
        var sid = btn.getAttribute('data-sd-pick-subject');
        var subj = null;
        for (var i = 0; i < drawerState.subjects.length; i++) {
          if (String(drawerState.subjects[i].subject_id) === String(sid)) { subj = drawerState.subjects[i]; break; }
        }
        if (subj) applySubjectToDrawer(subj);
        return;
      }

      if (btn.hasAttribute('data-sd-channel')) {
        drawerState.channel = btn.getAttribute('data-sd-channel') || 'h3_image';
        renderChannelAndEstimate();
        return;
      }

      if (btn.hasAttribute('data-sd-size')) {
        var sk = btn.getAttribute('data-sd-size');
        SIZE_PRESETS.forEach(function (sp) {
          if (sp.key === sk) {
            drawerState.width = sp.w;
            drawerState.height = sp.h;
          }
        });
        renderSlashAndPresets();
        renderChannelAndEstimate();
        return;
      }

      if (btn.hasAttribute('data-sd-slash')) {
        var scIdx = parseInt(btn.getAttribute('data-sd-slash'), 10);
        var sc = SLASH_COMMANDS[scIdx];
        if (sc) {
          var ta = $('#sd-raw-prompt');
          var curVal = (ta.value || '').trim();
          ta.value = curVal ? (curVal + ' ' + sc.insert) : sc.insert;
          if (sc.suggestSquare) {
            drawerState.width = 4096;
            drawerState.height = 4096;
            renderSlashAndPresets();
          }
          if (drawerState.atCtrl) drawerState.atCtrl.refresh();
          renderChannelAndEstimate();
        }
        return;
      }

      if (btn.hasAttribute('data-sd-cap-preset')) {
        var pv = btn.getAttribute('data-sd-cap-preset');
        if ($('#sd-ccu-cap')) {
          $('#sd-ccu-cap').value = pv;
          updateDrawerRunBtnState();
        }
        return;
      }

      if (btn.hasAttribute('data-sd-slot-pick')) {
        openSlotPicker(parseInt(btn.getAttribute('data-sd-slot-pick'), 10) || 0);
        return;
      }

      if (btn.hasAttribute('data-sd-slot-clear')) {
        var cIdx = parseInt(btn.getAttribute('data-sd-slot-clear'), 10);
        drawerState.refSlots[cIdx] = null;
        renderRefSlots();
        return;
      }

      if (btn.hasAttribute('data-sd-slot-move')) {
        var mIdx = parseInt(btn.getAttribute('data-sd-slot-move'), 10);
        var dir = parseInt(btn.getAttribute('data-dir'), 10);
        var nIdx = mIdx + dir;
        if (nIdx >= 0 && nIdx <= 2) {
          var tmp = drawerState.refSlots[mIdx];
          drawerState.refSlots[mIdx] = drawerState.refSlots[nIdx];
          drawerState.refSlots[nIdx] = tmp;
          renderRefSlots();
        }
        return;
      }

      if (btn.hasAttribute('data-sd-ver-id')) {
        drawerState.selectedAssetId = btn.getAttribute('data-sd-ver-id') || '';
        renderGalleryAndStage();
        return;
      }

      if (btn.hasAttribute('data-sd-select-asset')) {
        drawerState.selectedAssetId = btn.getAttribute('data-sd-select-asset') || '';
        renderGalleryAndStage();
      }
    });

    // Slot picker dialog events
    var spDlg = $('#sd-slot-picker-dialog');
    if (spDlg) {
      $('#sd-sp-close').addEventListener('click', function () { spDlg.close(); });
      spDlg.addEventListener('click', function (ev) {
        var pBtn = ev.target && ev.target.closest ? ev.target.closest('[data-sd-sp-pick]') : null;
        if (!pBtn) return;
        var aid = pBtn.getAttribute('data-sd-sp-pick');
        var found = findAsset(aid);
        if (found && drawerState.pickerSlotIdx >= 0 && drawerState.pickerSlotIdx <= 2) {
          drawerState.refSlots[drawerState.pickerSlotIdx] = found;
          renderRefSlots();
        }
        spDlg.close();
      });
    }

    // SSE subscription for studio updates
    T.subscribe(function (payload) {
      if (payload && payload.studio && dlg.open) {
        if (payload.studio.active_batch) {
          drawerState.activeBatch = payload.studio.active_batch;
        }
        refreshDrawerData();
      }
    });
  }

  function applySubjectToDrawer(subj) {
    if (!subj) return;
    var anchs = Array.isArray(subj.anchor_assets) ? subj.anchor_assets : [];
    if (anchs[0]) drawerState.refSlots[0] = anchs[0];
    if (anchs[1]) drawerState.refSlots[1] = anchs[1];
    renderRefSlots();
    var tag = subj.at_tag || ('@' + (subj.short_name || 'Nova'));
    var ta = $('#sd-raw-prompt');
    if (ta) {
      var v = String(ta.value || '');
      if (v.indexOf(tag) < 0) {
        ta.value = (tag + ' ' + v).trim() + ' ';
      }
      if (drawerState.atCtrl) drawerState.atCtrl.refresh();
    }
    showDrawerInfo('Loaded face + full-body anchors for ' + tag + '. Describe the new outfit and scene to run a face-locked edit.');
  }

  function openDrawer(opts) {
    opts = opts || {};
    var dlg = ensureDrawerDOM();
    drawerState.openOpts = opts;
    drawerState.splitChildren = [];
    showDrawerErr('');
    showDrawerInfo('');

    // Budget Approval Gate rule: always reset CCU cap and >30 confirm checkbox on open
    if ($('#sd-ccu-cap')) $('#sd-ccu-cap').value = '';
    if ($('#sd-over30-chk')) $('#sd-over30-chk').checked = false;

    var ctxPill = $('#sd-ctx-pill');
    if (ctxPill) {
      if (opts.shotId) ctxPill.textContent = 'Target Shot: ' + opts.shotId;
      else if (opts.canvasNodeId) ctxPill.textContent = 'Linked Canvas Node';
      else if (opts.taskId) ctxPill.textContent = 'Task #' + opts.taskId;
      else ctxPill.textContent = 'Global Studio';
    }

    var cvLink = $('#sd-open-canvas-link');
    if (cvLink && T.canvasUrl) {
      cvLink.setAttribute('href', T.canvasUrl({ canvasId: opts.canvasId, taskId: opts.taskId }));
    }

    if (opts.initialPrompt !== undefined && $('#sd-raw-prompt')) {
      $('#sd-raw-prompt').value = opts.initialPrompt || '';
    }
    if (opts.initialAssetId) {
      drawerState.selectedAssetId = String(opts.initialAssetId);
    }

    renderSlashAndPresets();
    renderChannelAndEstimate();
    if (!dlg.open) dlg.showModal();

    refreshDrawerData().then(function () {
      if (opts.initialRefAsset && typeof opts.initialRefAsset === 'object') {
        drawerState.refSlots[0] = opts.initialRefAsset;
        renderRefSlots();
      } else if (opts.initialAssetId) {
        var initAst = findAsset(opts.initialAssetId);
        if (initAst && opts.useInitialAsRef) {
          drawerState.refSlots[0] = initAst;
          renderRefSlots();
        }
      }
      if (drawerState.atCtrl) drawerState.atCtrl.refresh();
    });
  }

  function extractFrame(params) {
    return T.api('/api/studio/extract-frame', {
      method: 'POST',
      body: params || {}
    });
  }

  function starAsset(assetId, exclusive) {
    return T.api('/api/studio/assets/' + encodeURIComponent(assetId) + '/star', {
      method: 'POST',
      body: { starred: true, exclusive: exclusive !== false }
    });
  }

  function splitGrid(assetId, grid, taskId) {
    return T.api('/api/studio/split-grid', {
      method: 'POST',
      body: { asset_id: assetId, grid: grid || '2x2', task_id: taskId || 'studio_workspace' }
    });
  }

  global.FGStudio = {
    openDrawer: openDrawer,
    attachAtMention: attachAtMention,
    assetThumbUrl: assetThumbUrl,
    assetDisplayName: assetDisplayName,
    assetAtTag: assetAtTag,
    renderVersionFoldHTML: renderVersionFoldHTML,
    buildVersionGroups: buildVersionGroups,
    extractFrame: extractFrame,
    starAsset: starAsset,
    splitGrid: splitGrid
  };
})(window);
