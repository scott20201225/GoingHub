// The original dashboard owns authentication, data and navigation. Reuse its
// controls so this optional layout shares their listeners and live updates.
(function () {
  'use strict';
  const root = document.documentElement;
  const $ = (selector) => document.querySelector(selector);
  const choice = $('#inkLayoutOption');
  if (!window.__NEXT_UI__ || !choice) return;
  const enabled = root.hasAttribute('data-ink');
  choice.hidden = false;
  if (!enabled) return;

  const logo =
    '<svg class="wbMark" viewBox="0 0 42 30" aria-hidden="true"><path fill="currentColor" d="M0 3h8.6l5 15L19.1 3h7.4L17 28H9.2L0 3Zm20 19.4 4.5-11.9 2.8 7.7L33 3h8.5l-10 25h-8.9Z"/></svg>';
  // Markup passed here is always static. Runtime strings use textContent.
  function make(tag, cls, markup = '') {
    const el = document.createElement(tag);
    el.className = cls;
    if (markup) el.innerHTML = markup;
    return el;
  }
  const glyph = {
    copy: 'M10 8h9a2 2 0 012 2v9a2 2 0 01-2 2h-9a2 2 0 01-2-2v-9a2 2 0 012-2ZM15 5a2 2 0 00-2-2H5a2 2 0 00-2 2v8a2 2 0 002 2',
    layers: 'M3 7l9-4 9 4-9 4zM3 12l9 4 9-4M3 17l9 4 9-4',
    filter: 'M3 5h18M6 12h12M9 19h6',
    list: 'M3 7h3m4 0h11M3 17h11m4 0h3M10 7a2 2 0 11-4 0 2 2 0 014 0m8 10a2 2 0 11-4 0 2 2 0 014 0',
    tools: 'M6 12a1 1 0 11-2 0 1 1 0 012 0Zm7 0a1 1 0 11-2 0 1 1 0 012 0Zm7 0a1 1 0 11-2 0 1 1 0 012 0Z',
    plus: 'M12 5v14M5 12h14',
    arrow: 'M5 12h14m-6-6 6 6-6 6',
    activity: 'M2 12h5l3-9 4 18 3-9h5',
  };
  const icon = (k) =>
    '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="' +
    glyph[k] +
    '"/></svg>';
  function button(label, k, fn) {
    const b = make('button', 'ink-btn', icon(k));
    const title = make('span', '');
    title.textContent = label;
    b.append(title);
    b.type = 'button';
    b.title = label;
    b.setAttribute('aria-label', label);
    b.addEventListener('click', fn);
    return b;
  }
  function toggle(label, k, el, id, cls = 'ink-show') {
    el.id = el.id || id;
    const b = button(label, k, () => {
      const on = el.classList.toggle(cls);
      b.setAttribute('aria-expanded', on);
    });
    b.setAttribute('aria-expanded', 'false');
    b.setAttribute('aria-controls', el.id);
    return b;
  }

  function signIn() {
    const gate = $('#panelGate'),
      password = $('#panelPwdInput'),
      remember = $('#panelRemember');
    const form = password.parentElement,
      check = remember.closest('label'),
      enter = form.querySelector('button');
    const message = $('#panelLoginMsg'),
      hint = $('#panelDefaultHint'),
      warning = $('#panelCryptoWarning');
    // Keep gate visibility and both runtime warning states under the existing
    // login handler's control. Never recreate the password or remember fields.
    const display = gate.style.display;
    gate.removeAttribute('style');
    gate.style.display = display;
    for (const el of [password, check, remember, message, enter, form]) el.removeAttribute('style');
    form.classList.add('ink-form');
    password.removeAttribute('placeholder');
    check.classList.add('ink-check');
    const fields = make(
      'div',
      'ink-fields',
      '<h1>登录控制台</h1><label class="ink-label" for="panelPwdInput">面板密码</label>'
    );
    const secret = make(
      'div',
      'ink-secret',
      '<button id="inkReveal" type="button" aria-label="显示密码" title="显示密码" aria-pressed="false"> <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"><path d="M2 12C4 7.8 7.3 5 12 5s8 2.8 10 7c-2 4.2-5.3 7-10 7s-8-2.8-10-7Z"/><circle cx="12" cy="12" r="3"/><path class="ink-hide" d="m4 4 16 16"/></svg> </button>'
    );
    const reveal = secret.querySelector('button');
    secret.prepend(password);
    enter.id = 'inkEnter';
    enter.innerHTML = '<span>登录</span>' + icon('arrow');
    message.setAttribute('role', 'alert');
    fields.append(secret, check, message, enter, hint, warning);
    form.replaceChildren(fields);
    const art = make(
      'div',
      'ink-art',
      '<canvas id="inkWave"></canvas><div class="ink-wordmark">' +
        logo +
        '<b>WorkBuddy</b><span>Hub</span></div>'
    );
    art.setAttribute('aria-hidden', 'true');
    gate.prepend(art);
    function show(on) {
      password.type = on ? 'text' : 'password';
      reveal.setAttribute('aria-pressed', String(on));
      reveal.title = on ? '隐藏密码' : '显示密码';
      reveal.setAttribute('aria-label', reveal.title);
    }
    reveal.addEventListener('click', () => show(password.type === 'password'));
    new MutationObserver(() => {
      if (password.disabled) show(false);
    }).observe(password, { attributes: true, attributeFilter: ['disabled'] });
    // A stationary line study, redrawn only when the login panel changes size.
    const canvas = $('#inkWave');
    function draw() {
      const w = canvas.clientWidth,
        h = canvas.clientHeight;
      if (!w || !h) return;
      const d = Math.min(3, Math.max(2, devicePixelRatio || 1));
      canvas.width = w * d;
      canvas.height = h * d;
      const ctx = canvas.getContext('2d');
      if (!ctx) return;
      ctx.scale(d, d);
      const small = w / h > 1.4;
      const scale = small ? Math.min(w * 0.67, h * 1.22) : Math.min(w * 1.14, h * 0.74);
      const cx = w * 0.5,
        cy = h * (small ? 0.98 : 0.6);
      ctx.translate(cx, cy);
      ctx.scale(scale, scale);
      const { cos, sin, exp, PI } = Math;
      const steps = 540,
        depth = small ? 28 : 63;
      for (let i = 0; i < depth; i++) {
        const t = i / (depth - 1);
        ctx.beginPath();
        for (let j = 0; j <= steps; j++) {
          const x = -1.4 + (2.8 * j) / steps;
          const u = x - 0.32 * t;
          const ridge = -0.44 * exp(-((u - 0.105) ** 2) / 0.062);
          const roll = 0.19 * exp(-((u + 0.22) ** 2) / 0.076);
          const y =
            (t - 0.48) * 0.44 +
            ridge * (0.62 + 0.38 * cos(PI * t)) +
            roll * sin(PI * (0.32 + 0.99 * t)) -
            0.12 * cos(u * 5.2 + t * 3.4) +
            0.15 * sin(3.55 * x - 1.7 * t) +
            0.09 * x +
            0.055;
          j ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
        }
        ctx.lineTo(1.4, 1.5);
        ctx.lineTo(-1.4, 1.5);
        ctx.closePath();
        ctx.fillStyle = '#0c0c0c';
        ctx.fill();
        ctx.lineWidth = 0.97 / Math.max(540, scale);
        ctx.strokeStyle =
          'rgba(255,255,255,' + (0.23 + 0.57 * Math.pow(Math.sin(Math.PI * (0.12 + 0.88 * t)), 1.5)) + ')';
        ctx.stroke();
      }
    }
    if (typeof ResizeObserver === 'function') new ResizeObserver(draw).observe(canvas);
    draw();
  }
  function sidebar() {
    $('.next-brand-mark').innerHTML = logo;
    $('.next-brand-text span').textContent = 'Hub';
    const side = $('.next-side-status'),
      live = $('#liveStrip');
    side.innerHTML = '<span class="next-status-dot"></span><span class="ink-status"></span>';
    function report() {
      const online = live.classList.contains('online');
      side.classList.toggle('ready', online);
      const text = online ? '网关在线' : '等待连接';
      side.title = text;
      $('.ink-status').textContent = text;
    }
    new MutationObserver(report).observe(live, { attributes: true, attributeFilter: ['class'] });
    report();
    // Custom CSS labels do not participate in the text-node translator.
    function captions() {
      const i18n = window.WB_I18N;
      const t =
        i18n.current() === 'en'
          ? i18n.translate
          : i18n.current() === 'zh-Hant'
            ? i18n.translateHant
            : (s) => s;
      $('#nextPageTitle').dataset.inkConsole = t('控制台');
      $('#nextRealmToggle').dataset.inkView = t('视图');
    }
    captions();
    new MutationObserver(captions).observe(root, { attributes: true, attributeFilter: ['data-lang'] });
  }
  function overview() {
    const live = $('#liveStrip'),
      health = $('#pulseHealth');
    const regions = $('#pageOverview .realm-cards-grid');
    const head = make('div', 'ink-head', '<h1>网关总览</h1>'),
      tools = make('div', 'ink-actions');
    const api = button('复制接口地址', 'copy', async () => {
      try {
        await writeClipboard(location.origin + '/v1');
        toast('已复制接口地址', 'ok');
      } catch {
        toast('复制失败，请在接入页查看接口地址', 'bad');
      }
    });
    api.classList.add('ink-black');
    tools.append(toggle('出口详情', 'layers', regions, 'inkRegions'), api);
    head.append(tools);
    regions.before(head);
    const switcher = $('#nextRealmPill');
    const place = () => {
      const home = $('#pageOverview').classList.contains('active');
      if (home && switcher.parentElement !== head) tools.before(switcher);
      if (!home && switcher.parentElement === head) $('#nextTopbarActions').prepend(switcher);
    };
    new MutationObserver(place).observe($('#pageOverview'), {
      attributes: true,
      attributeFilter: ['class'],
    });
    place();
    const stack = make('div', 'ink-stack');
    $('#pulse').append(stack);
    stack.append(live, health);
    live.querySelector('h2').insertAdjacentHTML('afterbegin', icon('activity'));
    $('#pulseHealth button').insertAdjacentHTML('beforeend', icon('arrow'));
  }
  function requestTools() {
    const recent = $('#recentRequestsSection'),
      bar = recent.querySelector('.tw-section-head');
    const options = bar.querySelector('.tw-inline-actions'),
      filters = recent.querySelector('.recent-filterbar');
    options.classList.add('ink-options');
    bar.after(options);
    const panel = make('div', 'ink-actions');
    const filt = toggle('筛选', 'filter', filters, 'inkRecentFilters');
    panel.append(filt, toggle('显示设置', 'list', options, 'inkRecentOptions'));
    bar.append(panel);
    const check = () => {
      filt.classList.toggle(
        'ink-filtered',
        [...filters.querySelectorAll('input[type=search],select')].some((e) =>
          e.tagName === 'INPUT' ? e.value.trim() : e.selectedIndex > 0
        )
      );
    };
    filters.addEventListener('input', check);
    filters.addEventListener('change', check);
    new MutationObserver(check).observe($('#recentFilterCount'), { childList: true });
    check();
  }
  function accountTools() {
    const ac = $('#accountToolbar');
    $('#accountsHeader .tw-page-title').textContent = '账号管理';
    const add = ac.querySelector('button:first-child');
    add.innerHTML = icon('plus') + '添加账号';
    add.classList.add('ink-btn', 'ink-black');
    const tools = toggle('更多工具', 'tools', ac, '', 'ink-tools');
    ac.insertBefore(tools, ac.querySelector('.tb-group'));
    const upload = ac.querySelector('button[onclick="openImport()"]');
    if (upload) {
      upload.classList.add('ink-import');
      tools.before(upload);
    }
    const filtersAc = $('#accountsBody .acct-filterbar');
    const acctToggle = toggle('筛选', 'filter', filtersAc, 'inkAcctFilters');
    acctToggle.classList.add('ink-acct-filter');
    const query = $('#accountSearchFilter');
    const search = make('div', 'ink-find');
    search.append(query, acctToggle);
    filtersAc.before(search);
    const activeFilter = () => {
      const has = [...filtersAc.querySelectorAll('select')].some((e) => e.selectedIndex > 0);
      acctToggle.classList.toggle('ink-filtered', has);
    };
    filtersAc.addEventListener('change', activeFilter);
    new MutationObserver(activeFilter).observe($('#accountFilterCount'), { childList: true });
    activeFilter();
  }
  function smallScreens() {
    const sheet = $('#nextMoreSheet');
    const dimSheet = () => {
      sheet.inert = !sheet.classList.contains('open');
    };
    new MutationObserver(dimSheet).observe(sheet, { attributes: true, attributeFilter: ['class'] });
    dimSheet();
    const tabBars = new WeakSet();
    function watchTabs() {
      for (const el of document.querySelectorAll(
        '.next-subtabs,#pageApi .page-sidebar .page-nav,#nextSettingsGroups'
      )) {
        if (tabBars.has(el)) continue;
        tabBars.add(el);
        function update() {
          if (!el.clientWidth) return;
          const max = el.scrollWidth - el.clientWidth;
          el.classList.toggle('ink-scroll', max > 1);
          el.style.setProperty('--edge-l', el.scrollLeft > 2 ? '21px' : '0px');
          el.style.setProperty('--edge-r', el.scrollLeft < max - 2 ? '21px' : '0px');
        }
        function center() {
          const selected = el.querySelector(
            'button.active,button[aria-selected=true],button[aria-pressed=true]'
          );
          if (selected && el.clientWidth > 0 && el.scrollWidth > el.clientWidth + 1) {
            const a = el.getBoundingClientRect(),
              b = selected.getBoundingClientRect();
            if (b.right > a.right - 18 || b.left < a.left + 18)
              el.scrollLeft += b.left - a.left - (a.width - b.width) / 2;
          }
          update();
        }
        el.addEventListener('scroll', update, { passive: true });
        new ResizeObserver(center).observe(el);
        new MutationObserver(center).observe(el, {
          subtree: true,
          attributes: true,
          attributeFilter: ['aria-selected', 'aria-pressed', 'class'],
        });
        center();
      }
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', watchTabs);
    watchTabs();
    window.addEventListener('load', watchTabs);
    const nav = $('#nextNav'),
      sub = $('#nextSidebarSettingsSub');
    const scrollToActive = () => {
      const btn = nav.querySelector('.next-nav-sub-item.active:not([hidden])');
      if (!btn || !btn.offsetWidth) return;
      const group = sub.getBoundingClientRect(),
        bounds = nav.getBoundingClientRect(),
        hit = btn.getBoundingClientRect();
      if (group.bottom > bounds.bottom - 12 && group.height + 64 < bounds.height)
        nav.scrollTop += group.bottom - bounds.bottom + 48;
      else if (hit.bottom > bounds.bottom || hit.top < bounds.top)
        nav.scrollTop += hit.top - bounds.top - 38;
    };
    new MutationObserver(() => requestAnimationFrame(scrollToActive)).observe(sub, {
      subtree: true,
      attributes: true,
      attributeFilter: ['class', 'hidden'],
    });
  }
  signIn();
  sidebar();
  overview();
  requestTools();
  accountTools();
  if (typeof ResizeObserver === 'function') smallScreens();
})();
