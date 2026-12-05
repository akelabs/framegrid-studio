/* =========================================================================
   FrameGrid Studio - Review & Delivery Overview Script (review.html)
   Endpoint: GET /api/review/overview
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

  var STATUS_LABEL = {
    running: { text: 'Running', cls: 'bg-yellow' },
    paused: { text: 'Paused', cls: 'bg-blue-soft' },
    interrupted: { text: 'Interrupted', cls: 'bg-red-soft' },
    completed: { text: 'Completed', cls: 'bg-green-soft' },
    aborted: { text: 'Aborted', cls: 'bg-red-soft' },
    failed: { text: 'Failed', cls: 'bg-red-soft' }
  };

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

  function initReviewPage() {
    initShell();
    var state = {
      items: [],
      filter: 'all'
    };

    function showErr(msg) {
      var box = $('#rv-error');
      if (!box) return;
      if (!msg) { box.hidden = true; return; }
      T.setText('#rv-error-text', msg);
      box.hidden = false;
    }

    function matchFilter(item, flt) {
      if (flt === 'all') return true;
      if (flt === 'delivered') return !!item.delivered;
      if (flt === 'ready') return !item.delivered && !!item.delivery_ready;
      if (flt === 'pending') return !item.delivered && !item.delivery_ready;
      return true;
    }

    function renderCounts() {
      var items = state.items || [];
      T.setText('#rv-cnt-all', String(items.length));
      T.setText('#rv-cnt-pending', String(items.filter(function (x) { return matchFilter(x, 'pending'); }).length));
      T.setText('#rv-cnt-ready', String(items.filter(function (x) { return matchFilter(x, 'ready'); }).length));
      T.setText('#rv-cnt-delivered', String(items.filter(function (x) { return matchFilter(x, 'delivered'); }).length));
      document.querySelectorAll('.filter-tab[data-rv-filter]').forEach(function (btn) {
        var active = btn.getAttribute('data-rv-filter') === state.filter;
        btn.className = 'filter-tab' + (active ? ' active' : '');
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
      });
    }

    function renderGrid() {
      renderCounts();
      var box = $('#rv-grid');
      if (!box) return;
      var items = (state.items || []).filter(function (it) { return matchFilter(it, state.filter); });
      if (!items.length) {
        box.innerHTML = '<div class="empty">' + (state.items.length ? 'No tasks match the selected filter.' : 'No tasks with rendered shots yet. Start a run from the Task Queue first.') + '</div>';
        return;
      }

      box.innerHTML = items.map(function (it) {
        var stInfo = STATUS_LABEL[it.status] || { text: it.status || 'Needs Review', cls: 'bg-white' };
        var cardBg = it.delivered ? 'bg-green-soft' : (it.delivery_ready ? 'bg-blue-soft' : 'bg-white');
        var finShots = Number(it.finished_shots || 0);
        var totShots = Number(it.total_shots || 0);
        var okShots = Number(it.finalized_shots || 0);
        var takes = Number(it.take_count || 0);

        var deliveryBadge = it.delivered
          ? (it.bt709_verified
            ? '<span class="pill bg-green">BT.709 Delivered</span>'
            : '<span class="pill bg-green">Delivery Exported</span>')
          : (it.delivery_ready
            ? '<span class="pill bg-blue">All Finalized · Ready to Deliver</span>'
            : '<span class="pill bg-pink-soft">Pending Shot Review</span>');

        var runHref = T.taskUrl(it.task_id, 'run');
        if (!T.isStub && it.detail_url) {
          runHref = it.detail_url;
        }
        var extraLinks = '';
        if (it.delivered && it.final_9x16_url) {
          var dlHref = it.final_9x16_url + (it.final_9x16_url.indexOf('?') >= 0 ? '&' : '?') + 'download=1';
          extraLinks = '<a class="btn btn-sm" href="' + esc(dlHref) + '">Download Cut</a>';
        }

        return '<article class="card review-card ' + cardBg + '">' +
          '<div class="review-card-head">' +
            '<div class="col g4">' +
              '<div class="wrap g8">' +
                '<span class="pill ' + stInfo.cls + '">' + esc(stInfo.text) + '</span>' +
                '<span class="tag">' + esc(PROFILE_NAME[it.profile] || it.profile || 'speed') + '</span>' +
              '</div>' +
              '<h3 class="h3">' + esc(it.title || ('Task #' + it.task_id)) + '</h3>' +
            '</div>' +
            deliveryBadge +
          '</div>' +

          '<div class="review-kpis">' +
            '<div class="review-kpi"><span class="lab-sm">Rendered Shots</span><strong class="num">' + esc(finShots) + ' / ' + esc(totShots) + '</strong></div>' +
            '<div class="review-kpi"><span class="lab-sm">Finalized Shots</span><strong class="num">' + esc(okShots) + ' / ' + esc(totShots) + '</strong></div>' +
            '<div class="review-kpi"><span class="lab-sm">Rendered Takes</span><strong class="num">' + esc(takes) + '</strong></div>' +
          '</div>' +

          '<div class="wrap between g10">' +
            '<span class="small sub">Updated: ' + esc(it.updated_at ? T.fullTime(it.updated_at) : D) + '</span>' +
            '<div class="wrap g8">' +
              extraLinks +
              '<a class="btn bg-yellow" href="' + esc(runHref) + '" data-page="task_run" data-task-id="' + esc(it.task_id) + '">' + (it.delivered ? 'View QC &amp; Cut' : 'Open Review &amp; QC') + '</a>' +
            '</div>' +
          '</div>' +
        '</article>';
      }).join('');
      T.fixLinks();
    }

    function loadOverview() {
      T.api('/api/review/overview').then(function (d) {
        showErr('');
        state.items = (d && Array.isArray(d.items)) ? d.items : (Array.isArray(d) ? d : []);
        renderGrid();
      }, function (e) {
        showErr('Failed to load review overview: ' + (e.message || String(e)));
        T.setHTML('#rv-grid', '<div class="empty">Failed to load overview. See error above.</div>');
      });
    }

    document.querySelectorAll('.filter-tab[data-rv-filter]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.filter = btn.getAttribute('data-rv-filter') || 'all';
        renderGrid();
      });
    });

    var refBtn = $('#rv-refresh-btn');
    if (refBtn) refBtn.addEventListener('click', loadOverview);
    var errClose = $('#rv-error-close');
    if (errClose) errClose.addEventListener('click', function () { showErr(''); });

    loadOverview();
    T.subscribe(function (p) {
      if (p.tasks_summary || p.active_task_run) loadOverview();
    });
  }

  global.FGReview = {
    initReviewPage: initReviewPage
  };
})(window);
