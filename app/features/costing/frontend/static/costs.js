/* Production › Costs (live-cogs 8.1e-2): cost readiness per product. Binds to its page root on
   every arrival (boosted navigation swaps #page-content and keeps window). */
(function () {
  'use strict';
  var API = '/api/core/costing';

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }
  function unitWord(unit) {
    var one = { bottles: 'bottle', units: 'unit', cases: 'case', cans: 'can', jars: 'jar', packs: 'pack', pieces: 'piece' };
    var u = String(unit || '').trim();
    return one[u.toLowerCase()] || u || 'unit';
  }
  function get(url) {
    return fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) throw new Error(d.error || 'Something went wrong');
        return d;
      });
    });
  }

  function bind() {
    var root = document.querySelector('[data-costs-root]');
    if (!root || root.getAttribute('data-bound') === '1') return;
    root.setAttribute('data-bound', '1');
    var els = {
      error: root.querySelector('[data-costs-error]'),
      summary: root.querySelector('[data-costs-summary]'),
      howto: root.querySelector('[data-costs-howto]'),
      list: root.querySelector('[data-costs-list]'),
      empty: root.querySelector('[data-costs-empty]'),
      prices: root.querySelector('[data-prices]'),
      pricesList: root.querySelector('[data-prices-list]'),
      pricesEmpty: root.querySelector('[data-prices-empty]'),
      pricesError: root.querySelector('[data-prices-error]'),
    };
    var canManage = root.getAttribute('data-can-manage') === 'true';

    Promise.all([get(API + '/readiness'), window.BizECost ? window.BizECost.me() : Promise.resolve({})])
      .then(function (results) { render(results[0].products || [], results[1] || {}); })
      .catch(function (err) {
        els.summary.textContent = '';
        els.error.textContent = 'Costs couldn’t load: ' + err.message;
        els.error.hidden = false;
      })
      .finally(function () { root.setAttribute('aria-busy', 'false'); showLinked(); });
    bindSettings();
    bindOverheads();
    bindPayers();

    /* ------------------------------------------------ how costs are worked out (settings) */
    function bindSettings() {
      var openBtn = root.querySelector('[data-costs-settings-open]');
      var dialog = root.querySelector('[data-costs-settings]');
      if (!openBtn || !dialog) return;
      var form = dialog.querySelector('[data-costs-settings-form]');
      var error = dialog.querySelector('[data-costs-settings-error]');
      var save = dialog.querySelector('[data-costs-settings-save]');
      function close() { dialog.close(); openBtn.focus(); }
      openBtn.addEventListener('click', function () {
        error.textContent = '';
        openBtn.disabled = true;
        get(API + '/settings').then(function (s) {
          form.elements.use_last_known_price.checked = !!s.use_last_known_price;
          form.elements.include_overheads.checked = !!s.include_overheads;
          form.querySelectorAll('[name=split_basis]').forEach(function (r) { r.checked = r.value === (s.split_basis || 'quantity'); });
          dialog.showModal();
          form.elements.use_last_known_price.focus();
        }).catch(function (err) {
          els.error.textContent = 'Settings couldn’t load: ' + err.message;
          els.error.hidden = false;
        }).finally(function () { openBtn.disabled = false; });
      });
      dialog.querySelector('[data-costs-settings-cancel]').addEventListener('click', close);
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        var basis = form.querySelector('[name=split_basis]:checked');
        save.disabled = true;
        error.textContent = '';
        window.BizECost.request('PUT', API + '/settings', {
          use_last_known_price: form.elements.use_last_known_price.checked,
          split_basis: basis ? basis.value : 'quantity',
          include_overheads: form.elements.include_overheads.checked,
        }).then(function () {
          close();
          window.location.reload(); // every figure on the page depends on these
        }).catch(function (err) {
          error.textContent = 'Couldn’t save: ' + err.message;
        }).finally(function () { save.disabled = false; });
      });
    }

    /* ------------------------------------------------ overheads (8.1h, opt-in) */
    function bindOverheads() {
      var section = root.querySelector('[data-overheads]');
      if (!section) return;
      var list = section.querySelector('[data-overheads-list]');
      var empty = section.querySelector('[data-overheads-empty]');
      var errorBox = section.querySelector('[data-overheads-error]');
      var sheet = root.querySelector('[data-overheads-sheet]');
      var addBtn = section.querySelector('[data-overheads-add]');
      var form = sheet ? sheet.querySelector('[data-overheads-form]') : null;
      var editing = null; // the rate being edited, or null for a new one
      var saving = false;
      var AMOUNT = /^\d+(\.\d{1,6})?$/;

      function showError(message) {
        errorBox.textContent = message || '';
        errorBox.hidden = !message;
      }
      function niceDate(iso) {
        return new Date(iso + 'T00:00:00').toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' });
      }
      function today() {
        return window.localIsoDate();
      }
      function perWord(basis) { return basis === 'per_litre' ? 'per litre' : 'per batch'; }
      function typedAmount(raw) {
        var text = String(raw || '').replace(/[$,\s]/g, '');
        return AMOUNT.test(text) ? text : null;
      }

      get(API + '/settings').then(function (s) {
        if (!s.include_overheads) return null;
        section.hidden = false;
        return loadRates();
      }).catch(function () { /* the section stays hidden: overheads are off or unreadable */ });

      function loadRates() {
        return get(API + '/overhead-rates').then(function (data) { renderRates(data.rates || []); })
          .catch(function (err) { showError('Overhead rates couldn’t load: ' + err.message); });
      }

      function renderRates(rates) {
        showError('');
        list.replaceChildren();
        empty.hidden = rates.length > 0;
        rates.forEach(function (r) { list.appendChild(rateRow(r)); });
      }

      function rateRow(r) {
        var li = el('li', 'co-row co-rate');
        var body = el('div', 'co-rate__body');
        body.appendChild(el('span', 'co-row__name', r.name));
        var amount = window.BizECost.money(r.amount) || r.amount;
        var when = r.effective_from > today() ? 'starts ' + niceDate(r.effective_from) : 'from ' + niceDate(r.effective_from);
        body.appendChild(el('span', 'cost-muted co-rate__detail', amount + ' ' + perWord(r.basis) + ' · ' + when));
        li.appendChild(body);
        if (!r.is_active) li.appendChild(el('span', 'cost-pill cost-pill--muted', 'Off'));
        if (canManage) {
          var actions = el('div', 'co-rate__actions');
          var edit = el('button', 'workspace-button cost-link-button', 'Edit');
          edit.type = 'button';
          edit.setAttribute('aria-label', 'Edit ' + r.name + ' from ' + niceDate(r.effective_from));
          edit.addEventListener('click', function () { openSheet(r); });
          var remove = el('button', 'workspace-button cost-link-button', 'Remove');
          remove.type = 'button';
          remove.setAttribute('aria-label', 'Remove ' + r.name + ' from ' + niceDate(r.effective_from));
          remove.addEventListener('click', function () { confirmRemove(actions, r); });
          actions.appendChild(edit);
          actions.appendChild(remove);
          li.appendChild(actions);
        }
        return li;
      }

      function confirmRemove(actions, r) {
        actions.replaceChildren();
        actions.appendChild(el('span', 'cost-muted', 'Remove this rate?'));
        var yes = el('button', 'workspace-button cost-link-button', 'Remove');
        yes.type = 'button';
        var keep = el('button', 'workspace-button cost-link-button', 'Keep');
        keep.type = 'button';
        yes.addEventListener('click', function () {
          yes.disabled = true;
          window.BizECost.request('DELETE', API + '/overhead-rates/' + encodeURIComponent(r.id))
            .then(function () { return loadRates(); })
            .catch(function (err) { showError('Couldn’t remove it: ' + err.message); return loadRates(); });
        });
        keep.addEventListener('click', function () { loadRates(); });
        actions.appendChild(yes);
        actions.appendChild(keep);
        keep.focus();
      }

      if (!sheet || !form || !addBtn) return;
      var formError = sheet.querySelector('[data-overheads-form-error]');
      var save = sheet.querySelector('[data-overheads-save]');
      var activeRow = sheet.querySelector('[data-overheads-active]');
      var amountHint = sheet.querySelector('[data-overheads-amount-hint]');

      function updateHint() {
        var basis = form.querySelector('[name=basis]:checked');
        var parsed = typedAmount(form.elements.amount.value);
        var m = parsed ? window.BizECost.money(parsed) : null;
        if (m && basis) {
          amountHint.textContent = basis.value === 'per_litre'
            ? 'A 200 L batch adds ' + window.BizECost.money(Number(parsed) * 200) + '.'
            : 'Each batch adds ' + m + '.';
        } else {
          amountHint.textContent = 'Without GST. Per litre means each litre of finished product.';
        }
      }
      form.addEventListener('input', updateHint);
      form.addEventListener('change', updateHint);

      function openSheet(rate) {
        editing = rate || null;
        formError.textContent = '';
        sheet.querySelector('[data-overheads-title]').textContent = rate ? 'Edit overhead rate' : 'Add an overhead rate';
        form.elements.name.value = rate ? rate.name : '';
        form.querySelectorAll('[name=basis]').forEach(function (b) { b.checked = b.value === (rate ? rate.basis : 'per_litre'); });
        form.elements.amount.value = rate ? rate.amount : '';
        form.elements.effective_from.value = rate ? rate.effective_from : today();
        form.elements.is_active.checked = rate ? !!rate.is_active : true;
        activeRow.hidden = !rate;
        updateHint();
        sheet.showModal();
        form.elements.name.focus();
      }
      function closeSheet() { sheet.close(); addBtn.focus(); }
      addBtn.addEventListener('click', function () { openSheet(null); });
      sheet.querySelector('[data-overheads-cancel]').addEventListener('click', closeSheet);
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        if (saving) return;
        var basis = form.querySelector('[name=basis]:checked');
        var amount = typedAmount(form.elements.amount.value);
        if (!form.elements.name.value.trim()) { formError.textContent = 'Give it a name, like Rent or Labour.'; form.elements.name.focus(); return; }
        if (amount == null) { formError.textContent = 'Enter an amount, like 0.50.'; form.elements.amount.focus(); return; }
        if (!form.elements.effective_from.value) { formError.textContent = 'Pick the date it starts applying.'; form.elements.effective_from.focus(); return; }
        var body = {
          name: form.elements.name.value.trim(),
          basis: basis ? basis.value : 'per_litre',
          amount: amount,
          effective_from: form.elements.effective_from.value,
        };
        if (editing) body.is_active = form.elements.is_active.checked;
        saving = true;
        save.disabled = true;
        formError.textContent = '';
        var url = API + '/overhead-rates' + (editing ? '/' + encodeURIComponent(editing.id) : '');
        window.BizECost.request(editing ? 'PUT' : 'POST', url, body)
          .then(function () { closeSheet(); return loadRates(); })
          .catch(function (err) { formError.textContent = err.message; })
          .finally(function () { saving = false; save.disabled = false; });
      });
    }

    /* A link straight to a section: go there once what's above it has loaded and stopped pushing it down. */
    function showLinked() {
      var section = window.location.hash === '#paid-for' && document.getElementById('paid-for');
      if (section && root.getAttribute('aria-busy') === 'false') section.scrollIntoView();
    }

    /* ------------------------------------------------ who pays for stock (wb LIVE-COGS-PAIDBY) */
    function bindPayers() {
      var section = root.querySelector('[data-payers]');
      if (!section) return;
      var list = section.querySelector('[data-payers-list]');
      var error = section.querySelector('[data-payers-error]');
      var addBtn = section.querySelector('[data-payers-add]');
      var sheet = root.querySelector('[data-payers-sheet]');
      var form = sheet.querySelector('[data-payers-form]');
      var formError = sheet.querySelector('[data-payers-form-error]');
      var save = sheet.querySelector('[data-payers-save]');
      var url = API + '/paid-for-choices';
      var editing = null;

      load().then(showLinked);

      function load() {
        return get(url).then(function (data) {
          error.textContent = '';
          var inUse = data.choices.filter(function (c) { return c.is_active; });
          var retired = data.choices.filter(function (c) { return !c.is_active; });
          list.replaceChildren();
          inUse.concat(retired).forEach(function (c) { list.appendChild(row(c)); });
        }).catch(function (err) { error.textContent = 'The list couldn’t load: ' + err.message; });
      }
      function row(choice) {
        var li = el('li', 'co-row co-payers__row');
        li.appendChild(el('span', 'co-payers__name' + (choice.is_active ? '' : ' is-off'), choice.name + (choice.is_active ? '' : ' (not in use)')));
        var actions = el('span', 'cost-entry__actions');
        if (choice.is_active) actions.appendChild(button('Rename', choice, function () { open(choice); }));
        actions.appendChild(button(choice.is_active ? 'Stop using' : 'Use again', choice, function (btn) {
          btn.disabled = true;
          window.BizECost.request('PUT', url + '/' + encodeURIComponent(choice.id), { is_active: !choice.is_active })
            .then(load).catch(function (err) { btn.disabled = false; error.textContent = err.message; });
        }));
        li.appendChild(actions);
        return li;
      }
      function button(text, choice, press) {
        var btn = el('button', 'workspace-button cost-link-button', text);
        btn.type = 'button';
        btn.setAttribute('aria-label', text + ' ' + choice.name);
        btn.addEventListener('click', function () { press(btn); });
        return btn;
      }
      function open(choice) {
        editing = choice;
        sheet.querySelector('[data-payers-title]').textContent = choice ? 'Rename ' + choice.name : 'Add a choice';
        sheet.querySelector('[data-payers-hint]').textContent = choice ? 'Stock already marked with it shows the new name.' : '';
        form.elements.name.value = choice ? choice.name : '';
        formError.textContent = '';
        sheet.showModal();
        form.elements.name.focus();
      }
      addBtn.addEventListener('click', function () { open(null); });
      sheet.querySelector('[data-payers-cancel]').addEventListener('click', function () { sheet.close(); });
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        var name = form.elements.name.value.trim();
        if (!name) { formError.textContent = 'Give it a name, like Owner personally.'; form.elements.name.focus(); return; }
        if (save.disabled) return;
        save.disabled = true;
        window.BizECost.request(editing ? 'PUT' : 'POST', editing ? url + '/' + encodeURIComponent(editing.id) : url, { name: name })
          .then(function () { sheet.close(); return load(); })
          .catch(function (err) { formError.textContent = err.message; })
          .finally(function () { save.disabled = false; });
      });
    }

    loadPrices();

    function render(products, who) {
      if (!products.length) {
        els.summary.textContent = '';
        els.empty.hidden = false;
        return;
      }
      var ready = products.filter(function (p) { return p.ready; }).length;
      els.summary.textContent = ready === products.length
        ? 'All ' + products.length + ' products have a full cost.'
        : ready + ' of ' + products.length + ' products have a full cost.';
      if (ready < products.length && canManage) howTo(who);
      var ordered = products.slice().sort(function (a, b) {
        if (a.ready !== b.ready) return a.ready ? 1 : -1;
        return a.name.localeCompare(b.name, undefined, { sensitivity: 'base' });
      });
      els.list.replaceChildren();
      ordered.forEach(function (p) { els.list.appendChild(row(p)); });
    }

    function howTo(who) {
      els.howto.replaceChildren();
      els.howto.appendChild(el('h2', '', 'Costing what’s missing'));
      var steps = el('ul', 'co-howto__list');
      if (who.xero_connected) {
        var li = el('li');
        li.appendChild(document.createTextNode('Record purchases from Xero on '));
        var a = el('a', '', 'Purchases');
        a.href = '/core/costing/purchases';
        li.appendChild(a);
        li.appendChild(document.createTextNode('.'));
        steps.appendChild(li);
      }
      steps.appendChild(el('li', '', 'Enter what you paid when you add stock — it’s on every Add Inventory screen.'));
      steps.appendChild(el('li', '', 'Or open a lot below and enter what was paid for it.'));
      els.howto.appendChild(steps);
      els.howto.hidden = false;
    }

    function row(p) {
      var li = el('li', 'co-row' + (p.ready ? ' co-row--ready' : ''));
      var button = el('button', 'co-row__head');
      button.type = 'button';
      button.setAttribute('aria-expanded', 'false');
      var detailId = 'co-detail-' + p.key.replace(/[^a-z0-9]/gi, '-');
      button.setAttribute('aria-controls', detailId);
      var label = el('span', 'co-row__name', p.name || 'Unnamed product');
      var avg = p.all_time;
      if (avg && avg.unavailable) {
        label.appendChild(el('span', 'co-average cost-muted', 'All-time average unavailable'));
      } else if (avg && avg.batches) {
        var average = avg.unit_cost != null && window.BizECost
          ? window.BizECost.money(avg.unit_cost) + ' per ' + unitWord(avg.unit)
          : 'unavailable';
        if (avg.status === 'estimated') average += ' (estimated)';
        var coverage = avg.costed + ' of ' + avg.batches + (avg.batches === 1 ? ' batch' : ' batches') + ' included';
        label.appendChild(el('span', 'co-average cost-muted', 'All-time average ' + average + ' · ' + coverage + ' · Weighted by units produced'));
      }
      button.appendChild(label);
      var perUnit = p.ready && p.unit_cost != null && window.BizECost
        ? (avg && avg.batches ? 'Latest batch ' : '') + window.BizECost.money(p.unit_cost) + ' per ' + unitWord(p.unit)
        : null;
      var status = p.ready
        ? (perUnit && p.unit_cost_status === 'estimated'
          // Built on an estimated price: say so, as the batch card and lot panel do.
          ? el('span', 'cost-pill cost-pill--warn', '\u2248 ' + perUnit + ' \u00b7 Estimated')
          : el('span', 'cost-pill cost-pill--ok', perUnit || 'Full cost'))
        : el('span', 'cost-pill cost-pill--warn', p.materials_total
          ? p.materials_costed + ' of ' + p.materials_total + ' materials costed'
          : 'No materials recorded');
      button.appendChild(status);
      var chevron = el('span', 'co-row__chevron');
      chevron.setAttribute('aria-hidden', 'true');
      button.appendChild(chevron);
      li.appendChild(button);
      var detail = el('div', 'co-row__detail');
      detail.id = detailId;
      detail.hidden = true;
      li.appendChild(detail);
      var loaded = false;
      button.addEventListener('click', function () {
        var open = button.getAttribute('aria-expanded') !== 'true';
        button.setAttribute('aria-expanded', String(open));
        detail.hidden = !open;
        if (open && !loaded) { loaded = true; loadDetail(p, detail); }
      });
      return li;
    }

    function loadDetail(p, detail) {
      detail.appendChild(el('p', 'cost-muted', 'Loading…'));
      get(API + '/readiness/' + encodeURIComponent(p.key)).then(function (d) {
        detail.replaceChildren();
        if (p.all_time && p.all_time.costed < p.all_time.batches) {
          detail.appendChild(el('p', 'cost-muted', 'The average excludes batches with missing or incomplete costs, or units that can’t be converted to the product unit.'));
        }
        if (!d.materials.length) {
          detail.appendChild(el('p', 'cost-muted', d.basis === 'latest_batch'
            ? 'Its latest batch recorded no materials going in.'
            : 'No batch yet, and its workflow doesn’t list what goes into it.'));
          return;
        }
        detail.appendChild(el('p', 'cost-muted', d.basis === 'latest_batch'
          ? 'From its latest batch.'
          : 'No batch yet — from what its workflow says it uses.'));
        if (d.execution_id && window.BizECost) {
          var mount = el('div');
          detail.appendChild(mount);
          window.BizECost.batchCard(d.execution_id, mount);
        }
        var list = el('ul', 'co-materials');
        d.materials.forEach(function (m) {
          var item = el('li', 'co-material');
          var name;
          if (m.inventory_item_id) {
            name = el('a', 'co-material__name', m.name || 'Unnamed lot');
            name.href = '/core/inventory/view?item=' + encodeURIComponent(m.inventory_item_id);
          } else if (canManage && !m.costed) {
            // Declared input with no stock yet: one click to add it, name filled in.
            name = el('a', 'co-material__name', m.name);
            name.href = '/core/inventory/add/manual?' + new URLSearchParams({
              name: m.name, inventory_type: 'raw_material', return_to: '/core/costing/costs',
            }).toString();
            name.title = 'Add ' + m.name + ' to inventory with what you paid';
          } else {
            name = el('span', 'co-material__name', m.name);
          }
          item.appendChild(name);
          item.appendChild(m.costed
            ? el('span', 'cost-pill cost-pill--ok', m.status === 'estimated' ? 'Estimated' : 'Costed')
            : el('span', 'cost-pill cost-pill--muted', m.inventory_item_id ? 'Not costed' : 'No costed stock yet'));
          list.appendChild(item);
        });
        detail.appendChild(list);
      }).catch(function (err) {
        detail.replaceChildren(el('p', 'cost-error', 'Couldn’t load this product: ' + err.message));
      });
    }

    /* ------------------------------------------------ what you pay for materials (8.1f-3a) */
    var MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    function monthName(key, withYear) {
      var parts = key.split('-');
      var name = MONTHS[Number(parts[1]) - 1] || key;
      return withYear ? name + ' ' + parts[0] : name;
    }
    function shortDate(iso) {
      var d = new Date(iso.length === 10 ? iso + 'T00:00:00' : iso);
      if (isNaN(d)) return iso;
      return d.getDate() + ' ' + MONTHS[d.getMonth()] + ' ' + d.getFullYear();
    }
    function price(raw) {
      if (raw == null) return '—';
      var n = Number(raw);
      if (!isFinite(n)) return '—';
      var digits = Math.abs(n) >= 1 || n === 0 ? 2 : 4;
      if (n > 0 && n < 0.00005) return '<$0.0001';
      if (n < 0 && Math.abs(n) < 0.0001) digits = 6;
      return '$' + n.toLocaleString('en-NZ', { minimumFractionDigits: 2, maximumFractionDigits: digits });
    }
    function per(unit) { return unit ? ' / ' + unit : ''; }

    function loadPrices() {
      get(API + '/materials').then(function (d) {
        var materials = d.materials || [];
        els.prices.hidden = false;
        els.pricesError.hidden = true;
        els.pricesError.textContent = '';
        els.pricesList.replaceChildren();
        els.pricesEmpty.hidden = materials.length > 0;
        materials.forEach(function (m, index) { els.pricesList.appendChild(priceRow(m, index)); });
      }).catch(function (err) {
        els.prices.hidden = false;
        els.pricesList.replaceChildren();
        els.pricesEmpty.hidden = true;
        els.pricesError.textContent = 'Prices couldn’t load: ' + err.message;
        els.pricesError.hidden = false;
      });
    }

    function priceRow(m, index) {
      var li = el('li', 'co-row');
      var button = el('button', 'co-row__head');
      button.type = 'button';
      button.setAttribute('aria-expanded', 'false');
      var detailId = 'co-price-' + index;
      button.setAttribute('aria-controls', detailId);
      button.appendChild(el('span', 'co-row__name', m.name));
      var figure = el('span', 'co-price');
      if (m.latest_unit_price == null) {
        var reason = m.latest_reason === 'too_large'
          ? 'History too large to calculate'
          : m.latest_reason === 'other_units' ? 'Price is in other units' : 'Latest price unavailable';
        figure.appendChild(el('span', 'co-price__when', reason));
      } else {
        figure.appendChild(el('span', 'co-price__value', price(m.latest_unit_price) + per(m.unit)));
        figure.appendChild(el('span', 'co-price__when', 'last paid ' + shortDate(m.latest_date)));
      }
      button.appendChild(figure);
      var chevron = el('span', 'co-row__chevron');
      chevron.setAttribute('aria-hidden', 'true');
      button.appendChild(chevron);
      li.appendChild(button);
      var detail = el('div', 'co-row__detail');
      detail.id = detailId;
      detail.hidden = true;
      li.appendChild(detail);
      var loaded = false;
      button.addEventListener('click', function () {
        var open = button.getAttribute('aria-expanded') !== 'true';
        button.setAttribute('aria-expanded', String(open));
        detail.hidden = !open;
        if (open && !loaded) { loaded = true; loadHistory(m, detail); }
      });
      return li;
    }

    function loadHistory(m, detail) {
      detail.appendChild(el('p', 'cost-muted', 'Loading…'));
      get(API + '/materials/' + encodeURIComponent(m.name) + '/history').then(function (h) {
        detail.replaceChildren();
        if (h.too_large) {
          detail.appendChild(el('p', 'cost-muted', 'This material has more history than biz-e can add up in one go, so there’s no month-by-month view for it.'));
          return;
        }
        var priced = h.months.filter(function (row) { return row.average_unit_cost != null; });
        if (!priced.length) {
          detail.appendChild(el('p', 'cost-muted', m.latest_date
            ? 'No prices in the last year. The latest is from ' + shortDate(m.latest_date) + '.'
            : 'No prices in the last year in a unit that compares with ' + (h.unit || 'its main unit') + '.'));
          return;
        }
        detail.appendChild(el('p', 'co-trend', trend(priced, h.unit)));
        if (priced.length > 1) detail.appendChild(chart(h, priced));
        if (priced.length > 1) detail.appendChild(monthsTable(priced, h.unit));
        var unconverted = h.months.reduce(function (n, row) { return n + (row.unconverted || 0); }, 0);
        if (unconverted) {
          detail.appendChild(el('p', 'cost-muted', unconverted === 1
            ? 'One price was in a unit that can’t be compared with ' + h.unit + ', so it’s left out.'
            : unconverted + ' prices were in a unit that can’t be compared with ' + h.unit + ', so they’re left out.'));
        }
      }).catch(function (err) {
        detail.replaceChildren(el('p', 'cost-error', 'Couldn’t load prices: ' + err.message));
      });
    }

    function trend(priced, unit) {
      var first = priced[0], last = priced[priced.length - 1];
      if (priced.length === 1) {
        return 'Priced in ' + monthName(last.month, true) + ' at ' + price(last.average_unit_cost) + per(unit) + ' on average.';
      }
      var a = Number(first.average_unit_cost), b = Number(last.average_unit_cost);
      var span = ' from ' + monthName(first.month, true) + ' to ' + monthName(last.month, true);
      var both = ' (' + price(first.average_unit_cost) + ' → ' + price(last.average_unit_cost) + per(unit) + ')';
      if (b === a) return 'Steady at ' + price(last.average_unit_cost) + per(unit) + span + '.';
      if (a <= 0) return (b > a ? 'Up' : 'Down') + span + both + '.'; // no percentage from $0 or less (refunds)
      var pct = Math.abs((b - a) / a * 100);
      var shown = pct < 1 ? (pct < 0.1 ? 'under 0.1' : pct.toFixed(1)) : String(Math.round(pct));
      return (b > a ? 'Up ' : 'Down ') + shown + '%' + span + both + '.';
    }

    /* A dot per month on a scale fitted to the prices (a 2% rise is visible), joined by a line.
       Dots, not bars: bars would have to start at $0 to be honest, which flattens every change. */
    function chart(h, priced) {
      var months = allMonths(h.from, h.to);
      var byKey = {};
      h.months.forEach(function (row) { byKey[row.month] = row; });
      var values = priced.map(function (row) { return Number(row.average_unit_cost); });
      var lo = Math.min.apply(null, values), hi = Math.max.apply(null, values);
      var pad = Math.max((hi - lo) * 0.15, hi * 0.02, 0.01);
      lo -= pad; hi += pad;
      function height(v) { return 8 + 72 * (v - lo) / (hi - lo); } // % of the plot, room above for labels
      var first = priced[0].month, last = priced[priced.length - 1].month;
      var wrap = el('div', 'co-bars');
      wrap.setAttribute('role', 'img');
      wrap.setAttribute('aria-label', 'Average price per month, ' + monthName(h.from, true) + ' to ' +
        monthName(h.to, true) + '. Each month is listed below.');
      wrap.style.setProperty('--co-months', String(months.length));
      var NS = 'http://www.w3.org/2000/svg';
      var svg = document.createElementNS(NS, 'svg');
      svg.setAttribute('class', 'co-bars__line');
      svg.setAttribute('viewBox', '0 0 100 100');
      svg.setAttribute('preserveAspectRatio', 'none');
      svg.setAttribute('aria-hidden', 'true');
      var points = [];
      months.forEach(function (k, i) {
        var col = el('div', 'co-bars__col');
        var row = byKey[k];
        var v = row && row.average_unit_cost != null ? Number(row.average_unit_cost) : NaN;
        var plot = el('div', 'co-bars__plot');
        if (isFinite(v)) {
          var y = height(v);
          points.push(((i + 0.5) / months.length * 100).toFixed(2) + ',' + (100 - y).toFixed(2));
          var dot = el('span', 'co-bars__dot');
          dot.style.bottom = y + '%';
          dot.tabIndex = 0;
          dot.title = monthName(k, true) + ': ' + price(row.average_unit_cost) + per(h.unit) + ' average, ' +
            row.purchases + (row.purchases === 1 ? ' purchase' : ' purchases');
          dot.setAttribute('aria-label', dot.title);
          if (k === first || k === last) dot.appendChild(el('span', 'co-bars__value', price(row.average_unit_cost)));
          plot.appendChild(dot);
        }
        col.appendChild(plot);
        var label = el('span', 'co-bars__label', monthName(k, false));
        if (months.length > 12 && i % 2) label.classList.add('co-bars__label--skip');
        col.appendChild(label);
        wrap.appendChild(col);
      });
      var line = document.createElementNS(NS, 'polyline');
      line.setAttribute('points', points.join(' '));
      line.setAttribute('vector-effect', 'non-scaling-stroke');
      svg.appendChild(line);
      wrap.insertBefore(svg, wrap.firstChild);
      return wrap;
    }

    function allMonths(from, to) {
      var out = [], y = Number(from.slice(0, 4)), mo = Number(from.slice(5, 7));
      var ey = Number(to.slice(0, 4)), em = Number(to.slice(5, 7));
      while (y < ey || (y === ey && mo <= em)) {
        out.push(y + '-' + (mo < 10 ? '0' : '') + mo);
        mo += 1; if (mo > 12) { mo = 1; y += 1; }
      }
      return out;
    }

    function monthsTable(priced, unit) {
      var wrap = el('details', 'co-months-toggle');
      wrap.appendChild(el('summary', '', 'Each month'));
      var table = el('table', 'co-months');
      var head = el('tr');
      var ranged = priced.some(function (row) { return row.min_unit_price !== row.max_unit_price; });
      var heads = ['Month', 'Average' + per(unit), 'Quantity priced'];
      if (ranged) heads.push('Range');
      heads.forEach(function (t, i) {
        var th = el('th', i === 3 ? 'co-months__range' : '', t);
        th.scope = 'col';
        head.appendChild(th);
      });
      var thead = el('thead'); thead.appendChild(head); table.appendChild(thead);
      var tbody = el('tbody');
      priced.slice().reverse().forEach(function (row) {
        var tr = el('tr');
        tr.appendChild(el('td', '', monthName(row.month, true)));
        tr.appendChild(el('td', '', price(row.average_unit_cost)));
        tr.appendChild(el('td', '', Number(row.priced_quantity).toLocaleString('en-NZ', { maximumFractionDigits: 4 }) + (unit ? ' ' + unit : '')));
        if (ranged) {
          tr.appendChild(el('td', 'co-months__range', row.min_unit_price === row.max_unit_price
            ? price(row.min_unit_price) : price(row.min_unit_price) + '–' + price(row.max_unit_price)));
        }
        tbody.appendChild(tr);
      });
      table.appendChild(tbody);
      wrap.appendChild(table);
      return wrap;
    }
  }

  bind();
  if (!window.__costsPageListener) { // the script re-runs on each boosted visit; one listener is enough
    window.__costsPageListener = true;
    document.addEventListener('htmx:afterSettle', bind);
  }
})();
