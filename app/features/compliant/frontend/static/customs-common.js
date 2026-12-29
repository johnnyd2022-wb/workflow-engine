// Shared helpers for the three Customs pages (entry, stock, settings). Pure functions only:
// each page script binds to its own root, so a boosted visit re-binds without a window flag.
(function () {
  'use strict';

  function csrf() { var m = document.querySelector('meta[name="csrf-token"]'); return m ? m.getAttribute('content') : ''; }

  async function api(method, url, body, extraHeaders) {
    var headers = Object.assign({ Accept: 'application/json' }, extraHeaders || {});
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (method !== 'GET') headers['X-CSRFToken'] = csrf();
    var res = await fetch(url, { method: method, credentials: 'include', headers: headers, body: body === undefined ? undefined : JSON.stringify(body) });
    var data = {}; try { data = await res.json(); } catch (_) {}
    if (!res.ok) { var err = new Error(data.error || ('Request failed (' + res.status + ')')); err.status = res.status; err.data = err.body = data; throw err; }
    return data;
  }

  // GL-U03: one key per thing being saved, kept across retries, so a save whose reply was lost
  // isn't added twice. Dropped once it saves, or when the server says no (the next try is new).
  function saveKey() {
    return window.crypto && window.crypto.randomUUID ? window.crypto.randomUUID() : 'k-' + Date.now().toString(36) + Math.random().toString(36).slice(2);
  }
  function keepKeyAfter(err) { return !err || !err.status || err.status >= 500 || err.status === 401; }

  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (attrs[k] == null) return;
      if (k === 'text') n.textContent = attrs[k];
      else if (k === 'className') n.className = attrs[k];
      else n.setAttribute(k, attrs[k]);
    });
    (kids || []).forEach(function (k) { if (k) n.append(k); });
    return n;
  }

  function fmtDate(iso) { if (!iso) return '—'; var d = new Date(iso + 'T00:00:00'); return isNaN(d) ? iso : d.toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' }); }
  function shortDate(iso) { if (!iso) return '—'; var d = new Date(iso + 'T00:00:00'); return isNaN(d) ? iso : d.toLocaleDateString('en-NZ', { day: 'numeric', month: 'short' }); }
  function money(v) { return v == null ? '—' : '$' + Number(v).toLocaleString('en-NZ', { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  function wholeMoney(v) { return v == null ? '—' : '$' + Number(v).toLocaleString('en-NZ', { maximumFractionDigits: 0 }); }
  function num(v, dp) { return v == null ? '—' : Number(v).toLocaleString('en-NZ', { minimumFractionDigits: dp, maximumFractionDigits: dp }); }
  function qty(v) { return v == null ? '—' : Number(v).toLocaleString('en-NZ', { maximumFractionDigits: 3 }); }
  function todayIso() { return window.localIsoDate(); }
  function daysUntil(iso) { return Math.round((new Date(iso + 'T00:00:00') - new Date(todayIso() + 'T00:00:00')) / 86400000); }
  // "12 Oct" this year, "12 Oct 2027" otherwise: a date without its year can read as the wrong one.
  function dayMonth(iso) {
    if (!iso) return '—';
    return String(iso).slice(0, 4) === todayIso().slice(0, 4) ? shortDate(iso) : fmtDate(iso);
  }
  // "1 bottle", "2 bottles": the stock unit, singular for one.
  function amount(q, unit) {
    var n = Number(q); var u = unit || '';
    if (n === 1 && /s$/.test(u)) u = u.slice(0, -1);
    return qty(q) + (u ? ' ' + u : '');
  }
  function plural(n, word, many) { return n + ' ' + (n === 1 ? word : (many || word + 's')); }
  function displayReference(reference) {
    if (!/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/i.test(reference || '')) return reference;
    return reference.startsWith('tasting-stock:') ? 'Tasting stock' : 'Reference unavailable';
  }

  function stockProductKey(lot) {
    if (!lot.source_output_id || !lot.process_id) return lot.id;
    return JSON.stringify([lot.process_id, lot.source_output_id, lot.stage, lot.unit]);
  }

  // Errors go to the page's one error line; console too, so the screenshot harness sees them.
  // A "Loading…" placeholder ([data-loading]) still on the page when something fails never
  // finished: it says so, rather than spinning beside the error (GL-U04).
  function failer(page) {
    var box = page.querySelector('[data-compliant-error]');
    return function (msg) {
      // Leaving the page cuts its requests off; that is not an error to show or log.
      if (msg && window.__coreApiPageUnloading) return;
      if (msg) console.error('[customs]', msg);
      if (box) { box.textContent = msg || ''; box.hidden = !msg; }
      if (msg) markNotLoaded(page);
    };
  }
  function markNotLoaded(scope) {
    scope.querySelectorAll('[data-loading]').forEach(function (node) {
      node.textContent = 'Not loaded. Reload the page to try again.';
      node.removeAttribute('data-loading');
      node.setAttribute('data-not-loaded', '');
    });
  }

  // A small "fact" for summary strips and cards: a label, a value, and a line of context.
  function fact(label, value, note, tone) {
    return el('div', { className: 'customs-fact' + (tone ? ' customs-fact--' + tone : '') }, [
      el('span', { className: 'customs-fact__label', text: label }),
      el('strong', { className: 'customs-fact__value', text: value }),
      note ? el('span', { className: 'customs-fact__note', text: note }) : null,
    ]);
  }

  // IMG-COMPLIANT: Core's product photo frame (product-image.js), or its placeholder when there is
  // no photo. Decorative: the product's name is always written beside it.
  function productImage(url, size) {
    return window.ProductImage ? window.ProductImage.thumbnail(url || '', size || 'compact', '') : null;
  }

  // A row of stock lots shows a photo only when every lot in it has the same one (Core's rule).
  // ``images`` maps lot id -> { url, id } from Core's inventory list; a lot it lacks has none.
  function lotGroupImage(lotIds, images) {
    var first = lotIds.length ? images[lotIds[0]] : null;
    if (!first || !first.id) return '';
    return lotIds.every(function (id) { return images[id] && images[id].id === first.id; }) ? first.url : '';
  }

  // Labels that collide get their workflow's name ("Workflow – Product"), then a number, so two
  // different products never read the same. Sets ``shown`` on each row; identity is untouched.
  function disambiguate(rows) {
    function counts() {
      var countsByLabel = new Map();
      rows.forEach(function (row) {
        var key = row.shown.toLowerCase();
        countsByLabel.set(key, (countsByLabel.get(key) || 0) + 1);
      });
      return countsByLabel;
    }

    rows.forEach(function (row) { row.shown = row.label; });
    var original = counts();
    rows.forEach(function (row) {
      if (original.get(row.shown.toLowerCase()) > 1 && row.workflow) {
        row.shown = row.workflow + ' \u2013 ' + row.label;
      }
    });

    var widened = counts();
    var reserved = new Set(widened.keys());
    var next = new Map();
    rows.forEach(function (row) {
      var label = row.shown;
      var key = label.toLowerCase();
      if (widened.get(key) < 2) return;
      var number = next.get(key) || 1;
      var shown;
      do {
        shown = label + ' \u00b7 ' + number++;
      } while (reserved.has(shown.toLowerCase()));
      next.set(key, number);
      reserved.add(shown.toLowerCase());
      row.shown = shown;
    });
    return rows;
  }

  // One saved change to a product's Customs setup, in a sentence (WB EXCISE-SETUP-NO-HISTORY).
  function setupChange(change) {
    var when = new Date(change.at).toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'Pacific/Auckland' });
    return when + ', ' + (change.by || 'biz-e') + ': ' + change.changes.join('; ') + '.';
  }

  function setNotAlcohol(outputId, on, confirmed) {
    return api('PUT', '/api/compliant/nz-alcohol/excise/products/not-alcohol', { output_id: outputId, not_alcohol: on, confirmed: Boolean(confirmed) });
  }

  // Mark a product "Not alcohol" (WB EXCISE-NOT-ALCOHOL): always a question first, asked in a sheet from the
  // bottom of the screen. A product a lodged entry declared asks a second time, in the server's words.
  function askNotAlcohol(host, product, done) {
    var confirmed = false;
    var warning = el('p', { className: 'customs-sheet__warning', role: 'alert', hidden: '' });
    var yes = el('button', { type: 'button', className: 'workspace-button workspace-button--primary', text: 'It’s not alcohol' });
    var no = el('button', { type: 'button', className: 'workspace-button', text: 'Cancel' });
    var sheet = el('dialog', { className: 'customs-sheet', 'aria-labelledby': 'customs-sheet-title' }, [
      el('h2', { id: 'customs-sheet-title', text: 'Is ' + product.name + ' not alcohol?' }),
      el('p', { text: 'Choose this for things like gift boxes, glasses and soft drinks. Its sales will owe no duty and won’t hold up an entry. Each entry still lists them, and you can undo it in Customs settings.' }),
      el('p', { text: 'If it has any alcohol in it, set it up as a product instead.' }),
      warning,
      el('div', { className: 'customs-sheet__actions' }, [no, yes]),
    ]);
    no.addEventListener('click', function () { sheet.close(); });
    sheet.addEventListener('close', function () { sheet.remove(); });
    yes.addEventListener('click', async function () {
      yes.disabled = true;
      try {
        await setNotAlcohol(product.output_id, true, confirmed);
        sheet.close();
        await done();
      } catch (err) {
        warning.textContent = err.message; warning.hidden = false;
        confirmed = Boolean(err.data && err.data.needs_confirmation);
        if (confirmed) { yes.textContent = 'Mark it anyway'; yes.disabled = false; }
        else if (err.status === 409) yes.hidden = true;
        else yes.disabled = false;
      }
    });
    host.append(sheet);
    sheet.showModal();
  }

  window.CustomsUI = {
    api: api, saveKey: saveKey, keepKeyAfter: keepKeyAfter, el: el, fmtDate: fmtDate, shortDate: shortDate, money: money, wholeMoney: wholeMoney, num: num,
    qty: qty, amount: amount, dayMonth: dayMonth, todayIso: todayIso, daysUntil: daysUntil, plural: plural, displayReference: displayReference, stockProductKey: stockProductKey, failer: failer, markNotLoaded: markNotLoaded, fact: fact,
    productImage: productImage, lotGroupImage: lotGroupImage, setNotAlcohol: setNotAlcohol, setupChange: setupChange, askNotAlcohol: askNotAlcohol, disambiguate: disambiguate,
  };
})();
