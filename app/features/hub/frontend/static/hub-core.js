/* Producer Hub: shared page machinery (spec producer-hub).
 *
 * - Every string from the API goes into the page as text (h() makes text nodes; nothing here sets
 *   raw markup from data), so member-written content can never run as markup (A16).
 * - Boosted navigation re-runs this file; it only defines functions and mounts roots that are not
 *   mounted yet, so a second visit works and nothing is bound twice.
 */
(function () {
  'use strict';

  var Hub = (window.Hub = window.Hub || {});

  /* ---------- DOM ---------- */
  function h(tag, attrs) {
    var el = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (key) {
        var value = attrs[key];
        if (value === null || value === undefined || value === false) return;
        if (key === 'class') el.className = value;
        else if (key === 'text') el.textContent = value;
        else if (key.slice(0, 2) === 'on' && typeof value === 'function') el.addEventListener(key.slice(2), value);
        else if (key === 'dataset') Object.keys(value).forEach(function (k) { el.dataset[k] = value[k]; });
        else if (value === true) el.setAttribute(key, '');
        else el.setAttribute(key, String(value));
      });
    }
    for (var i = 2; i < arguments.length; i++) append(el, arguments[i]);
    return el;
  }
  function append(el, child) {
    if (child === null || child === undefined || child === false) return;
    if (Array.isArray(child)) { child.forEach(function (c) { append(el, c); }); return; }
    el.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  function clear(el) { while (el.firstChild) el.removeChild(el.firstChild); return el; }
  Hub.h = h;
  Hub.clear = clear;

  // A link only ever goes to a path in this app, or to an https:// URL the server already checked.
  Hub.safeHref = function (href) {
    if (typeof href !== 'string') return '#';
    if (href.charAt(0) === '/' && href.charAt(1) !== '/') return href;
    if (/^https:\/\//i.test(href)) return href;
    return '#';
  };

  /* ---------- icons (static markup, no data) ---------- */
  var ICONS = {
    plus: 'M12 5v14M5 12h14',
    send: 'M22 2 11 13M22 2l-7 20-4-9-9-4 20-7z',
    chat: 'M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z',
    more: 'M12 6h.01M12 12h.01M12 18h.01',
    search: 'M21 21l-4.35-4.35M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16z',
    back: 'M15 18l-6-6 6-6',
    cart: 'M6 6h15l-1.5 9h-12zM6 6 5 3H2M9 20a1 1 0 1 0 0-2 1 1 0 0 0 0 2zM18 20a1 1 0 1 0 0-2 1 1 0 0 0 0 2z',
    calendar: 'M8 2v4M16 2v4M3 10h18M5 4h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z',
    link: 'M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7',
    like: 'M7 10v11M15 5.9 14 10h5.8a2 2 0 0 1 2 2.3l-1.4 7A2 2 0 0 1 18.4 21H7V10l4-8a3.1 3.1 0 0 1 4 3.9z',
    celebrate: 'M12 3v3M18.4 5.6l-2.1 2.1M21 12h-3M5.6 5.6l2.1 2.1M3 12h3M8 21l3-9 5 5-8 4z',
    insightful: 'M9 18h6M10 22h4M12 2a7 7 0 0 0-4 12.7V16h8v-1.3A7 7 0 0 0 12 2z'
  };
  Hub.icon = function (name) {
    var svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    var path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    path.setAttribute('d', ICONS[name] || '');
    svg.appendChild(path);
    return svg;
  };

  /* ---------- API ---------- */
  function csrf() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') : '';
  }
  Hub.api = function (method, path, body, signal) {
    var opts = { method: method, signal: signal, credentials: 'same-origin', headers: { Accept: 'application/json' } };
    if (method !== 'GET') {
      opts.headers['X-CSRFToken'] = csrf();
      if (body !== undefined) {
        opts.headers['Content-Type'] = 'application/json';
        opts.body = JSON.stringify(body);
      }
    }
    return fetch('/api/hub' + path, opts).then(function (res) {
      if (res.status === 204) return {};
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok) {
          var err = new Error((data && data.error) || 'Something went wrong. Try again.');
          err.status = res.status;
          err.errors = data && data.errors;
          throw err;
        }
        return data;
      });
    });
  };

  /* ---------- formatting ---------- */
  Hub.when = function (iso) {
    if (!iso) return '';
    var d = new Date(iso);
    var secs = (Date.now() - d.getTime()) / 1000;
    if (secs >= 0 && secs < 60) return 'just now';
    if (secs >= 0 && secs < 3600) return Math.floor(secs / 60) + 'm ago';
    if (secs >= 0 && secs < 86400) return Math.floor(secs / 3600) + 'h ago';
    if (secs >= 0 && secs < 604800) return Math.floor(secs / 86400) + 'd ago';
    return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: d.getFullYear() === new Date().getFullYear() ? undefined : 'numeric' });
  };
  Hub.dateTime = function (iso) {
    if (!iso) return '';
    return new Date(iso).toLocaleString(undefined, { weekday: 'short', day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit' });
  };
  Hub.money = function (amount, currency) {
    var n = Number(amount);
    try { return new Intl.NumberFormat(undefined, { style: 'currency', currency: currency || 'NZD' }).format(n); }
    catch (e) { return (currency || '') + ' ' + n.toFixed(2); }
  };
  Hub.label = function (value) {
    return String(value || '').replace(/_/g, ' ').replace(/^./, function (c) { return c.toUpperCase(); });
  };

  /* ---------- people ---------- */
  Hub.face = function (card, opts) {
    opts = opts || {};
    var cls = 'hub-face' + (opts.biz ? ' hub-face--biz' : '') + (opts.lg ? ' hub-face--lg' : '') + (card && card.active === false ? ' hub-face--former' : '');
    var initials = (card && card.initials) || '?';
    if (card && card.id && card.active !== false && opts.href !== false) {
      return h('a', { class: cls, href: opts.biz ? '/hub/businesses/' + card.id : '/hub/members/' + card.id, 'aria-hidden': 'true', tabindex: '-1' }, initials);
    }
    return h('span', { class: cls, 'aria-hidden': 'true' }, initials);
  };
  Hub.who = function (card, meta) {
    var name = card && card.active !== false && card.id
      ? h('a', { class: 'hub-who__name', href: '/hub/members/' + card.id }, card.name)
      : h('b', null, (card && card.name) || 'Former member');
    var line = [];
    if (card && card.job_title) line.push(card.job_title);
    if (card && card.business) line.push(card.business.name);
    if (meta) line.push(meta);
    return h('div', { class: 'hub-who' }, name, line.length ? h('small', null, line.join(' · ')) : null);
  };

  /* ---------- feedback ---------- */
  var toastTimer;
  Hub.toast = function (root, message) {
    var el = root.querySelector('[data-hub-toast]');
    if (!el) return;
    el.textContent = message;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.hidden = true; }, 3200);
  };
  Hub.fail = function (root, err) { Hub.toast(root, (err && err.message) || 'Something went wrong. Try again.'); };
  Hub.empty = function (title, text, action) {
    return h('div', { class: 'hub-card hub-empty' }, h('h2', { class: 'hub-h2' }, title), h('p', { class: 'hub-cap' }, text), action || null);
  };
  Hub.loading = function () {
    return h('div', { class: 'hub-loading' }, h('span', { class: 'hub-spinner', 'aria-hidden': 'true' }), 'Loading…');
  };
  Hub.errorCard = function (err) {
    var text = err && err.status === 404 ? 'This isn’t here any more, or you can’t see it.' : (err && err.message) || 'Something went wrong.';
    return h('div', { class: 'hub-card hub-empty' }, h('h2', { class: 'hub-h2' }, err && err.status === 404 ? 'Not found' : 'We couldn’t load this'),
      h('p', { class: 'hub-cap' }, text), h('a', { class: 'hub-btn', href: '/hub' }, 'Back to Hub'));
  };

  /* ---------- bottom sheet ---------- */
  Hub.sheet = function (root, title, build) {
    var dialog = root.querySelector('[data-hub-sheet]');
    root.querySelector('[data-hub-sheet-title]').textContent = title;
    var body = clear(root.querySelector('[data-hub-sheet-body]'));
    var close = function () { if (dialog.open) dialog.close(); };
    append(body, build(close));
    if (!dialog.open) dialog.showModal();
    var first = body.querySelector('input, textarea, select');
    if (first) setTimeout(function () { first.focus(); }, 30);
    return close;
  };

  /* ---------- forms ---------- */
  Hub.field = function (label, control, hint) {
    return h('label', { class: 'hub-field' }, h('span', null, label), control, hint ? h('small', null, hint) : null);
  };
  Hub.input = function (name, attrs) { return h('input', Object.assign({ class: 'hub-input', name: name }, attrs || {})); };
  Hub.textarea = function (name, attrs) { var t = h('textarea', Object.assign({ class: 'hub-textarea', name: name }, attrs || {})); if (attrs && attrs.value) t.value = attrs.value; return t; };
  Hub.select = function (name, options, value, attrs) {
    var s = h('select', Object.assign({ class: 'hub-select', name: name }, attrs || {}));
    options.forEach(function (o) {
      var opt = h('option', { value: o[0] }, o[1]);
      if (String(o[0]) === String(value)) opt.selected = true;
      s.appendChild(opt);
    });
    return s;
  };
  Hub.formData = function (form) {
    var out = {};
    Array.prototype.forEach.call(form.elements, function (el) {
      if (!el.name || el.disabled) return;
      if (el.type === 'checkbox') out[el.name] = el.checked;
      else out[el.name] = el.value;
    });
    return out;
  };
  Hub.showErrors = function (form, err) {
    var box = form.querySelector('[data-hub-form-error]');
    if (!box) { box = h('p', { class: 'hub-error', 'data-hub-form-error': true, role: 'alert' }); form.insertBefore(box, form.firstChild); }
    var msg = err.message;
    if (err.errors) {
      var keys = Object.keys(err.errors);
      if (keys.length > 1) msg = keys.map(function (k) { return Hub.label(k) + ': ' + err.errors[k]; }).join(' ');
    }
    box.textContent = msg;
  };
  Hub.submitting = function (form, busy) {
    Array.prototype.forEach.call(form.querySelectorAll('button[type="submit"]'), function (b) { b.disabled = busy; });
  };

  /* ---------- menus ---------- */
  Hub.menu = function (items) {
    var wrap = h('div', { class: 'hub-menu' });
    var list = h('div', { class: 'hub-menu__list', role: 'menu', hidden: true });
    var btn = h('button', { type: 'button', class: 'hub-icon hub-icon--sm', 'aria-label': 'More actions', 'aria-haspopup': 'true', 'aria-expanded': 'false' }, Hub.icon('more'));
    btn.addEventListener('click', function (e) {
      e.stopPropagation();
      var open = list.hidden;
      list.hidden = !open;
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
    items.filter(Boolean).forEach(function (item) {
      list.appendChild(h('button', { type: 'button', role: 'menuitem', class: item.danger ? 'is-danger' : '', onclick: function () { list.hidden = true; item.run(); } }, item.label));
    });
    wrap.appendChild(btn);
    wrap.appendChild(list);
    return wrap;
  };

  /* ---------- the dock (phones) and header actions ---------- */
  Hub.actions = function (root, buttons) {
    var dock = clear(root.querySelector('[data-hub-dock]'));
    var head = h('div', { class: 'hub-head__actions hub-row hub-row--wrap' });
    if (!buttons || !buttons.length) { dock.hidden = true; return head; }
    buttons.forEach(function (b) {
      var make = function () {
        var external = b.href && /^https:\/\//i.test(b.href);
        var el = b.href
          ? h('a', { class: 'hub-btn' + (b.primary ? ' hub-btn--primary' : ''), href: b.href,
              rel: external ? 'noopener noreferrer nofollow' : null, target: external ? '_blank' : null })
          : h('button', { type: 'button', class: 'hub-btn' + (b.primary ? ' hub-btn--primary' : ''), onclick: b.run });
        if (b.icon) el.appendChild(Hub.icon(b.icon));
        el.appendChild(h('span', null, b.label));
        if (b.testid) el.setAttribute('data-testid', b.testid);
        return el;
      };
      head.appendChild(make());
      var docked = make();
      if (b.testid) docked.setAttribute('data-testid', b.testid + '-dock');
      dock.appendChild(docked);
    });
    dock.hidden = false;
    return head;
  };
  Hub.head = function (root, title, lede, buttons) {
    return h('div', { class: 'hub-head' }, h('div', null, h('h1', { class: 'hub-h1' }, title), lede ? h('p', { class: 'hub-lede' }, lede) : null), Hub.actions(root, buttons));
  };

  /* ---------- report and block, used by many pages ---------- */
  var REASONS = [['spam', 'Spam'], ['harassment', 'Harassment or abuse'], ['inappropriate', 'Inappropriate'], ['misleading', 'Misleading'], ['other', 'Something else']];
  Hub.report = function (root, type, id) {
    Hub.sheet(root, 'Report this', function (close) {
      var form = h('form', { class: 'hub-form', novalidate: true },
        h('p', { class: 'hub-cap' }, 'Hub admins look at every report. The member isn’t told who reported them.'),
        Hub.field('Why are you reporting it?', Hub.select('reason', REASONS, 'spam')),
        Hub.field('Anything else we should know?', Hub.textarea('details', { maxlength: '1000', rows: '3' })),
        h('div', { class: 'hub-form__actions' }, h('button', { type: 'button', class: 'hub-btn', onclick: close }, 'Cancel'),
          h('button', { type: 'submit', class: 'hub-btn hub-btn--primary' }, 'Send report')));
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        var data = Hub.formData(form);
        Hub.submitting(form, true);
        Hub.api('POST', '/reports', { target_type: type, target_id: id, reason: data.reason, details: data.details || null })
          .then(function () { close(); Hub.toast(root, 'Thanks. A Hub admin will take a look.'); })
          .catch(function (err) { Hub.showErrors(form, err); Hub.submitting(form, false); });
      });
      return form;
    });
  };
  Hub.block = function (root, member, done) {
    Hub.sheet(root, 'Block ' + member.name + '?', function (close) {
      return h('div', { class: 'hub-form' },
        h('p', null, 'You won’t see each other’s posts, comments or events, and neither of you can message the other. They aren’t told.'),
        h('div', { class: 'hub-form__actions' }, h('button', { type: 'button', class: 'hub-btn', onclick: close }, 'Cancel'),
          h('button', { type: 'button', class: 'hub-btn hub-btn--danger', 'data-testid': 'hub-confirm-block', onclick: function () {
            Hub.api('PUT', '/blocks/' + member.id).then(function () { close(); Hub.toast(root, 'Blocked.'); if (done) done(); }).catch(function (err) { Hub.fail(root, err); });
          } }, 'Block')));
    });
  };

  /* One update stream per mounted Hub page, including badges and open conversations. */
  function setCount(el, n) {
    if (!el) return;
    el.hidden = !n;
    el.textContent = n > 99 ? '99+' : String(n || '');
  }
  function startUpdates(ctx) {
    var root = ctx.root;
    var cursor = '';
    var lastActivity = Date.now();
    var timer;
    var request;
    var stopped = false;
    var topic = 'user:' + root.dataset.hubMember;
    var subscriptions = [];
    var live = false;
    var queued = false;
    var ready;
    var first = new Promise(function (resolve) { ready = resolve; });
    var activities = ['pointerdown', 'pointermove', 'keydown', 'scroll'];

    function active() { return Date.now() - lastActivity < 60000; }

    function schedule(delay) {
      clearTimeout(timer);
      if (stopped || !root.isConnected || document.hidden) return;
      var interval = live ? 60000 : (active() ? 5000 : 30000);
      timer = setTimeout(refresh, delay === undefined ? interval : delay);
    }

    // One cursor and timer, even when the same commit produces both kinds of hint.
    function changed() {
      if (document.hidden || stopped) return;
      if (request) queued = true;
      else schedule(0);
    }

    function refresh() {
      if (stopped || !root.isConnected || document.hidden || request) return;
      queued = false;
      request = new AbortController();
      var signal = request.signal;
      var more = false;
      Hub.api('GET', '/updates' + (cursor ? '?since=' + encodeURIComponent(cursor) : ''), undefined, signal)
        .then(function (data) {
          if (stopped || document.hidden || !root.isConnected || signal.aborted || !data.cursor) return;
          more = data.has_more;
          setCount(root.querySelector('[data-hub-unread-notifications]'), data.unread.notifications);
          setCount(root.querySelector('[data-hub-unread-messages]'), data.unread.messages);
          if (ctx.pendingMessages) ctx.pendingMessages.push.apply(ctx.pendingMessages, data.messages);
          return Promise.resolve(ctx.onMessages && data.messages.length ? ctx.onMessages(data.messages) : null)
            .then(function () { cursor = data.cursor; });
        }).catch(function () {})
        .finally(function () {
          request = null;
          if (!document.hidden) ready();
          schedule(more || queued ? 0 : undefined);
        });
    }

    function visibility() {
      clearTimeout(timer);
      if (document.hidden) {
        if (request) request.abort();
      } else {
        lastActivity = Date.now();
        changed();
      }
    }

    function activity() {
      var wasIdle = !active();
      lastActivity = Date.now();
      if (wasIdle && !request) schedule(0);
    }

    function stop(e) {
      if (e.target !== root) return;
      stopped = true;
      subscriptions.forEach(function (off) { off(); });
      clearTimeout(timer);
      if (request) request.abort();
      document.removeEventListener('visibilitychange', visibility);
      activities.forEach(function (name) { document.removeEventListener(name, activity, true); });
      ready();
    }

    var pulse = window.Pulse;
    if (root.dataset.hubMember && pulse && typeof pulse.on === 'function') {
      subscriptions.push(pulse.on(topic, 'hub.message', changed));
      subscriptions.push(pulse.on(topic, 'hub.notification', changed));
      if (typeof pulse.onStatus === 'function') {
        subscriptions.push(pulse.onStatus(function (status) {
          var granted = status === 'live' && typeof pulse.granted === 'function' && pulse.granted().includes(topic);
          if (live === granted) return;
          live = granted;
          changed();
        }));
      }
    }
    document.addEventListener('visibilitychange', visibility);
    activities.forEach(function (name) { document.addEventListener(name, activity, { capture: true, passive: true }); });
    root.addEventListener('htmx:beforeCleanupElement', stop);
    refresh();
    return first;
  }

  /* ---------- the shell: the workspace sheet and the section bar ---------- */
  function workspaces(root) {
    var open = root.querySelector('[data-hub-workspaces-open]');
    var sheet = root.querySelector('[data-hub-workspaces]');
    if (!open || !sheet) return;
    open.addEventListener('click', function () {
      if (!sheet.open) sheet.showModal();
      open.setAttribute('aria-expanded', 'true');
      var here = sheet.querySelector('[aria-current="page"]');
      if (here) here.focus();
    });
    sheet.querySelector('[data-hub-workspaces-close]').addEventListener('click', function () { sheet.close(); });
    sheet.addEventListener('click', function (e) { if (e.target === sheet) sheet.close(); });
    sheet.addEventListener('close', function () { open.setAttribute('aria-expanded', 'false'); });
  }
  function sections(root) {
    var bar = root.querySelector('[data-hub-sections]');
    if (!bar) return;
    var mark = function () {
      bar.toggleAttribute('data-scroll-start', bar.scrollLeft <= 1);
      bar.toggleAttribute('data-scroll-end', bar.scrollLeft + bar.clientWidth >= bar.scrollWidth - 1);
    };
    var here = bar.querySelector('[aria-current="page"]');
    if (here && bar.scrollWidth > bar.clientWidth) bar.scrollLeft = Math.max(0, here.getBoundingClientRect().left - bar.getBoundingClientRect().left - (bar.clientWidth - here.offsetWidth) / 2);
    bar.addEventListener('scroll', mark, { passive: true });
    window.addEventListener('resize', mark);
    root.addEventListener('htmx:beforeCleanupElement', function (e) { if (e.target === root) window.removeEventListener('resize', mark); });
    mark();
  }

  /* ---------- mount ---------- */
  Hub.pages = Hub.pages || {};
  Hub.mount = function () {
    document.querySelectorAll('[data-hub-root]:not([data-hub-mounted])').forEach(function (root) {
      root.setAttribute('data-hub-mounted', 'true');
      var ctx = {
        root: root,
        main: root.querySelector('[data-hub-main]'),
        id: root.getAttribute('data-hub-id') || null,
        pillars: JSON.parse(root.getAttribute('data-hub-pillars') || '{}'),
        admin: root.getAttribute('data-hub-admin') === 'true'
      };
      var dialog = root.querySelector('[data-hub-sheet]');
      root.querySelector('[data-hub-sheet-close]').addEventListener('click', function () { dialog.close(); });
      dialog.addEventListener('click', function (e) { if (e.target === dialog) dialog.close(); });
      root.addEventListener('click', function () {
        root.querySelectorAll('.hub-menu__list:not([hidden])').forEach(function (l) { l.hidden = true; });
      });
      workspaces(root);
      sections(root);
      var pageName = root.getAttribute('data-hub-page');
      var page = Hub.pages[pageName];
      if (pageName === 'conversation') ctx.pendingMessages = [];
      var updatesReady = startUpdates(ctx);
      ctx.main.setAttribute('aria-busy', 'true');
      Promise.resolve(pageName === 'conversation' ? updatesReady : undefined)
        .then(function () { return page && root.isConnected ? page(ctx) : null; })
        .catch(function (err) { clear(ctx.main).appendChild(Hub.errorCard(err)); })
        .then(function () { ctx.main.setAttribute('aria-busy', 'false'); });
    });
  };
})();
