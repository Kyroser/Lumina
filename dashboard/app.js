/* Lumina dashboard — UI logic (plain ES2017+, no build step).
 *
 * Data flow:
 *   config.json -> fetch encrypted bundle -> decrypt in browser -> render
 *   admin action -> LuminaApi.putCommand() -> JSON file in data/commands/ ->
 *   GitHub Actions "Process dashboard commands" workflow applies it.
 *
 * Security:
 *   - passphrase is kept in memory only (state.passphrase) until Lock/reload
 *   - GitHub token lives in localStorage (see api.js) and is never rendered
 *   - all repo data is inserted with esc() before going into innerHTML
 */
(function () {
  'use strict';

  var TABS = ['overview', 'queue', 'history', 'angles', 'sources', 'tools', 'reports', 'settings'];
  var LIVE = ['queued', 'needs_image', 'awaiting_approval', 'assisted'];

  var STATUS_FA = {
    queued: 'در صف',
    needs_image: 'نیاز به عکس',
    awaiting_approval: 'در انتظار تأیید',
    published: 'منتشرشده',
    failed: 'ناموفق',
    skipped: 'حذف‌شده',
    assisted: 'آمادهٔ انتشار دستی',
    draft: 'پیش‌نویس'
  };

  var HEALTH_FA = {
    ok: 'سالم',
    geo_blocked: 'مسدود جغرافیایی (geo-block)',
    auth: 'خطای دسترسی یا توکن',
    config: 'خطای تنظیمات',
    transient: 'خطای موقت شبکه',
    rate_limit: 'محدودیت نرخ ارسال',
    format: 'خطای قالب پیام',
    error: 'خطا',
    unknown: 'بررسی‌نشده'
  };

  var ACCESS_FA = {
    free: 'آزاد (بدون فیلترشکن)',
    vpn: 'نیاز به VPN',
    sanctioned: 'تحریم‌شده',
    blocked: 'مسدود',
    unknown: 'نامشخص'
  };

  var PLATFORM_FA = {
    telegram: 'تلگرام',
    bale: 'بله',
    eitaa: 'ایتا',
    rubika: 'روبیکا',
    x: 'ایکس',
    instagram: 'اینستاگرام'
  };

  var LANGUAGE_FA = { fa: 'فارسی', en: 'انگلیسی' };

  var REPORT_KIND_FA = { daily: 'روزانه', weekly: 'هفتگی' };

  var ORIGIN_FA = {
    source: 'منبع تازه',
    trend: 'موضوع داغ',
    gap: 'شکاف محتوایی',
    owner: 'ورودی مالک'
  };

  var OWNER_KIND_FA = { idea: 'ایده', test: 'آزمایشی', note: 'یادداشت' };

  var SOURCE_STATUS_FA = {
    ok: 'سالم',
    failed: 'ناموفق',
    blocked: 'مسدود',
    skipped: 'ردشده در dry-run'
  };

  var PLATFORM_COLORS = {
    telegram: '#4CC9F0',
    bale: '#3FB950',
    eitaa: '#F5B841',
    rubika: '#B392F0',
    x: '#F4F1EA',
    instagram: '#F778BA'
  };

  var TOAST_COMMAND = 'فرمان ثبت شد؛ تا ۱۵ دقیقهٔ آینده اعمال می‌شود.';

  var state = {
    config: null,
    payload: null,
    passphrase: '',
    activeTab: 'overview',
    busy: false,
    toastTimer: null
  };

  // -------------------------------------------------------------------------
  // DOM + formatting helpers
  // -------------------------------------------------------------------------
  function $(selector, root) {
    return (root || document).querySelector(selector);
  }

  function $all(selector, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(selector));
  }

  function esc(value) {
    return String(value === null || value === undefined ? '' : value)
      .split('&').join('&amp;')
      .split('<').join('&lt;')
      .split('>').join('&gt;')
      .split('"').join('&quot;')
      .split("'").join('&#39;');
  }

  function num(value) {
    var n = Number(value || 0);
    if (isNaN(n)) { return '۰'; }
    try { return n.toLocaleString('fa-IR'); } catch (err) { return String(n); }
  }

  function faPlatform(name) { return PLATFORM_FA[name] || name || '—'; }
  function statusFa(status) { return STATUS_FA[status] || status || '—'; }
  function healthFa(status) { return HEALTH_FA[status] || status || '—'; }
  function accessFa(status) { return ACCESS_FA[status] || status || '—'; }

  function safeUrl(url) {
    var u = String(url || '').trim();
    if (u.indexOf('http://') === 0 || u.indexOf('https://') === 0) { return u; }
    return '';
  }

  function link(url, text) {
    var u = safeUrl(url);
    if (!u) { return esc(text || url || ''); }
    return '<a href="' + esc(u) + '" target="_blank" rel="noopener noreferrer">' + esc(text || u) + '</a>';
  }

  function fmtLocal(iso, withTime) {
    if (!iso) { return '—'; }
    var tz = (state.payload && state.payload.timezone) || 'Asia/Tehran';
    var d = new Date(String(iso));
    if (isNaN(d.getTime())) { return String(iso); }
    try {
      var opts = { timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit' };
      if (withTime !== false) { opts.hour = '2-digit'; opts.minute = '2-digit'; }
      return new Intl.DateTimeFormat('fa-IR', opts).format(d);
    } catch (err) {
      return String(iso);
    }
  }

  function sumCounts(obj) {
    var total = 0;
    if (!obj || typeof obj !== 'object') { return 0; }
    Object.keys(obj).forEach(function (key) {
      var value = Number(obj[key] || 0);
      if (!isNaN(value)) { total += value; }
    });
    return total;
  }

  function countsByPlatform(obj) {
    if (!obj || typeof obj !== 'object') { return '—'; }
    var keys = Object.keys(obj);
    if (!keys.length) { return '—'; }
    return keys.map(function (key) { return faPlatform(key) + ': ' + num(obj[key]); }).join(' · ');
  }

  function errorText(err) {
    if (!err) { return 'خطای نامشخص'; }
    if (err.name === 'OperationError') { return 'عبارت عبور اشتباه است یا بستهٔ داده خراب است.'; }
    if (err.name === 'SyntaxError') { return 'محتوای بستهٔ داده قابل خواندن نیست.'; }
    return err.message || String(err);
  }

  function badge(text, cls) {
    return '<span class="badge ' + esc(cls || '') + '">' + esc(text) + '</span>';
  }

  function statusBadge(status) {
    return badge(statusFa(status), 'st st-' + String(status || 'unknown'));
  }

  function healthBadge(status) {
    return badge(healthFa(status), 'health health-' + String(status || 'unknown'));
  }

  function accessBadge(status) {
    return badge(accessFa(status), 'access access-' + String(status || 'unknown'));
  }

  function btn(label, cls, action, extra) {
    return '<button type="button" class="btn ' + esc(cls || 'ghost') + ' small" data-action="' + esc(action) + '"' +
      (extra ? ' ' + extra : '') + '>' + esc(label) + '</button>';
  }

  function postMetaLine(post) {
    var bits = [esc(post.id), esc(LANGUAGE_FA[post.language] || post.language || '—'), esc(post.type || '—')];
    if (post.angle) { bits.push('زاویه: ' + esc(post.angle)); }
    return bits.join(' · ');
  }

  function showToast(message, isError) {
    var el = $('#toast');
    if (!el) { return; }
    el.textContent = String(message || '');
    el.className = 'toast' + (isError ? ' error' : '');
    if (state.toastTimer) { window.clearTimeout(state.toastTimer); }
    state.toastTimer = window.setTimeout(function () {
      el.className = 'toast hidden';
    }, isError ? 6500 : 4200);
  }

  function setStatus(id, message, isError) {
    var el = $('#' + id);
    if (!el) { return; }
    el.textContent = String(message || '');
    el.className = 'status' + (isError ? ' error' : '');
  }

  // -------------------------------------------------------------------------
  // Commands
  // -------------------------------------------------------------------------
  async function sendCommand(action, params) {
    if (state.busy) { return false; }
    state.busy = true;
    try {
      await LuminaApi.putCommand(state.config, action, params || {});
      showToast(TOAST_COMMAND, false);
      return true;
    } catch (err) {
      showToast(errorText(err), true);
      return false;
    } finally {
      state.busy = false;
    }
  }

  // -------------------------------------------------------------------------
  // Unlock / lock
  // -------------------------------------------------------------------------
  async function handleUnlock(ev) {
    ev.preventDefault();
    var input = $('#passphrase');
    var btnEl = $('#unlock-btn');
    var pass = input ? input.value : '';
    if (!pass) {
      setStatus('unlock-status', 'عبارت عبور را وارد کن.', true);
      return;
    }
    if (btnEl) { btnEl.disabled = true; }
    setStatus('unlock-status', 'در حال خواندن بسته و رمزگشایی…', false);
    try {
      if (!state.config) { state.config = await LuminaApi.loadConfig(); }
      var envelope = await LuminaApi.fetchBundle(state.config);
      var payload = await LuminaCrypto.decryptBundle(envelope, pass);
      state.payload = payload;
      state.passphrase = pass;
      if (input) { input.value = ''; }
      setStatus('unlock-status', '', false);
      showApp();
    } catch (err) {
      setStatus('unlock-status', errorText(err), true);
    } finally {
      if (btnEl) { btnEl.disabled = false; }
    }
  }

  function showApp() {
    var unlock = $('#unlock-view');
    var app = $('#app-view');
    if (unlock) { unlock.classList.add('hidden'); }
    if (app) { app.classList.remove('hidden'); }
    updateGeneratedAt();
    switchTab(state.activeTab || 'overview');
  }

  function updateGeneratedAt() {
    var gen = $('#generated-at');
    if (gen && state.payload) {
      gen.textContent = 'ساخته‌شده: ' + fmtLocal(state.payload.generated_at);
    }
  }

  function lockApp() {
    state.payload = null;
    state.passphrase = '';
    closeModal();
    TABS.forEach(function (name) {
      var el = $('#tab-' + name);
      if (el) { el.innerHTML = ''; }
    });
    var app = $('#app-view');
    var unlock = $('#unlock-view');
    if (app) { app.classList.add('hidden'); }
    if (unlock) { unlock.classList.remove('hidden'); }
    setStatus('unlock-status', 'قفل شد. برای ورود دوباره عبارت عبور را وارد کن.', false);
    var input = $('#passphrase');
    if (input) { input.value = ''; input.focus(); }
  }

  async function loadBundle(showMessage) {
    if (!state.passphrase) {
      showToast('برای دریافت داده دوباره عبارت عبور را وارد کن.', true);
      return;
    }
    try {
      var envelope = await LuminaApi.fetchBundle(state.config);
      var payload = await LuminaCrypto.decryptBundle(envelope, state.passphrase);
      state.payload = payload;
      updateGeneratedAt();
      renderTab(state.activeTab || 'overview');
      if (showMessage) { showToast('داده‌ها از آخرین بستهٔ ساخته‌شده به‌روزرسانی شد.', false); }
    } catch (err) {
      showToast(errorText(err), true);
    }
  }

  // -------------------------------------------------------------------------
  // Tabs
  // -------------------------------------------------------------------------
  function switchTab(name) {
    if (TABS.indexOf(name) === -1) { name = 'overview'; }
    state.activeTab = name;
    TABS.forEach(function (tab) {
      var panel = $('#tab-' + tab);
      if (panel) { panel.classList.toggle('hidden', tab !== name); }
    });
    $all('[data-tab]').forEach(function (button) {
      button.classList.toggle('active', button.getAttribute('data-tab') === name);
    });
    renderTab(name);
  }

  function renderTab(name) {
    if (name === 'overview') { renderOverview(); }
    else if (name === 'queue') { renderQueue(); }
    else if (name === 'history') { renderHistory(); }
    else if (name === 'angles') { renderAngles(); }
    else if (name === 'sources') { renderSources(); }
    else if (name === 'tools') { renderTools(); }
    else if (name === 'reports') { renderReports(); }
    else if (name === 'settings') { renderSettings(); }
  }

  // -------------------------------------------------------------------------
  // Overview
  // -------------------------------------------------------------------------
  function livePosts() {
    var p = state.payload;
    if (!p || !Array.isArray(p.posts)) { return []; }
    return p.posts.filter(function (post) { return !!post.is_live; });
  }

  function statCard(label, value, sub, tone) {
    return '<div class="stat-card ' + esc(tone || '') + '">' +
      '<div class="stat-label">' + esc(label) + '</div>' +
      '<div class="stat-value">' + esc(value) + '</div>' +
      '<div class="stat-sub muted small">' + esc(sub) + '</div>' +
      '</div>';
  }

  function renderOverview() {
    var root = $('#tab-overview');
    if (!root || !state.payload) { return; }
    var p = state.payload;
    var ov = p.overview || {};
    var today = ov.today || {};
    var counts = ov.counts || {};
    var quota = ov.quota || {};
    var llm = ov.llm || [];
    var plan = ov.plan || {};
    var todayKey = today.day || p.today || '';
    var platforms = ov.platforms || [];
    var html = [];

    html.push('<div class="section-head"><h2>نمای کلی</h2><span class="muted small">روز کاری: ' + esc(today.day || p.today || '—') + ' · منطقهٔ زمانی: ' + esc(p.timezone || 'Asia/Tehran') + '</span></div>');

    html.push('<div class="stat-grid">');
    html.push(statCard('منتشرشده امروز', num(sumCounts(today.published)), 'برنامهٔ امروز: ' + num(sumCounts(today.planned)) + ' — ' + countsByPlatform(today.published), 'primary'));
    html.push(statCard('در انتظار تأیید', num(counts.awaiting_approval), 'برای انتشار به /ok یا دکمهٔ تأیید نیاز دارد', counts.awaiting_approval ? 'warn' : ''));
    html.push(statCard('آمادهٔ انتشار دستی', num(counts.assisted), 'پلتفرم مسدود شده؛ بسته در data/assisted', counts.assisted ? 'warn' : ''));
    html.push(statCard('نیاز به عکس', num(counts.needs_image), 'در انتظار رسانه (بخش ۲) یا حذف دستی', counts.needs_image ? 'warn' : ''));
    html.push(statCard('ناموفق امروز', num(counts.failed_today), 'خطای قالب یا دسترسی؛ جزئیات در صف', counts.failed_today ? 'danger' : ''));
    html.push('</div>');

    // Global pause controls
    html.push('<div class="card pause-card">');
    if (ov.paused) {
      html.push('<div class="pause-state paused"><strong>⏸ انتشار همهٔ پلتفرم‌ها متوقف است</strong><span class="muted small">از ' + esc(fmtLocal(ov.paused_at)) + ' — دستورها و گزارش‌ها همچنان کار می‌کنند.</span></div>');
      html.push('<button type="button" class="btn primary" data-action="toggle-pause-global" data-mode="resume">از سرگیری انتشار همه</button>');
    } else {
      html.push('<div class="pause-state"><strong>انتشار فعال است</strong><span class="muted small">آخرین اجرای انتشار: ' + esc(fmtLocal(ov.last_publish_at)) + ' · آخرین سلامت‌سنجی: ' + esc(fmtLocal(ov.last_healthcheck_at)) + '</span></div>');
      html.push('<button type="button" class="btn danger-outline" data-action="toggle-pause-global" data-mode="pause">توقف موقت انتشار همه</button>');
    }
    html.push('</div>');

    // Platforms
    html.push('<h3 class="section-title">پلتفرم‌ها</h3><div class="platform-grid">');
    platforms.forEach(function (pl) {
      var health = pl.health || {};
      var status = String(health.status || 'unknown');
      var isEnabled = !!pl.enabled;
      var hasAdapter = !!pl.adapter_available;
      var nextMode = pl.paused ? 'resume' : 'pause';
      var flags = [];
      flags.push(isEnabled ? badge('فعال', 'flag-on') : badge('غیرفعال', 'flag-off'));
      if (!hasAdapter) { flags.push(badge('آداپتور در ' + (pl.planned || 'بخش بعدی'), 'flag-later')); }
      if (pl.paused) { flags.push(badge('متوقف', 'flag-paused')); }
      if (pl.mode === 'assisted' || pl.assisted_only) { flags.push(badge('حالت دستی', 'flag-later')); }
      if (pl.geo_blocked) { flags.push(badge('geo-block', 'flag-geo')); }

      var card = '<div class="card platform-card' + (pl.geo_blocked ? ' geo' : '') + '">';
      card += '<div class="card-head"><h4>' + esc(faPlatform(pl.name)) + ' <span class="muted small">' + esc(pl.name) + '</span></h4><div class="badges">' + flags.join(' ') + '</div></div>';
      if (isEnabled && hasAdapter) {
        card += '<div class="kv"><span>سلامت</span><span>' + healthBadge(status) + '</span></div>';
        if (health.message) { card += '<div class="muted small msg">' + esc(String(health.message).slice(0, 220)) + '</div>'; }
        card += '<div class="kv"><span>آخرین بررسی</span><span class="small">' + esc(fmtLocal(health.checked_at)) + '</span></div>';
        if (pl.geo_blocked) {
          card += '<div class="notice">این پلتفرم از اجراکنندهٔ فعلی مسدود است؛ پست‌ها به‌صورت «بستهٔ آمادهٔ انتشار دستی» در data/assisted ساخته و به چت ادمین فرستاده می‌شوند.</div>';
        }
        if (pl.mode === 'assisted' || pl.assisted_only) {
          card += '<div class="notice">در حالت «آمادهٔ انتشار دستی» است؛ پست‌ها بدون تماس با API به بستهٔ آماده در چت ادمین/داشبورد تبدیل می‌شوند.</div>';
        }
      } else if (!hasAdapter) {
        if (isEnabled) {
          card += '<div class="notice">در config.yaml فعال است، اما آداپتر آن در ' + esc(pl.planned || 'بخش بعدی') + ' اضافه می‌شود؛ فعلاً نادیده گرفته می‌شود.</div>';
        } else {
          card += '<div class="muted small">آداپتر در ' + esc(pl.planned || 'بخش بعدی') + ' اضافه می‌شود.</div>';
        }
      } else {
        card += '<div class="muted small">در config.yaml غیرفعال است.</div>';
      }
      if (pl.next) {
        card += '<div class="kv"><span>مورد بعدی</span><span class="small">' + esc(pl.next.title || pl.next.post_id || '') + ' · ' + esc(fmtLocal(pl.next.at)) + ' · ' + esc(statusFa(pl.next.status)) + '</span></div>';
      } else if (isEnabled && hasAdapter) {
        card += '<div class="muted small">موردی در صف این پلتفرم نیست.</div>';
      }
      if (isEnabled && hasAdapter) {
        card += '<div class="card-actions"><button type="button" class="btn ghost small" data-action="toggle-platform" data-platform="' + esc(pl.name) + '" data-mode="' + nextMode + '">' + (pl.paused ? 'از سرگیری ' : 'توقف ') + esc(faPlatform(pl.name)) + '</button></div>';
      }
      card += '</div>';
      html.push(card);
    });
    html.push('</div>');

    // Quota / admin summary
    var quotaKeys = Object.keys(quota.used || {});
    html.push('<div class="card">');
    if (llm.length) {
      llm.forEach(function (item) {
        var tokenText = item.token_configured ? 'توکن ✓' : 'توکن ✗';
        var limitText = item.daily_limit
          ? num(item.used_today) + ' / ' + num(item.daily_limit) + ' · باقی‌مانده ' + num(item.remaining_today)
          : num(item.used_today) + ' (بدون سقف محلی)';
        html.push('<div class="kv"><span>هوش مصنوعی · ' + esc(item.name) + (item.enabled ? '' : ' (خاموش)') + '</span><span class="small">' + tokenText + ' · ' + esc(item.model || '—') + ' · ' + limitText + '</span></div>');
      });
    } else {
      html.push('<div class="kv"><span>مصرف هوش مصنوعی امروز</span><span class="small">' + (quotaKeys.length ? quotaKeys.map(function (k) { return esc(k) + ': ' + num(quota.used[k]); }).join(' · ') : 'ثبت نشده') + '</span></div>');
    }
    html.push('<div class="kv"><span>صف فعال</span><span class="small">' + num(livePosts().length) + ' پست</span></div>');
    html.push('<div class="kv"><span>آخرین به‌روزرسانی ربات ادمین</span><span class="small">' + esc(fmtLocal((ov.admin || {}).last_update_at)) + '</span></div>');
    html.push('</div>');

    // Today's generation plan (Part 2)
    var planDay = plan[todayKey] || null;
    var planPosts = planDay && planDay.posts && planDay.posts.length ? planDay.posts : [];
    html.push('<h3 class="section-title">برنامهٔ امروز (بخش ۲)</h3>');
    if (planPosts.length) {
      html.push('<div class="card"><div class="note-list">');
      planPosts.forEach(function (entry) {
        var slots = entry.platforms || {};
        var slotText = Object.keys(slots).map(function (key) { return faPlatform(key) + ' ' + fmtLocal(slots[key]); }).join(' · ');
        var scoreText = (entry.score === undefined || entry.score === null) ? '—' : String(entry.score);
        html.push('<div class="note-row"><span class="muted small">' + esc(LANGUAGE_FA[entry.language] || entry.language || '') + ' · امتیاز ' + esc(scoreText) + '</span><div>' + esc(entry.title || entry.post_id || '') + (slotText ? ' <span class="muted small">— ' + esc(slotText) + '</span>' : '') + '</div></div>');
      });
      html.push('</div></div>');
    } else {
      html.push('<div class="empty">هنوز برنامه‌ای برای امروز ثبت نشده است.</div>');
    }

    // Notes
    html.push('<h3 class="section-title">یادداشت‌های برنامه‌ریزی</h3>');
    html.push('<div class="card"><div class="note-list">');
    var notes = p.notes || [];
    if (notes.length) {
      notes.slice().reverse().forEach(function (note) {
        html.push('<div class="note-row"><span class="muted small">' + esc(fmtLocal(note.at)) + ' · ' + esc(note.source || 'admin') + '</span><div>' + esc(note.text || '') + '</div></div>');
      });
    } else {
      html.push('<div class="muted small">هنوز یادداشتی ثبت نشده است.</div>');
    }
    html.push('</div><div class="form-row"><textarea id="note-input" rows="2" placeholder="مثلاً: این هفته روی آموزش ابزارهای رایگان تمرکز کن"></textarea><button type="button" class="btn primary" data-action="submit-note">ثبت یادداشت</button></div></div>');

    root.innerHTML = html.join('');
  }

  // -------------------------------------------------------------------------
  // Queue + shared variant rows
  // -------------------------------------------------------------------------
  function variantButtons(post, v) {
    var id = esc(post.id);
    var plat = esc(v.platform);
    var attrs = 'data-id="' + id + '" data-platform="' + plat + '"';
    var buttons = [];
    if (v.status === 'awaiting_approval') {
      buttons.push(btn('تأیید', 'primary', 'post-ok', attrs));
      buttons.push(btn('انتشار فوری', 'ghost', 'post-now', attrs));
      buttons.push(btn('رد', 'danger-outline', 'post-reject', attrs));
    } else if (v.status === 'queued') {
      buttons.push(btn('انتشار فوری', 'ghost', 'post-now', attrs));
      buttons.push(btn('حذف از صف', 'danger-outline', 'post-skip', attrs));
    } else if (v.status === 'needs_image') {
      buttons.push(btn('رد', 'danger-outline', 'post-reject', attrs));
      buttons.push(btn('حذف از صف', 'danger-outline', 'post-skip', attrs));
    } else if (v.status === 'assisted') {
      buttons.push(btn('منتشر شد (دستی)', 'primary', 'post-skip', attrs + ' data-reason="posted manually (dashboard)"'));
      buttons.push(btn('حذف', 'danger-outline', 'post-skip', attrs + ' data-reason="skip assisted pack (dashboard)"'));
    }
    return buttons.join(' ');
  }

  function variantRow(post, v) {
    var local = (post.scheduled_local || {})[v.platform] || '';
    var err = v.last_error ? '<div class="variant-error small">' + esc(String(v.last_error).slice(0, 200)) + '</div>' : '';
    var packInfo = v.assisted_pack_id ? ' <span class="muted small">بسته: ' + esc(v.assisted_pack_id) + '</span>' : '';
    return '<div class="variant-row">' +
      '<div class="variant-main"><span class="chip">' + esc(faPlatform(v.platform)) + '</span> ' + statusBadge(v.status) +
      (local ? ' <span class="muted small">' + esc(local) + '</span>' : '') + packInfo + '</div>' +
      err +
      '<div class="variant-actions">' + variantButtons(post, v) + '</div>' +
      '</div>';
  }

  function renderQueue() {
    var root = $('#tab-queue');
    if (!root || !state.payload) { return; }
    var posts = livePosts();
    var html = [];
    html.push('<div class="section-head"><h2>صف فعال</h2><span class="muted small">' + num(posts.length) + ' پست در انتظار یا در حال پیگیری</span></div>');
    if (!posts.length) {
      html.push('<div class="empty">صف خالی است. پست‌های جدید از بخش ۲ (نویسنده) یا با دستور <code>enqueue</code> اضافه می‌شوند.</div>');
      root.innerHTML = html.join('');
      return;
    }
    posts.forEach(function (post) {
      html.push('<article class="card post-card">');
      html.push('<div class="card-head"><div><h3>' + esc(post.title || '(بدون عنوان)') + '</h3><div class="meta muted small">' + postMetaLine(post) + '</div></div><div class="badges">' +
        (post.pinned ? badge('سنجاق‌شده', 'flag-pin') + ' ' : '') +
        (post.needs_verification ? badge('نیازمند راستی‌آزمایی', 'flag-warn') + ' ' : '') +
        statusBadge(post.status) + '</div></div>');
      html.push('<div class="variant-list">');
      Object.keys(post.variants || {}).forEach(function (name) {
        var v = post.variants[name];
        if (LIVE.indexOf(v.status) !== -1) { html.push(variantRow(post, v)); }
      });
      html.push('</div>');
      html.push('<div class="card-actions">' + btn('جزئیات، ویرایش و زمان‌بندی', 'ghost', 'open-post', 'data-id="' + esc(post.id) + '"') + '</div>');
      html.push('</article>');
    });
    root.innerHTML = html.join('');
  }

  function renderHistory() {
    var root = $('#tab-history');
    if (!root || !state.payload) { return; }
    var posts = (state.payload.posts || []).filter(function (post) { return !post.is_live; });
    var cs = state.payload.config_summary || {};
    var historyDays = (cs.dashboard && cs.dashboard.history_days) || 14;
    var html = [];
    html.push('<div class="section-head"><h2>تاریخچه</h2><span class="muted small">' + num(posts.length) + ' پست تمام‌شده در ' + num(historyDays) + ' روز گذشته</span></div>');
    if (!posts.length) {
      html.push('<div class="empty">هنوز پست تمام‌شده‌ای (منتشرشده، ناموفق یا حذف‌شده) در این بازه نیست.</div>');
      root.innerHTML = html.join('');
      return;
    }
    posts.forEach(function (post) {
      var variantsHtml = [];
      Object.keys(post.variants || {}).forEach(function (name) {
        var v = post.variants[name];
        var tail = '';
        if (v.published_at) { tail += ' <span class="muted small">' + esc(fmtLocal(v.published_at)) + '</span>'; }
        if (v.last_error && v.status !== 'published') { tail += ' <span class="muted small">' + esc(String(v.last_error).slice(0, 80)) + '</span>'; }
        variantsHtml.push('<span class="history-variant"><span class="chip">' + esc(faPlatform(v.platform)) + '</span> ' + statusBadge(v.status) + tail + '</span>');
      });
      html.push('<article class="card post-card history-card"><div class="card-head"><div><h3>' + esc(post.title || '(بدون عنوان)') + '</h3><div class="meta muted small">' + postMetaLine(post) + '</div></div><div class="badges">' + statusBadge(post.status) + '</div></div>');
      html.push('<div class="history-variants">' + variantsHtml.join(' ') + '</div>');
      html.push('<div class="card-actions">' + btn('جزئیات', 'ghost', 'open-post', 'data-id="' + esc(post.id) + '"') + '</div></article>');
    });
    root.innerHTML = html.join('');
  }

  // -------------------------------------------------------------------------
  // Angles + owner inputs
  // -------------------------------------------------------------------------
  function originFa(origin) { return ORIGIN_FA[origin] || origin || '—'; }
  function sourceStatusFa(status) { return SOURCE_STATUS_FA[status] || status || '—'; }

  function renderAngles() {
    var root = $('#tab-angles');
    if (!root || !state.payload) { return; }
    var p = state.payload;
    var data = p.angles || {};
    var angles = Array.isArray(data.angles) ? data.angles : [];
    var proposed = Array.isArray(data.proposed) ? data.proposed : [];
    var owners = Array.isArray(p.owner_inputs) ? p.owner_inputs : [];
    var counts = { source: 0, trend: 0, gap: 0 };
    proposed.forEach(function (row) {
      var origin = String((row && row.origin) || '');
      if (counts[origin] !== undefined) { counts[origin] += 1; }
    });
    var html = [];
    html.push('<div class="section-head"><h2>زاویه‌ها و ایده‌های پیشنهادی</h2><span class="muted small">' +
      num(angles.length) + ' زاویهٔ آماده · ' + num(proposed.length) + ' پیشنهاد تازه · ' + num(owners.length) + ' ورودی مالک</span></div>');
    html.push('<div class="metrics-grid">' +
      metricPill('زاویه‌های کتابخانه', angles.length, '') +
      metricPill('پیشنهاد از منبع', counts.source, counts.source ? 'good' : '') +
      metricPill('پیشنهاد از موضوع داغ', counts.trend, counts.trend ? 'good' : '') +
      metricPill('شکاف محتوایی', counts.gap, counts.gap ? 'warn' : '') +
      metricPill('ورودی مالک', owners.length, owners.length ? 'good' : '') +
      '</div>');
    html.push('<div class="notice">پیشنهادها به‌صورت خودکار و بدون شبکه از منابع تازه، موضوع‌های داغ و شکاف‌های محتوایی (قالب‌هایی که در ۳۰ پست اخیر نیامده‌اند) ساخته می‌شوند. برای ثبت ایدهٔ خودت در ربات ادمین <code>/idea</code> یا <code>/test</code> بفرست.</div>');

    html.push('<h3 class="section-title">پیشنهادهای ذخیره‌شده</h3>');
    if (proposed.length) {
      proposed.slice().reverse().forEach(function (row) {
        var tags = Array.isArray(row.tags) ? row.tags : [];
        html.push('<article class="card"><div class="card-head"><div><h4>' + esc(row.label || row.id || '') + '</h4>' +
          '<div class="muted small">' + esc(LANGUAGE_FA[row.lang || row.language] || row.lang || row.language || '—') +
          ' · ' + esc(row.type_hint || '—') + ' · ' + esc(fmtLocal(row.created_at)) + '</div></div>' +
          '<div class="badges">' + badge(originFa(row.origin), 'origin origin-' + esc(row.origin || 'unknown')) + '</div></div>' +
          '<p class="small">' + esc(row.text || '') + '</p>' +
          (row.source_url ? '<div class="small">' + link(row.source_url, row.source_url) + '</div>' :
            (row.source ? '<div class="muted small">' + esc(String(row.source)) + '</div>' : '')) +
          (tags.length ? '<div class="tags">' + tags.map(function (tag) { return '<span class="tag">' + esc(tag) + '</span>'; }).join(' ') + '</div>' : '') +
          '</article>');
      });
    } else {
      html.push('<div class="empty">هنوز پیشنهادی ثبت نشده است. با اجرای ورک‌فلو محتوا یا <code>python -m bot content run</code> پیشنهادها از منابع و ترندها ساخته می‌شوند.</div>');
    }

    html.push('<h3 class="section-title">ورودی‌های مالک</h3>');
    if (owners.length) {
      html.push('<div class="card"><div class="event-list">');
      owners.slice().reverse().forEach(function (row) {
        html.push('<div class="event-row"><span class="muted small">' + esc(fmtLocal(row.at)) + '</span> ' +
          badge(OWNER_KIND_FA[row.kind] || row.kind || '—', 'owner-kind') + ' ' +
          badge(LANGUAGE_FA[row.language] || row.language || '—', '') + ' ' + statusBadge(row.status || 'awaiting_approval') +
          (row.post_id ? ' <span class="chip">' + esc(row.post_id) + '</span>' : '') +
          ' <span class="small">' + esc(String(row.text || '').slice(0, 240)) + '</span></div>');
      });
      html.push('</div></div>');
    } else {
      html.push('<div class="empty">هنوز ورودی مالکی ثبت نشده است. با <code>/idea</code>، <code>/test</code> یا <code>#idea</code> در ربات ادمین ایده بفرست.</div>');
    }

    html.push('<h3 class="section-title">کتابخانهٔ زاویه‌ها</h3>');
    if (angles.length) {
      html.push('<details class="card"><summary>نمایش ' + num(angles.length) + ' زاویهٔ آماده</summary><div class="event-list">');
      angles.slice(0, 80).forEach(function (row) {
        html.push('<div class="event-row"><span class="chip">' + esc(row.id || '') + '</span> ' + esc(row.label || '') +
          ' <span class="muted small">' + esc(LANGUAGE_FA[row.lang || row.language] || row.lang || row.language || '—') +
          ' · ' + esc(row.type || row.type_hint || '—') + '</span></div>');
      });
      if (angles.length > 80) { html.push('<div class="muted small">و ' + num(angles.length - 80) + ' زاویهٔ دیگر.</div>'); }
      html.push('</div></details>');
    } else {
      html.push('<div class="empty">کتابخانهٔ زاویه‌ها خالی است.</div>');
    }
    root.innerHTML = html.join('');
  }

  // -------------------------------------------------------------------------
  // Sources + trends + monthly platform usage
  // -------------------------------------------------------------------------
  function renderSources() {
    var root = $('#tab-sources');
    if (!root || !state.payload) { return; }
    var p = state.payload;
    var src = p.sources || {};
    var health = src.health || {};
    var daily = src.daily || {};
    var trending = src.trending || {};
    var topics = Array.isArray(trending.topics) ? trending.topics : [];
    var cs = p.config_summary || {};
    var csSrc = cs.sources || {};
    var feeds = Array.isArray(csSrc.feeds) ? csSrc.feeds : [];
    var healthNames = Object.keys(health);
    var okCount = healthNames.filter(function (name) { return String((health[name] || {}).status || '') === 'ok'; }).length;
    var dailyKeys = Object.keys(daily).sort();
    var html = [];
    html.push('<div class="section-head"><h2>منابع، ترندها و مصرف پلتفرم‌ها</h2><span class="muted small">آخرین جمع‌آوری: ' +
      esc(src.last_collect_at ? fmtLocal(src.last_collect_at) : '—') + '</span></div>');
    html.push('<div class="metrics-grid">' +
      metricPill('فید فعال', csSrc.feeds_enabled !== undefined ? csSrc.feeds_enabled : feeds.length, '') +
      metricPill('منبع سالم', okCount, okCount ? 'good' : '') +
      metricPill('منبع مشکل‌دار', Math.max(0, healthNames.length - okCount), healthNames.length - okCount ? 'warn' : '') +
      metricPill('موضوع داغ', topics.length, topics.length ? 'good' : '') +
      metricPill('روزهای ثبت‌شده', dailyKeys.length, '') +
      '</div>');
    html.push('<div class="notice">ورک‌فلو <code>Sources</code> فیدهای فعال را می‌خواند، خطاها را جدا ثبت می‌کند و موضوع‌های تکراری بین منابع را به‌عنوان ترند علامت می‌زند. اگر یک منبع در دسترس نباشد، بقیه ادامه می‌دهند.</div>');

    html.push('<h3 class="section-title">سلامت منابع</h3>');
    if (healthNames.length) {
      html.push('<div class="card"><div class="event-list">');
      healthNames.sort().forEach(function (name) {
        var h = health[name] || {};
        var status = String(h.status || 'unknown');
        var cls = status === 'ok' ? 'flag-on' : 'flag-warn';
        html.push('<div class="event-row"><span class="chip">' + esc(name) + '</span> ' + badge(sourceStatusFa(status), cls) +
          ' <span class="small">آیتم: ' + num(h.items || 0) + '</span>' +
          ' <span class="muted small">' + esc(h.checked_at ? fmtLocal(h.checked_at) : '—') + '</span>' +
          (h.error ? ' <span class="small bad-text">' + esc(String(h.error).slice(0, 200)) + '</span>' : '') + '</div>');
      });
      html.push('</div></div>');
    } else {
      html.push('<div class="empty">هنوز وضعیتی از منابع ثبت نشده است. ورک‌فلو Sources را اجرا کن.</div>');
    }

    html.push('<h3 class="section-title">موضوع‌های داغ</h3>');
    if (topics.length) {
      html.push('<div class="card"><div class="event-list">');
      topics.forEach(function (row) {
        var sources = Array.isArray(row.sources) ? row.sources : [];
        var samples = Array.isArray(row.sample_titles) ? row.sample_titles : [];
        html.push('<div class="event-row"><strong>' + esc(row.topic || '') + '</strong> ' +
          (row.breaking ? badge('فوری', 'flag-warn') + ' ' : '') +
          (row.fresh ? badge('تازه', 'flag-on') + ' ' : '') +
          '<span class="muted small">امتیاز ' + num(row.score || 0) + ' · ' + num(row.count || 0) + ' بار در ' + num(sources.length) + ' منبع</span>' +
          (sources.length ? '<div class="small">' + sources.map(function (name) { return '<span class="tag">' + esc(name) + '</span>'; }).join(' ') + '</div>' : '') +
          (samples.length ? '<div class="muted small">' + samples.map(function (title) { return esc(title); }).join(' · ') + '</div>' : '') +
          '</div>');
      });
      html.push('</div></div>');
    } else {
      html.push('<div class="empty">هنوز موضوع داغی شناسایی نشده است؛ این بخش پس از جمع‌آوری منابع تازه پر می‌شود.</div>');
    }

    html.push('<h3 class="section-title">جمع‌آوری روزهای اخیر</h3>');
    if (dailyKeys.length) {
      html.push('<div class="card"><div class="event-list">');
      dailyKeys.slice().reverse().forEach(function (day) {
        var row = daily[day] || {};
        html.push('<div class="event-row"><span class="chip" dir="ltr">' + esc(day) + '</span> ' +
          '<span class="small">موفق ' + num(row.worked || 0) + ' · ناموفق ' + num(row.failed || 0) +
          ' · مسدود ' + num(row.blocked || 0) + ' · آیتم ' + num(row.items || 0) + '</span></div>');
      });
      html.push('</div></div>');
    } else {
      html.push('<div class="empty">هنوز گزارش روزانه‌ای از جمع‌آوری منابع ثبت نشده است.</div>');
    }

    html.push('<h3 class="section-title">فیدهای پیکربندی‌شده</h3>');
    if (feeds.length) {
      html.push('<div class="card"><div class="event-list">');
      feeds.forEach(function (feed) {
        html.push('<div class="event-row"><span class="chip">' + esc(feed.name || '—') + '</span> ' +
          badge(feed.enabled === false ? 'خاموش' : 'روشن', feed.enabled === false ? '' : 'flag-on') + ' ' +
          badge(LANGUAGE_FA[feed.lang] || feed.lang || '—', '') +
          ' <span class="small">' + link(feed.url, String(feed.url || '').slice(0, 64)) + '</span></div>');
      });
      html.push('</div></div>');
    } else {
      html.push('<div class="empty">فیدی در تنظیمات ثبت نشده است.</div>');
    }

    html.push('<h3 class="section-title">مصرف ماهانهٔ پلتفرم‌ها</h3>');
    var usage = p.platform_usage || {};
    var usagePlatforms = Object.keys(usage);
    var limits = cs.limits || {};
    if (limits.x_monthly_post_limit) {
      html.push('<div class="notice">سقف ماهانهٔ ایکس (توییت): ' + num(limits.x_monthly_post_limit) +
        ' · رشتهٔ توییت: ' + (limits.x_threads_enabled ? 'روشن (حداکثر ' + num(limits.x_max_thread_parts || 4) + ' قسمت)' : 'خاموش') +
        '. با رسیدن به سقف، پست به‌جای ارسال مستقیم به بستهٔ انتشار دستی تبدیل می‌شود.</div>');
    }
    if (usagePlatforms.length) {
      var anyUsage = false;
      usagePlatforms.forEach(function (name) {
        var months = usage[name] || {};
        var monthKeys = Object.keys(months).sort().reverse();
        if (!monthKeys.length) { return; }
        anyUsage = true;
        html.push('<div class="card"><div class="card-head"><h4><span class="chip">' + esc(faPlatform(name)) + '</span> ' + esc(name) + '</h4></div><div class="event-list">');
        monthKeys.slice(0, 12).forEach(function (month) {
          var entry = months[month] || {};
          html.push('<div class="event-row"><span class="chip" dir="ltr">' + esc(month) + '</span> ' +
            '<span class="small">پست: ' + num(entry.posts || 0) + ' · درخواست/توییت: ' + num(entry.requests || 0) + '</span>' +
            ' <span class="muted small">' + esc(entry.updated_at ? fmtLocal(entry.updated_at) : '') + '</span></div>');
        });
        html.push('</div></div>');
      });
      if (!anyUsage) {
        html.push('<div class="empty">هنوز مصرف ماهانه‌ای ثبت نشده است.</div>');
      }
    } else {
      html.push('<div class="empty">هنوز مصرف ماهانه‌ای ثبت نشده است. پس از اولین ارسال موفق (مثلاً توییت ایکس) این بخش پر می‌شود.</div>');
    }
    root.innerHTML = html.join('');
  }

  // -------------------------------------------------------------------------
  // Tools
  // -------------------------------------------------------------------------
  function renderTools() {
    var root = $('#tab-tools');
    if (!root || !state.payload) { return; }
    var meta = state.payload.tools || {};
    var tools = meta.tools || [];
    var html = [];
    html.push('<div class="section-head"><h2>ابزارها و دسترسی از ایران</h2><span class="muted small">آخرین تغییر: ' + esc(fmtLocal(meta.updated_at)) + ' · تأیید قدیمی‌تر از ' + num(meta.stale_after_days || 60) + ' روز کهنه حساب می‌شود</span></div>');
    html.push('<div class="notice">وضعیت «نامشخص» یعنی هنوز از ایران بررسی نشده است. با «تأیید امروز» وضعیت را ثبت کن تا نویسنده اجازهٔ بیان قطعی دربارهٔ دسترسی داشته باشد. قیمت‌ها هم فقط پس از بررسی قابل ذکر به‌عنوان واقعیت هستند.</div>');
    if (!tools.length) {
      html.push('<div class="empty">ابزاری ثبت نشده است.</div>');
      root.innerHTML = html.join('');
      return;
    }
    html.push('<div class="tool-grid">');
    tools.forEach(function (tool) {
      var options = ['', 'free', 'vpn', 'sanctioned', 'blocked', 'unknown'];
      var current = String(tool.access_iran || 'unknown');
      var selectHtml = '<select id="tool-status-' + esc(tool.id) + '" aria-label="وضعیت دسترسی ' + esc(tool.name || tool.id) + '">';
      options.forEach(function (opt) {
        var label = opt === '' ? 'فقط تاریخ تأیید را به‌روز کن' : accessFa(opt);
        var selected = opt === current ? ' selected' : '';
        selectHtml += '<option value="' + esc(opt) + '"' + selected + '>' + esc(label) + '</option>';
      });
      selectHtml += '</select>';
      var flags = [];
      if (tool.access_verified) { flags.push(badge('تأییدشده', 'flag-on')); }
      else { flags.push(badge(tool.stale ? 'کهنه / تأییدنشده' : 'تأییدنشده', 'flag-warn')); }
      flags.push(accessBadge(current));

      var card = '<div class="card tool-card">';
      card += '<div class="card-head"><div><h4>' + esc(tool.name_fa || tool.name || tool.id) + ' <span class="muted small">' + esc(tool.name || '') + ' · ' + esc(tool.id) + '</span></h4><div class="muted small">' + esc(tool.category || '—') + '</div></div><div class="badges">' + flags.join(' ') + '</div></div>';
      card += '<p class="small">' + esc(tool.what || '') + '</p>';
      card += '<div class="kv"><span>قیمت</span><span class="small">' + esc(tool.price || '—') + '</span></div>';
      if (tool.access_note) { card += '<div class="muted small msg">' + esc(tool.access_note) + '</div>'; }
      card += '<div class="kv"><span>آخرین تأیید</span><span class="small">' + esc(tool.verified_at || '—') + '</span></div>';
      if (tool.alternatives && tool.alternatives.length) {
        card += '<div class="small">جایگزین‌ها: ' + tool.alternatives.map(function (alt) { return '<span class="tag">' + esc(alt) + '</span>'; }).join(' ') + '</div>';
      }
      card += '<div class="small">سایت: ' + link(tool.url, tool.url) + '</div>';
      card += '<div class="form-row tool-verify-row">' + selectHtml + btn('تأیید امروز', 'primary', 'tool-verify', 'data-tool="' + esc(tool.id) + '"') + '</div>';
      card += '</div>';
      html.push(card);
    });
    html.push('</div>');
    root.innerHTML = html.join('');
  }

  // -------------------------------------------------------------------------
  // Reports + growth (Part 4)
  // -------------------------------------------------------------------------
  function metricPill(label, value, tone) {
    return '<div class="metric-pill ' + esc(tone || '') + '"><span class="muted small">' + esc(label) +
      '</span><strong>' + esc(num(value)) + '</strong></div>';
  }

  function growthChart(series) {
    if (!series || !series.length) { return ''; }
    var platforms = [];
    var minVal = null;
    var maxVal = null;
    series.forEach(function (row) {
      var bucket = (row && row.platforms) || {};
      Object.keys(bucket).forEach(function (name) {
        if (platforms.indexOf(name) === -1) { platforms.push(name); }
        var value = Number(bucket[name]);
        if (isNaN(value)) { return; }
        if (minVal === null || value < minVal) { minVal = value; }
        if (maxVal === null || value > maxVal) { maxVal = value; }
      });
    });
    if (!platforms.length || minVal === null || maxVal === null) { return ''; }
    if (maxVal === minVal) {
      var bump = Math.max(1, Math.round(Math.abs(maxVal) * 0.05) || 1);
      minVal = Math.max(0, minVal - bump);
      maxVal = maxVal + bump;
    } else {
      var pad = Math.max(1, Math.round((maxVal - minVal) * 0.12));
      maxVal += pad;
      minVal = Math.max(0, minVal - pad);
      if (maxVal === minVal) { maxVal += 1; }
    }
    var width = 720;
    var height = 230;
    var padL = 58;
    var padR = 18;
    var padT = 16;
    var padB = 32;
    var plotW = width - padL - padR;
    var plotH = height - padT - padB;
    function xAt(index) {
      if (series.length === 1) { return padL + plotW / 2; }
      return padL + (plotW * index / (series.length - 1));
    }
    function yAt(value) {
      return padT + plotH - ((Number(value) - minVal) / (maxVal - minVal)) * plotH;
    }
    var svg = [];
    svg.push('<svg viewBox="0 0 ' + width + ' ' + height + '" role="img" aria-label="نمودار رشد اعضا">');
    for (var g = 0; g <= 4; g++) {
      var gy = padT + (plotH * g / 4);
      var gv = Math.round(maxVal - ((maxVal - minVal) * g / 4));
      svg.push('<line x1="' + padL + '" y1="' + gy.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + gy.toFixed(1) + '" stroke="rgba(255,255,255,0.08)" stroke-width="1"/>');
      svg.push('<text x="' + (padL - 8) + '" y="' + (gy + 4).toFixed(1) + '" text-anchor="end" fill="#8B949E" font-size="11">' + esc(String(gv)) + '</text>');
    }
    var labelIndexes = [0];
    if (series.length > 2) { labelIndexes.push(Math.floor((series.length - 1) / 2)); }
    if (series.length > 1) { labelIndexes.push(series.length - 1); }
    labelIndexes.forEach(function (idx) {
      var row = series[idx] || {};
      var dayText = String(row.day || '');
      svg.push('<text x="' + xAt(idx).toFixed(1) + '" y="' + (height - 8) + '" text-anchor="middle" fill="#8B949E" font-size="11">' + esc(dayText.slice(5)) + '</text>');
    });
    platforms.forEach(function (name, pIndex) {
      var color = PLATFORM_COLORS[name] || ['#4CC9F0', '#3FB950', '#F5B841', '#B392F0', '#F4F1EA', '#F778BA'][pIndex % 6];
      var points = [];
      series.forEach(function (row, idx) {
        var bucket = (row && row.platforms) || {};
        if (bucket[name] === undefined || bucket[name] === null) { return; }
        var value = Number(bucket[name]);
        if (isNaN(value)) { return; }
        points.push({ x: xAt(idx), y: yAt(value), value: value, day: row.day });
      });
      if (!points.length) { return; }
      if (points.length > 1) {
        svg.push('<polyline fill="none" stroke="' + esc(color) + '" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round" points="' +
          points.map(function (pt) { return pt.x.toFixed(1) + ',' + pt.y.toFixed(1); }).join(' ') + '"/>');
      }
      points.forEach(function (pt) {
        svg.push('<circle cx="' + pt.x.toFixed(1) + '" cy="' + pt.y.toFixed(1) + '" r="3.4" fill="' + esc(color) + '"><title>' +
          esc(faPlatform(name) + ' · ' + String(pt.day || '') + ' · ' + pt.value) + '</title></circle>');
      });
    });
    svg.push('</svg>');
    var legend = platforms.map(function (name, pIndex) {
      var color = PLATFORM_COLORS[name] || ['#4CC9F0', '#3FB950', '#F5B841', '#B392F0', '#F4F1EA', '#F778BA'][pIndex % 6];
      return '<span class="legend-item"><i style="background:' + esc(color) + '"></i>' + esc(faPlatform(name)) + '</span>';
    }).join('');
    return '<div class="growth-chart" dir="ltr">' + svg.join('') + '</div><div class="chart-legend">' + legend + '</div>';
  }

  function reportCard(report) {
    var kind = String(report.kind || 'daily');
    var metrics = report.metrics || {};
    var platforms = report.platforms || {};
    var alerts = Array.isArray(report.alerts) ? report.alerts : [];
    var period = kind === 'weekly'
      ? (String(report.period_start || '') + ' تا ' + String(report.period_end || ''))
      : String(report.period_start || report.date || '');
    var html = [];
    html.push('<article class="card report-card">');
    html.push('<div class="card-head"><div><h4>' + esc(REPORT_KIND_FA[kind] || kind) + ' · ' + esc(period) + '</h4>' +
      '<div class="muted small">ساخته‌شده: ' + esc(fmtLocal(report.generated_at)) +
      (report.file ? ' · <span dir="ltr">' + esc(report.file) + '</span>' : '') + '</div></div>' +
      '<div class="badges">' + badge(REPORT_KIND_FA[kind] || kind, 'report-kind report-' + esc(kind)) + '</div></div>');

    if (report.summary) {
      html.push('<div class="report-summary">' + esc(report.summary) + '</div>');
    }

    html.push('<div class="metrics-grid">');
    html.push(metricPill('منتشرشده', metrics.published || 0, 'good'));
    html.push(metricPill('ناموفق', metrics.failed || 0, metrics.failed ? 'bad' : ''));
    html.push(metricPill('حذف‌شده', metrics.skipped || 0, ''));
    html.push(metricPill('دستی / assisted', metrics.assisted || 0, metrics.assisted ? 'warn' : ''));
    html.push(metricPill('برنامه‌ریزی', metrics.planned || 0, ''));
    html.push(metricPill('تولید', metrics.generated || 0, ''));
    html.push(metricPill('رد در QC', metrics.rejected || 0, metrics.rejected ? 'warn' : ''));
    html.push(metricPill('نیازمند راستی‌آزمایی', metrics.needs_verification || 0, metrics.needs_verification ? 'warn' : ''));
    html.push(metricPill('منابع سالم', metrics.sources_worked || 0, ''));
    html.push(metricPill('منابع ناموفق/مسدود', (Number(metrics.sources_failed || 0) + Number(metrics.sources_blocked || 0)), (metrics.sources_failed || metrics.sources_blocked) ? 'warn' : ''));
    html.push('</div>');

    var platformNames = Object.keys(platforms);
    if (platformNames.length) {
      html.push('<div class="report-platforms">');
      platformNames.forEach(function (name) {
        var row = platforms[name] || {};
        var health = row.health || {};
        var growthInfo = row.growth;
        var bits = [];
        bits.push('<span class="chip">' + esc(faPlatform(name)) + '</span>');
        if (row.published) { bits.push('<span class="small">منتشرشده ' + num(row.published) + '</span>'); }
        if (row.failed) { bits.push('<span class="small bad-text">ناموفق ' + num(row.failed) + '</span>'); }
        if (row.skipped) { bits.push('<span class="small">حذف ' + num(row.skipped) + '</span>'); }
        if (row.assisted) { bits.push('<span class="small warn-text">دستی ' + num(row.assisted) + '</span>'); }
        if (growthInfo) {
          var delta = Number(growthInfo.delta || 0);
          bits.push('<span class="small">اعضا ' + num(growthInfo.latest) + '</span>');
          if (growthInfo.baseline_day !== growthInfo.latest_day) {
            bits.push('<span class="small ' + (delta < 0 ? 'bad-text' : (delta > 0 ? 'good-text' : '')) + '">تغییر ' + (delta > 0 ? '+' : '') + num(delta) + '</span>');
          }
        }
        if (health.status) {
          bits.push(healthBadge(String(health.status)));
        }
        html.push('<div class="report-platform-row">' + bits.join(' ') + '</div>');
      });
      html.push('</div>');
    }

    if (alerts.length) {
      html.push('<div class="alert-list">');
      alerts.forEach(function (alert) {
        var level = String((alert && alert.level) || 'info');
        html.push('<div class="alert-row ' + esc('alert-' + level) + '">' + esc((alert && alert.message) || '') + '</div>');
      });
      html.push('</div>');
    }
    html.push('<details class="report-json"><summary>JSON کامل گزارش</summary><pre class="code" dir="ltr">' + esc(JSON.stringify(report, null, 2)) + '</pre></details>');
    html.push('</article>');
    return html.join('');
  }

  function renderReports() {
    var root = $('#tab-reports');
    if (!root || !state.payload) { return; }
    var p = state.payload;
    var reports = p.reports || [];
    var series = p.growth_series || [];
    var meta = p.report_meta || {};
    var cs = p.config_summary || {};
    var reportCfg = cs.reports || {};
    var html = [];

    html.push('<div class="section-head"><h2>گزارش‌ها و رشد</h2><span class="muted small">آخرین گزارش: ' +
      esc(fmtLocal(meta.last_report_at || '')) + (meta.last_kind ? ' · ' + esc(REPORT_KIND_FA[meta.last_kind] || meta.last_kind) : '') + '</span></div>');
    html.push('<div class="notice">گزارش‌های روزانه (دیروز به وقت تهران) و هفتگی (شنبه‌ها، هفتهٔ گذشته) به‌صورت خودکار با ورک‌فلو <code>Reports</code> ساخته و در <code>data/reports/</code> ذخیره می‌شوند و خلاصه‌شان به چت ادمین می‌رود. برای ساخت فوری: <code>/report daily</code> یا <code>/report weekly</code> در ربات، یا <code>python -m bot reports generate</code>.</div>');

    // Growth tracking
    html.push('<h3 class="section-title">رشد اعضا</h3>');
    var nonEmptySeries = series.filter(function (row) {
      return row && row.platforms && Object.keys(row.platforms).length;
    });
    if (!nonEmptySeries.length) {
      html.push('<div class="empty">هنوز آماری از رشد اعضا ثبت نشده است. با دستور <code>/growth telegram 120</code> در ربات ادمین یا <code>python -m bot reports growth telegram 120</code> تعداد اعضا را ثبت کن تا نمودار و تغییرها اینجا نمایش داده شوند.</div>');
    } else {
      var latest = nonEmptySeries[nonEmptySeries.length - 1];
      var first = nonEmptySeries[0];
      var names = [];
      nonEmptySeries.forEach(function (row) {
        Object.keys(row.platforms || {}).forEach(function (name) { if (names.indexOf(name) === -1) { names.push(name); } });
      });
      html.push('<div class="card growth-chart-card"><div class="card-head"><h4>نمودار رشد اعضا</h4><span class="muted small">' + num(nonEmptySeries.length) + ' ثبت · ' +
        esc(String(first.day || '')) + ' تا ' + esc(String(latest.day || '')) + '</span></div>' + growthChart(nonEmptySeries) + '</div>');
      html.push('<div class="growth-grid">');
      names.forEach(function (name) {
        var latestVal = Number(latest.platforms[name] || 0);
        var firstVal = Number(first.platforms[name] || latestVal);
        var delta = latestVal - firstVal;
        var tone = delta > 0 ? 'good' : (delta < 0 ? 'bad' : '');
        var count = 0;
        nonEmptySeries.forEach(function (row) { if (row.platforms && row.platforms[name] !== undefined) { count += 1; } });
        html.push('<div class="card growth-card"><div class="card-head"><h4><span class="chip">' + esc(faPlatform(name)) + '</span> ' + esc(name) + '</h4>' +
          badge((delta > 0 ? '+' : '') + num(delta) + ' عضو', 'growth-delta ' + tone) + '</div>' +
          '<div class="growth-value">' + num(latestVal) + '</div>' +
          '<div class="muted small">آخرین ثبت: ' + esc(String(latest.day || '')) + ' · ' + num(count) + ' نقطه · شروع: ' + num(firstVal) + '</div></div>');
      });
      html.push('</div>');
    }

    // Stored reports
    html.push('<h3 class="section-title">گزارش‌های ذخیره‌شده</h3>');
    if (meta.last_daily_date || meta.last_weekly_date) {
      html.push('<div class="muted small report-meta-line">آخرین گزارش روزانه: ' + esc(String(meta.last_daily_date || '—')) +
        ' · آخرین گزارش هفتگی: ' + esc(String(meta.last_weekly_date || '—')) +
        ' · نگهداری: ' + esc(String(reportCfg.keep_days || '—')) + ' روز</div>');
    }
    if (reports.length) {
      reports.forEach(function (report) { html.push(reportCard(report)); });
    } else {
      html.push('<div class="empty">هنوز گزارشی ذخیره نشده است. ورک‌فلو <code>Reports</code> هر روز ۲۳:۳۰ تهران گزارش دیروز را می‌سازد؛ برای تست همین حالا <code>python -m bot reports generate</code> را اجرا کن.</div>');
    }

    var events = (p.platform_events || []).slice().reverse();
    html.push('<h3 class="section-title">آخرین رویدادهای پلتفرم‌ها</h3>');
    if (events.length) {
      html.push('<div class="card"><div class="event-list">');
      events.forEach(function (e) {
        html.push('<div class="event-row"><span class="muted small">' + esc(fmtLocal(e.at)) + '</span> <span class="chip">' + esc(faPlatform(e.platform)) + '</span> ' + badge(String(e.kind || ''), 'ev ev-' + String(e.kind || '')) + ' <span class="small">' + esc(String(e.message || '').slice(0, 220)) + '</span></div>');
      });
      html.push('</div></div>');
    } else {
      html.push('<div class="empty">رویدادی ثبت نشده است.</div>');
    }

    var log = (p.command_log || []).slice().reverse();
    html.push('<h3 class="section-title">لاگ فرمان‌های داشبورد</h3>');
    if (log.length) {
      html.push('<div class="card"><div class="event-list">');
      log.forEach(function (c) {
        html.push('<div class="event-row"><span class="muted small">' + esc(fmtLocal(c.at)) + '</span> ' + (c.ok ? badge('موفق', 'flag-on') : badge('ناموفق', 'flag-bad')) + ' <code>' + esc(c.action) + '</code> <span class="small">' + esc(String(c.message || '').slice(0, 200)) + '</span></div>');
      });
      html.push('</div></div>');
    } else {
      html.push('<div class="empty">فرمانی از داشبورد ثبت نشده است.</div>');
    }

    var editorLog = p.editor_log || {};
    var editorKeys = Object.keys(editorLog).sort();
    html.push('<h3 class="section-title">لاگ ویرایشگر (بخش ۲)</h3>');
    if (editorKeys.length) {
      html.push('<div class="card"><div class="event-list">');
      editorKeys.slice(-7).reverse().forEach(function (dayKey) {
        var entry = editorLog[dayKey] || {};
        var generated = Array.isArray(entry.generated) ? entry.generated : [];
        var rejected = Array.isArray(entry.rejected) ? entry.rejected : [];
        var errors = Array.isArray(entry.errors) ? entry.errors : [];
        html.push('<div class="event-row"><span class="chip">' + esc(dayKey) + '</span> <span class="small">تولید: ' + num(generated.length) + ' · رد: ' + num(rejected.length) + ' · خطا: ' + num(errors.length) + ' · ' + esc(fmtLocal(entry.at)) + '</span></div>');
        generated.forEach(function (item) {
          html.push('<div class="event-row muted small">✓ ' + esc(item.language || '') + ' · ' + esc(item.angle || '') + ' · ' + esc(item.post_id || '') + '</div>');
        });
        rejected.forEach(function (item) {
          html.push('<div class="event-row muted small">✗ ' + esc(item.language || '') + ' · ' + esc(item.angle || '') + ' · ' + esc((item.issue_codes || []).join(', ')) + '</div>');
        });
        errors.forEach(function (message) {
          html.push('<div class="event-row muted small">⚠ ' + esc(String(message || '').slice(0, 180)) + '</div>');
        });
      });
      html.push('</div></div>');
    } else {
      html.push('<div class="empty">هنوز چرخهٔ تولیدی ثبت نشده است.</div>');
    }

    var sources = p.sources || {};
    var health = sources.health || {};
    var keys = Object.keys(health);
    html.push('<h3 class="section-title">سلامت منابع خبری (بخش ۲)</h3>');
    if (keys.length) {
      html.push('<div class="card"><div class="event-list">');
      keys.forEach(function (key) {
        var s = health[key] || {};
        html.push('<div class="event-row"><span class="chip">' + esc(key) + '</span> ' + badge(String(s.status || 'unknown'), 'ev ev-' + String(s.status || 'unknown')) + ' <span class="small">موارد: ' + num(s.items || 0) + ' · ' + esc(String(s.error || '').slice(0, 160)) + '</span></div>');
      });
      html.push('</div></div>');
    } else {
      html.push('<div class="empty">هنوز منبعی بررسی نشده است.</div>');
    }

    root.innerHTML = html.join('');
  }

  // -------------------------------------------------------------------------
  // Settings
  // -------------------------------------------------------------------------
  function renderSettings() {
    var root = $('#tab-settings');
    if (!root || !state.payload) { return; }
    var config = state.config || {};
    var repo = LuminaApi.getRepo(config);
    var branch = LuminaApi.getBranch(config);
    var hasToken = !!LuminaApi.getToken();
    var cs = state.payload.config_summary || {};
    var html = [];

    html.push('<div class="section-head"><h2>تنظیمات این مرورگر</h2></div>');
    html.push('<div class="notice">این تنظیمات فقط در حافظهٔ محلی همین مرورگر (localStorage) ذخیره می‌شوند و در سایت یا مخزن نوشته نمی‌شوند.</div>');
    html.push('<div class="card">');
    html.push('<div class="form-block"><label for="setting-repo">نام مخزن گیت‌هاب (owner/repo)</label><input id="setting-repo" type="text" dir="ltr" value="' + esc(repo) + '" placeholder="yourname/lumina"></div>');
    html.push('<div class="form-block"><label for="setting-branch">شاخه (branch)</label><input id="setting-branch" type="text" dir="ltr" value="' + esc(branch) + '" placeholder="main"></div>');
    html.push('<div class="form-block"><label for="setting-token">توکن گیت‌هاب — Fine-grained PAT با دسترسی Contents: Read and write فقط روی همین مخزن</label><input id="setting-token" type="password" dir="ltr" autocomplete="off" placeholder="' + (hasToken ? 'توکن ذخیره شده است؛ برای تغییر، توکن جدید را وارد کن' : 'توکن هنوز ذخیره نشده است') + '"></div>');
    html.push('<div class="form-row"><button type="button" class="btn primary" data-action="save-settings">ذخیره در این مرورگر</button><button type="button" class="btn ghost" data-action="check-token">بررسی توکن</button><button type="button" class="btn danger-outline" data-action="clear-token">پاک‌کردن توکن</button></div>');
    html.push('<p id="token-status" class="status">' + (hasToken ? 'توکن در این مرورگر ذخیره شده است.' : 'توکنی ذخیره نشده است؛ ثبت فرمان از داشبورد ممکن نیست.') + '</p>');
    html.push('</div>');

    html.push('<div class="card security-card"><h3>نکات امنیتی</h3><ul class="plain-list">');
    html.push('<li>توکن فقط در localStorage همین مرورگر است؛ در مخزن، کد صفحه یا بستهٔ داده ذخیره نمی‌شود.</li>');
    html.push('<li>توکن را محدود کن: فقط همین مخزن، فقط دسترسی Contents: Read and write و در صورت امکان تاریخ انقضای کوتاه.</li>');
    html.push('<li>عبارت عبور داده‌ها در هیچ سروری ذخیره نمی‌شود و فقط در حافظهٔ همین صفحه تا زمان «قفل» یا بستن صفحه می‌ماند.</li>');
    html.push('<li>روی رایانهٔ عمومی یا مشترک وارد نشو؛ بعد از کار «قفل» و در پایان «پاک‌کردن توکن» را بزن.</li>');
    html.push('<li>رمزگذاری فقط داده‌های تحلیلی را از دید عموم پنهان می‌کند؛ بستهٔ داده شامل هیچ توکن یا رمزی نیست.</li>');
    html.push('</ul></div>');

    html.push('<h3 class="section-title">خلاصهٔ تنظیمات (فقط خواندنی)</h3><div class="card">');
    html.push('<div class="kv"><span>پروژه</span><span class="small">' + esc((cs.project || {}).name || '—') + ' · ' + esc((cs.project || {}).timezone || '—') + ' · زبان‌ها: ' + esc(((cs.project || {}).languages || []).join(', ')) + '</span></div>');
    html.push('<div class="kv"><span>حالت تأیید</span><span class="small">' + esc((cs.approval || {}).mode || '—') + ' · آستانهٔ کیفیت ' + esc(String((cs.approval || {}).min_quality_score || '—')) + ' · روزهای اولیه ' + esc(String((cs.approval || {}).initial_days || '—')) + '</span></div>');
    html.push('<div class="kv"><span>پست در روز</span><span class="small" dir="ltr">' + esc(JSON.stringify((cs.content || {}).posts_per_day || {})) + '</span></div>');
    html.push('<div class="kv"><span>محدودیت‌ها</span><span class="small">حداکثر ' + esc(String((cs.limits || {}).max_posts_per_run || '—')) + ' در هر اجرا · ' + esc(String((cs.limits || {}).max_posts_per_platform_per_run || '—')) + ' در هر پلتفرم · ' + esc(String((cs.limits || {}).max_send_attempts || '—')) + ' تلاش</span></div>');
    html.push('<div class="kv"><span>ربات ادمین</span><span class="small">' + esc((cs.admin || {}).transport || '—') + ' · توکن: ' + ((cs.admin || {}).token_configured ? '✓' : '✗') + ' · چت: ' + ((cs.admin || {}).chat_id_configured ? '✓' : '✗') + '</span></div>');
    html.push('<div class="kv"><span>پلتفرم‌ها</span><span class="small">' + (cs.platforms || []).map(function (pl) { return esc(faPlatform(pl.name)) + (pl.enabled ? ' ✓' : ' ✗') + (pl.mode === 'assisted' ? ' (دستی)' : '') + (pl.adapter_available ? '' : ' (' + esc(pl.planned || 'بعداً') + ')'); }).join(' · ') + '</span></div>');
    var csLlm = cs.llm || {};
    var providers = csLlm.providers || [];
    html.push('<div class="kv"><span>هوش مصنوعی</span><span class="small">' + (providers.length ? providers.map(function (pr) { return esc(pr.name) + (pr.enabled ? '' : ' (خاموش)') + ' · ' + (pr.token_configured ? 'توکن ✓' : 'توکن ✗') + ' · سقف ' + esc(String(pr.daily_limit || 0)) + '/روز'; }).join(' | ') : '—') + '</span></div>');
    var csSources = cs.sources || {};
    html.push('<div class="kv"><span>منابع</span><span class="small">' + (csSources.enabled ? 'فعال' : 'خاموش') + ' · ' + esc(String(csSources.feeds_enabled || 0)) + ' از ' + esc(String(csSources.feeds_configured || 0)) + ' فید</span></div>');
    var csMedia = cs.media || {};
    html.push('<div class="kv"><span>رسانه</span><span class="small">' + (csMedia.enabled ? 'فعال' : 'خاموش') + ' · قالب پیش‌فرض ' + esc(csMedia.default_template || '—') + (csMedia.required ? ' · الزامی' : '') + '</span></div>');
    var csEditorial = cs.editorial || {};
    html.push('<div class="kv"><span>تحریریه</span><span class="small">' + esc(String(csEditorial.angles_count || 0)) + ' زاویه · ' + (csEditorial.persona_configured ? 'شخصیت ✓' : 'شخصیت ✗') + '</span></div>');
    var csReports = cs.reports || {};
    html.push('<div class="kv"><span>گزارش‌ها</span><span class="small">' + (csReports.enabled ? 'فعال' : 'خاموش') + (csReports.weekly ? ' · هفتگی ✓' : '') + ' · نگهداری ' + esc(String(csReports.keep_days || '—')) + ' روز · نمودار ' + esc(String(csReports.chart_days || '—')) + ' روز</span></div>');
    html.push('</div>');
    html.push('<details class="card"><summary>JSON کامل تنظیمات عمومی</summary><pre class="code" dir="ltr">' + esc(JSON.stringify(cs, null, 2)) + '</pre></details>');

    root.innerHTML = html.join('');
  }

  // -------------------------------------------------------------------------
  // Post modal
  // -------------------------------------------------------------------------
  function blocksToText(post) {
    var lines = [];
    (post.body_blocks || []).forEach(function (b) {
      var kind = b.kind || 'paragraph';
      if (kind === 'list') {
        (b.items || []).forEach(function (item, index) {
          lines.push((b.ordered ? (index + 1) + '. ' : '• ') + item);
        });
      } else if (kind === 'poll') {
        lines.push('📊 ' + (b.question || ''));
        (b.options || []).forEach(function (option, index) { lines.push((index + 1) + '. ' + option); });
      } else if (kind === 'quote') {
        lines.push('«' + (b.text || '') + '»' + (b.attribution ? ' — ' + b.attribution : ''));
      } else {
        lines.push(b.text || '');
      }
      lines.push('');
    });
    return lines.join('\n').trim();
  }

  function renderBlocks(post) {
    var html = [];
    (post.body_blocks || []).forEach(function (b) {
      var kind = b.kind || 'paragraph';
      if (kind === 'list') {
        var tag = b.ordered ? 'ol' : 'ul';
        html.push('<' + tag + '>');
        (b.items || []).forEach(function (item) { html.push('<li>' + esc(item) + '</li>'); });
        html.push('</' + tag + '>');
      } else if (kind === 'heading') {
        html.push('<h4>' + esc(b.text || '') + '</h4>');
      } else if (kind === 'code') {
        html.push('<pre class="code">' + esc(b.text || '') + '</pre>');
      } else if (kind === 'quote') {
        html.push('<blockquote>' + esc(b.text || '') + (b.attribution ? ' <span class="muted">— ' + esc(b.attribution) + '</span>' : '') + '</blockquote>');
      } else if (kind === 'poll') {
        html.push('<div class="poll-block"><strong>📊 ' + esc(b.question || '') + '</strong><ol>' + (b.options || []).map(function (option) { return '<li>' + esc(option) + '</li>'; }).join('') + '</ol></div>');
      } else {
        html.push('<p>' + esc(b.text || '').split('\n').join('<br>') + '</p>');
      }
    });
    return html.join('');
  }

  function modalVariant(post, v) {
    var scheduled = (post.scheduled_local || {})[v.platform] || '';
    var rows = [
      ['زمان‌بندی', scheduled ? esc(scheduled) : esc(fmtLocal(v.scheduled_at))],
      ['تلاش‌ها', num(v.attempts)],
      ['آخرین خطا', v.last_error ? esc(v.last_error) : ''],
      ['نوع خطا', v.error_kind ? esc(v.error_kind) : ''],
      ['شناسهٔ خارجی', v.external_id ? esc(v.external_id) : ''],
      ['زمان انتشار', v.published_at ? esc(fmtLocal(v.published_at)) : ''],
      ['بستهٔ دستی', v.assisted_pack_id ? esc(v.assisted_pack_id) : ''],
      ['تأییدکننده', v.approved_by ? esc(v.approved_by) : '']
    ];
    var kv = rows.map(function (row) {
      return '<div><dt>' + esc(row[0]) + '</dt><dd>' + (row[1] ? row[1] : '—') + '</dd></div>';
    }).join('');
    return '<div class="variant-block">' +
      '<div class="card-head"><h4><span class="chip">' + esc(faPlatform(v.platform)) + '</span> ' + statusBadge(v.status) + '</h4>' +
      '<div class="variant-actions">' + variantButtons(post, v) + '</div></div>' +
      '<dl class="kv-list">' + kv + '</dl></div>';
  }

  function openPost(postId) {
    var p = state.payload;
    if (!p) { return; }
    var post = null;
    (p.posts || []).forEach(function (item) { if (item.id === postId) { post = item; } });
    if (!post) {
      showToast('این پست در بستهٔ فعلی پیدا نشد. شاید بسته قدیمی است؛ «به‌روزرسانی داده» را بزن.', true);
      return;
    }
    var html = [];
    html.push('<div class="modal-meta"><div class="badges">' + statusBadge(post.status) +
      (post.pinned ? ' ' + badge('سنجاق‌شده', 'flag-pin') : '') +
      (post.needs_verification ? ' ' + badge('نیازمند راستی‌آزمایی', 'flag-warn') : '') +
      '</div><div class="muted small">' + esc(post.id) + ' · ' + esc(LANGUAGE_FA[post.language] || post.language || '—') + ' · ' + esc(post.type || '—') +
      (post.angle ? ' · زاویه: ' + esc(post.angle) : '') +
      ' · ساخته‌شده: ' + esc(fmtLocal(post.created_at)) + ' · به‌روزرسانی: ' + esc(fmtLocal(post.updated_at)) + '</div></div>');
    if (post.editorial_note) { html.push('<div class="notice">' + esc(post.editorial_note) + '</div>'); }

    html.push('<section class="modal-section"><h3>' + esc(post.title || '(بدون عنوان)') + '</h3>');
    html.push('<div class="post-content">' + renderBlocks(post) + '</div>');
    if (post.hashtags && post.hashtags.length) {
      html.push('<div class="tags">' + post.hashtags.map(function (tag) { return '<span class="tag">' + esc(tag) + '</span>'; }).join(' ') + '</div>');
    }
    if (post.cta) { html.push('<div class="muted small">CTA: <span dir="ltr">' + esc(JSON.stringify(post.cta)) + '</span></div>'); }
    if (post.source && post.source.url) {
      html.push('<div class="small">منبع: ' + link(post.source.url, post.source.publisher || post.source.title || post.source.url) + '</div>');
    }
    if (post.sources && post.sources.length) {
      html.push('<div class="small">منابع دیگر: ' + post.sources.map(function (s) { return link(s.url, s.publisher || s.title || s.url); }).join(' · ') + '</div>');
    }
    html.push('</section>');

    html.push('<section class="modal-section"><h3>نسخه‌های پلتفرم</h3>');
    Object.keys(post.variants || {}).forEach(function (name) { html.push(modalVariant(post, post.variants[name])); });
    html.push('</section>');

    html.push('<section class="modal-section"><h3>عملیات روی پست</h3>');
    html.push('<div class="action-row">' + btn('📌 سنجاق / اولویت بالا', 'ghost', 'post-pin', 'data-id="' + esc(post.id) + '"') + '</div>');

    html.push('<div class="form-block"><label for="edit-text">ویرایش متن (خالی نباشد) — برای همهٔ نسخه‌های در صف یا فقط یک پلتفرم</label>');
    html.push('<textarea id="edit-text" rows="5">' + esc(blocksToText(post)) + '</textarea>');
    html.push('<div class="form-row"><select id="edit-platform"><option value="">همهٔ پلتفرم‌های در صف</option>');
    Object.keys(post.variants || {}).forEach(function (name) { html.push('<option value="' + esc(name) + '">فقط ' + esc(faPlatform(name)) + '</option>'); });
    html.push('</select>' + btn('ذخیرهٔ ویرایش', 'primary', 'post-edit', 'data-id="' + esc(post.id) + '"') + '</div></div>');

    html.push('<div class="form-block"><label for="reschedule-at">زمان‌بندی مجدد (به وقت تهران)</label><div class="form-row">');
    html.push('<input id="reschedule-at" type="datetime-local"><select id="reschedule-platform"><option value="">همهٔ موارد در صف</option>');
    Object.keys(post.variants || {}).forEach(function (name) { html.push('<option value="' + esc(name) + '">فقط ' + esc(faPlatform(name)) + '</option>'); });
    html.push('</select>' + btn('اعمال زمان جدید', 'ghost', 'post-reschedule', 'data-id="' + esc(post.id) + '"') + '</div></div>');
    html.push('</section>');

    if (post.facts && post.facts.length) {
      html.push('<section class="modal-section"><h3>ادعاها و منابع</h3><ul class="plain-list">');
      post.facts.forEach(function (fact) {
        if (typeof fact === 'string') { html.push('<li>' + esc(fact) + '</li>'); return; }
        var label = fact.claim || JSON.stringify(fact);
        var src = fact.source ? ' <span class="muted small">(' + esc(fact.source) + ')</span>' : '';
        html.push('<li>' + esc(label) + src + '</li>');
      });
      html.push('</ul></section>');
    }
    if (post.media && post.media.length) {
      html.push('<section class="modal-section"><h3>رسانه</h3><ul class="plain-list">');
      post.media.forEach(function (item) {
        html.push('<li><span dir="ltr">' + esc(item.path || item.url || item.file_id || JSON.stringify(item)) + '</span></li>');
      });
      html.push('</ul></section>');
    }
    if (post.quality && Object.keys(post.quality).length) {
      html.push('<section class="modal-section"><h3>کیفیت (QC)</h3><pre class="code" dir="ltr">' + esc(JSON.stringify(post.quality, null, 2)) + '</pre></section>');
    }
    var packs = (p.assisted_packs || []).filter(function (pack) { return pack.post_id === post.id; });
    if (packs.length) {
      html.push('<section class="modal-section"><h3>بسته‌های آمادهٔ انتشار دستی</h3>');
      packs.forEach(function (pack) {
        html.push('<div class="pack"><div class="small muted">' + esc(faPlatform(pack.platform)) + ' · ' + esc(fmtLocal(pack.created_at)) + ' · ' + esc(pack.reason || '') + '</div><pre class="code pack-text">' + esc(pack.text || '') + '</pre></div>');
      });
      html.push('</section>');
    }

    var body = $('#modal-body');
    if (body) { body.innerHTML = html.join(''); }
    var modal = $('#modal');
    if (modal) { modal.classList.remove('hidden'); }
  }

  function closeModal() {
    var modal = $('#modal');
    var body = $('#modal-body');
    if (modal) { modal.classList.add('hidden'); }
    if (body) { body.innerHTML = ''; }
  }

  // -------------------------------------------------------------------------
  // Click handling (delegated, so re-rendered panels keep working)
  // -------------------------------------------------------------------------
  async function handleAction(action, el) {
    var id = el.getAttribute('data-id') || '';
    var platform = el.getAttribute('data-platform') || '';

    if (action === 'refresh-bundle') { await loadBundle(true); return; }
    if (action === 'lock') { lockApp(); return; }
    if (action === 'open-post') { openPost(id); return; }
    if (action === 'close-modal') { closeModal(); return; }

    if (action === 'toggle-pause-global') {
      var mode = el.getAttribute('data-mode') === 'resume' ? 'resume' : 'pause';
      await sendCommand(mode, {});
      return;
    }
    if (action === 'toggle-platform') {
      var mode2 = el.getAttribute('data-mode') === 'resume' ? 'resume' : 'pause';
      if (platform) { await sendCommand(mode2, { platform: platform }); }
      return;
    }
    if (action === 'post-ok' || action === 'post-now' || action === 'post-reject' || action === 'post-pin') {
      if (!id) { return; }
      var params = { post_id: id };
      if (platform) { params.platform = platform; }
      var command = 'ok';
      if (action === 'post-now') { command = 'now'; }
      else if (action === 'post-reject') { command = 'reject'; }
      else if (action === 'post-pin') { command = 'pin'; }
      await sendCommand(command, params);
      return;
    }
    if (action === 'post-skip') {
      if (!id) { return; }
      var skipParams = { post_id: id };
      if (platform) { skipParams.platform = platform; }
      var reason = el.getAttribute('data-reason');
      if (reason) { skipParams.reason = reason; }
      await sendCommand('skip', skipParams);
      return;
    }
    if (action === 'post-edit') {
      var textEl = $('#edit-text');
      var platEl = $('#edit-platform');
      var text = textEl ? textEl.value.trim() : '';
      if (!text) { showToast('متن جدید خالی است.', true); return; }
      var editParams = { post_id: id, text: text };
      if (platEl && platEl.value) { editParams.platform = platEl.value; }
      await sendCommand('edit', editParams);
      return;
    }
    if (action === 'post-reschedule') {
      var atEl = $('#reschedule-at');
      if (!atEl || !atEl.value) { showToast('ابتدا زمان جدید را انتخاب کن.', true); return; }
      var atText = atEl.value.split('T').join(' ');
      if (atText.length === 16) { atText += ':00'; }
      var resParams = { post_id: id, at: atText };
      var rp = $('#reschedule-platform');
      if (rp && rp.value) { resParams.platform = rp.value; }
      await sendCommand('reschedule', resParams);
      return;
    }
    if (action === 'submit-note') {
      var noteEl = $('#note-input');
      var note = noteEl ? noteEl.value.trim() : '';
      if (!note) { showToast('متن یادداشت خالی است.', true); return; }
      var okNote = await sendCommand('note', { text: note });
      if (okNote && noteEl) { noteEl.value = ''; }
      return;
    }
    if (action === 'tool-verify') {
      var toolId = el.getAttribute('data-tool') || '';
      if (!toolId) { return; }
      var select = $('#tool-status-' + toolId);
      var verifyParams = { tool_id: toolId };
      if (select && select.value) { verifyParams.status = select.value; }
      await sendCommand('verify_tool', verifyParams);
      return;
    }
    if (action === 'save-settings') {
      var repoEl = $('#setting-repo');
      var branchEl = $('#setting-branch');
      var tokenEl = $('#setting-token');
      var repoVal = repoEl ? repoEl.value.trim() : '';
      if (repoVal.indexOf('/') === -1) { showToast('نام مخزن را به شکل owner/repo وارد کن.', true); return; }
      LuminaApi.setRepo(repoVal);
      if (branchEl) { LuminaApi.setBranch(branchEl.value.trim() || 'main'); }
      if (tokenEl && tokenEl.value.trim()) { LuminaApi.setToken(tokenEl.value.trim()); }
      state.config = await LuminaApi.loadConfig();
      if (tokenEl) { tokenEl.value = ''; }
      renderSettings();
      showToast('تنظیمات در این مرورگر ذخیره شد.', false);
      return;
    }
    if (action === 'clear-token') {
      LuminaApi.setToken('');
      renderSettings();
      showToast('توکن از این مرورگر پاک شد.', false);
      return;
    }
    if (action === 'check-token') {
      var statusEl = $('#token-status');
      if (statusEl) { statusEl.textContent = 'در حال بررسی توکن…'; statusEl.className = 'status'; }
      try {
        var result = await LuminaApi.checkRepo(state.config);
        if (statusEl) {
          statusEl.textContent = result.message;
          statusEl.className = 'status' + (result.ok ? '' : ' error');
        }
      } catch (err) {
        if (statusEl) { statusEl.textContent = errorText(err); statusEl.className = 'status error'; }
      }
      return;
    }
  }

  function wireEvents() {
    var form = $('#unlock-form');
    if (form) { form.addEventListener('submit', handleUnlock); }

    document.addEventListener('click', function (ev) {
      var target = ev.target;
      if (!target || !target.closest) { return; }
      var tabBtn = target.closest('[data-tab]');
      if (tabBtn) {
        switchTab(tabBtn.getAttribute('data-tab'));
        return;
      }
      var actionEl = target.closest('[data-action]');
      if (!actionEl) { return; }
      ev.preventDefault();
      handleAction(actionEl.getAttribute('data-action'), actionEl);
    });

    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') { closeModal(); }
    });
  }

  async function init() {
    wireEvents();
    try {
      state.config = await LuminaApi.loadConfig();
    } catch (err) {
      state.config = null;
    }
    var input = $('#passphrase');
    if (input) { input.focus(); }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
