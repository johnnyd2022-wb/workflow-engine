// Customs → Settings: each product's Customs setup, the rates in force, how often to lodge and
// how often to count. Every change is validated by the server; this page collects it.
(function () {
  'use strict';

  function init() {
    var page = document.querySelector('[data-customs-settings-root]');
    if (!page || page.dataset.bound === '1' || !window.CustomsUI) return;
    page.dataset.bound = '1';
    var U = window.CustomsUI;
    var el = U.el, api = U.api, fmtDate = U.fmtDate;
    var fail = U.failer(page);
    var categories = null;
    var source = null;
    var guide = null;
    var rows = [];    // the rows on screen: { product, form, unsaved(), refresh(product), typed() }
    var asked = 0;
    var made = 0;     // rows drawn so far, so a kept one never shares an id with a new one

    // A rate keeps its decimals: money() would show 3.8999 as $3.90.
    function rateMoney(value) { return '$' + Number(value).toLocaleString('en-NZ', { maximumFractionDigits: 4 }); }

    function categorySelect(id, name, value) {
      var sel = el('select', { name: 'excise_category', id: id + '-type', 'aria-label': 'Product type for ' + name });
      sel.append(el('option', { value: '', text: 'Choose type…' }));
      var groups = {};
      (categories || []).forEach(function (c) {
        if (!groups[c.group]) { groups[c.group] = el('optgroup', { label: c.group }); sel.append(groups[c.group]); }
        groups[c.group].append(el('option', { value: c.key, text: c.label }));
      });
      sel.value = value || '';
      return sel;
    }
    function missing(p) {
      var out = [];
      if (p.not_alcohol) return out;
      if (p.needs_output) out.push('its workflow output');
      if (!p.excise_category && !p.tariff_item) out.push('product type');
      if (!p.pack_volume_ml) out.push('pack size');
      return out;
    }
    function field(label, input, suffix) {
      return el('label', { className: 'customs-field' }, [el('span', { className: 'customs-field__label', text: label }), suffix ? el('span', { className: 'customs-field__with' }, [input, el('span', { className: 'customs-field__suffix', text: suffix })]) : input]);
    }

    // Who changed the setup, when, and from what to what: an auditor asks why a product's duty moved.
    function addHistory(f, p) {
      var history = p.history || []; // absent from an answer sent before the deploy that added it
      if (!history.length || !U.setupChange) return;
      f.append(el('details', { className: 'customs-inline-details customs-product__history', 'data-setup-history': '' }, [
        el('summary', { text: 'Setup history · ' + U.plural(history.length, 'change') }),
        el('ul', {}, history.map(function (change) { return el('li', { text: U.setupChange(change) }); })),
        el('p', { className: 'excise-hint', text: 'Changes made before biz-e kept this history aren\'t listed. A lodged entry keeps the setup it was lodged with.' }),
      ]));
    }

    function sameProduct(a, b) {
      if ((a.output_id || a.profile_id) && (b.output_id || b.profile_id)) {
        return Boolean(a.output_id && a.output_id === b.output_id) || Boolean(a.profile_id && a.profile_id === b.profile_id);
      }
      // An output from before outputs had ids: its workflow, its name and its place among those that share both.
      return !a.output_id && !a.profile_id && !b.output_id && !b.profile_id
        && a.process_id === b.process_id && a.name === b.name && a.twin === b.twin;
    }

    function chip(p) {
      var gaps = missing(p);
      return el('span', { className: 'customs-chip' + (p.not_alcohol ? '' : ' customs-chip--' + (gaps.length ? 'open' : 'complete')), text: p.not_alcohol ? 'Not alcohol' : gaps.length ? 'Needs ' + gaps.join(' and ') : 'Ready' });
    }

    function markedBy(p) {
      var when = new Date(p.not_alcohol.marked_at).toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' });
      return 'Marked by ' + (p.not_alcohol.marked_by || 'someone who has left') + ' on ' + when + '.';
    }

    function undoButton(p) {
      var undo = el('button', { type: 'button', className: 'workspace-button', text: 'Undo', 'aria-label': 'Undo not alcohol for ' + p.name });
      undo.addEventListener('click', async function () {
        fail(''); undo.disabled = true;
        try { await U.setNotAlcohol(p.output_id, false); await loadProducts(); } catch (err) { fail(err.message); undo.disabled = false; }
      });
      return undo;
    }

    async function loadProducts(savedProfileId) {
      if (categories === null) {
        var cat = await api('GET', '/api/compliant/nz-alcohol/excise/categories');
        categories = cat.categories; source = cat.source; guide = cat.guide;
        renderRates();
      }
      var ask = ++asked;
      var data = await api('GET', '/api/compliant/nz-alcohol/excise/products');
      if (ask !== asked) return; // a later save asked again, and that answer is newer
      var before = rows, focused = document.activeElement;
      rows = [];
      var wrap = page.querySelector('[data-excise-products]'); wrap.replaceChildren();
      var summary = page.querySelector('[data-products-summary]');
      var products = data.products || [];
      if (!products.length) {
        wrap.append(el('p', { className: 'customs-empty', text: 'No products yet. Each workflow\'s final output appears here once the workflow exists.' }));
        renderRates(products);
        return;
      }
      products.forEach(function (p, index) {
        p.twin = products.slice(0, index).filter(function (q) { return q.process_id === p.process_id && q.name === p.name; }).length;
      });
      // Unfinished first: they are why an entry can't be worked out.
      products.sort(function (a, b) { return (missing(b).length > 0) - (missing(a).length > 0) || a.name.localeCompare(b.name); });
      var todo = products.filter(function (p) { return missing(p).length; }).length;
      if (summary) summary.textContent = todo ? U.plural(todo, 'product') + ' still need setting up before their removals can go on an entry.' : (products.length === 1 ? 'Your product is set up for Customs.' : 'All ' + products.length + ' products are sorted for Customs.');
      // Links from the entry name a product by id (never shown), so the right row opens.
      var params = new URLSearchParams(window.location.search);
      var targetProfile = params.get('profile'), targetOutput = params.get('output');
      var target = null;
      function show(row, p) {
        rows.push(row);
        wrap.append(row.form);
        if (!target && ((targetProfile && p.profile_id === targetProfile) || (targetOutput && p.output_id === targetOutput))) target = row.form;
      }
      products.forEach(function (p) {
        // Saving one product must not lose what was typed for another: its row stays as it is, still comparing
        // with what it showed when it was opened.
        var were = before.filter(function (row) { return sameProduct(row.product, p); });
        var drafts = were.filter(function (row) { return row.unsaved(); });
        // Linking a setup to its workflow output turns two rows into one, so neither old row fits it. It's drawn
        // again, with what was typed in either.
        var linked = drafts.length > 0 && !p.needs_output && were.some(function (row) { return row.product.needs_output; });
        if (drafts.length && !linked) { drafts[0].product = p; drafts[0].refresh(p); return show(drafts[0], p); }
        var id = 'customs-product-' + (++made);
        var gaps = missing(p);
        var f = el('form', { className: 'customs-product' + (gaps.length ? ' customs-product--todo' : ''), id: id });
        if (savedProfileId && p.profile_id === savedProfileId) f.classList.add('customs-product--saved');
        var status = chip(p);
        var head = el('div', { className: 'customs-product__head' }, [
          el('strong', { className: 'customs-product__name', text: p.name }),
          status,
        ]);
        // A product is its workflow output, by id (NAMEID-EXCISE). A setup saved before that, with no
        // output, describes no stock until the person picks its "Workflow – Output": never a guess by name.
        var madeBy = null;
        if (p.needs_output && (p.workflows || []).length) {
          madeBy = el('select', { name: 'output_id', className: 'customs-product__made-by', id: id + '-made-by', 'aria-label': 'Workflow output that ' + p.name + ' is' });
          madeBy.append(el('option', { value: '', text: 'Choose one…' }));
          p.workflows.forEach(function (w, index) { madeBy.append(el('option', { value: String(index), text: w.label })); });
          head.append(el('label', { className: 'customs-product__made-by-field' }, [el('span', { text: 'Workflow – Output' }), madeBy]));
        } else if (p.needs_output) {
          head.append(el('span', { className: 'customs-product__from', text: 'Not linked: every workflow output already has its setup' }));
        } else if (p.workflow) {
          head.append(el('span', { className: 'customs-product__from', text: 'From ' + p.workflow }));
        }
        var who = el('div', { className: 'product-image-heading customs-product__who' }, [U.productImage(p.product_image_url, 'workflow'), head]);
        if (p.not_alcohol && !linked) {
          f.append(who, el('p', { className: 'customs-product__note', text: 'Left out of excise. ' + markedBy(p) }), el('div', { className: 'customs-product__actions' }, [undoButton(p)]));
          addHistory(f, p);
          return show({ product: p, form: f, unsaved: function () { return false; } }, p);
        }
        var type = categorySelect(id, p.name, p.excise_category);
        var vol = el('input', { name: 'pack_volume_ml', id: id + '-vol', type: 'number', min: '0.01', max: '100000', step: '0.01', placeholder: '700', 'aria-label': 'Pack size in mL for ' + p.name });
        var abv = el('input', { name: 'abv_fallback', id: id + '-abv', type: 'number', min: '0', max: '100', step: '0.0001', placeholder: '—', 'aria-label': 'Fallback ABV for ' + p.name });
        var tar = el('input', { name: 'tariff_item', id: id + '-tariff', placeholder: 'Optional', maxlength: '100', 'aria-label': 'Tariff item override for ' + p.name });
        vol.value = p.pack_volume_ml || ''; tar.value = p.tariff_item || ''; abv.value = p.abv_fallback || '';
        var save = el('button', { type: 'submit', className: 'workspace-button', text: 'Save' });
        var fields = el('div', { className: 'customs-product__fields' }, [
          field('Product type', type), field('Pack size', vol, 'mL'), field('ABV fallback', abv, '%'), field('Tariff item override', tar),
        ]);
        var actions = el('div', { className: 'customs-product__actions' }, [save]);
        if (p.output_id && !p.excise_category) {
          var mark = el('button', { type: 'button', className: 'customs-link-button', text: 'Not alcohol?', 'aria-label': 'Mark ' + p.name + ' as not alcohol' });
          mark.addEventListener('click', function () {
            U.askNotAlcohol(page, p, function () { Object.assign(shown, setup()); return loadProducts().catch(function (err) { fail(err.message); }); });
          });
          actions.append(mark);
        }
        var usual = Array.from(actions.children);
        var marked = el('p', { className: 'customs-product__note customs-product__note--wide', role: 'status' });
        var said = el('p', { className: 'customs-product__said', role: 'alert', hidden: '' });
        f.append(who, fields, actions, said);
        // Somebody marked it "Not alcohol" while this had unsaved values: say so and offer Undo, but keep them.
        function refresh(now) {
          var fresh = chip(now);
          status.replaceWith(fresh); status = fresh;
          f.classList.toggle('customs-product--todo', missing(now).length > 0);
          marked.remove();
          if (!now.not_alcohol) { actions.replaceChildren.apply(actions, usual); return; }
          said.hidden = true;
          marked.textContent = markedBy(now) + ' It’s left out of excise, so what you typed here isn’t saved. Undo that first if you want to save it.';
          actions.replaceChildren(undoButton(now));
          actions.after(marked);
        }
        addHistory(f, p);
        // A save sends only what was changed here, so it can't undo what somebody else saved meanwhile.
        function setup() {
          return { excise_category: type.value, pack_volume_ml: vol.value, tariff_item: tar.value, abv_fallback: abv.value };
        }
        var shown = window.BizeEdits.open(setup());
        if (linked) carryOver();
        // Fills in what was typed in the rows this one replaces, each value still comparing with what its own row
        // showed. Both rows can have a different value for one field: the setup's is used, and the other is told.
        function carryOver() {
          var inputs = { excise_category: type, pack_volume_ml: vol, tariff_item: tar, abv_fallback: abv };
          var labels = { excise_category: 'product type', pack_volume_ml: 'pack size', tariff_item: 'tariff item override', abv_fallback: 'ABV fallback' };
          var from = {}, left = [];
          function words(key, value) {
            if (value === null) return 'nothing';
            return key === 'excise_category' ? type.querySelector('option[value="' + CSS.escape(value) + '"]').textContent : value;
          }
          drafts.sort(function (a, b) { return Boolean(b.product.needs_output) - Boolean(a.product.needs_output); });
          drafts.forEach(function (row) {
            var typed = row.typed() || { seen: {} };
            Object.keys(typed.seen).forEach(function (key) {
              var value = typed[key] === null ? '' : typed[key];
              if (!from[key]) { from[key] = row; inputs[key].value = value; shown[key] = typed.seen[key]; }
              else if (inputs[key].value !== value) left.push(words(key, typed[key]) + ' for ' + labels[key]);
            });
            if (focused && row.form.contains(focused)) focused = (focused.name && f.elements[focused.name]) || focused;
          });
          if (!Object.keys(from).length) return; // only an output was picked, and it has one now
          var note = p.name + ' was linked to its workflow output while you were typing. What you typed is still here. Check it, then save.';
          if (left.length) note += ' You also typed ' + left.join(' and ') + ' in the other row, which isn’t used.';
          actions.after(el('p', { className: 'customs-product__note customs-product__note--wide', role: 'status', text: note }));
        }
        if (linked) refresh(p);
        function say(words) { said.textContent = words; said.hidden = false; }
        f.addEventListener('submit', async function (e) {
          e.preventDefault(); fail(''); said.hidden = true;
          var selection = madeBy ? p.workflows[madeBy.value] : p;
          var linking = Boolean(madeBy && selection);
          save.disabled = true;
          var sent = setup();
          var out = await window.BizeEdits.save({
            shown: shown, on: f, name: p.name, leave: 'reload the page',
            // Only linking it to its workflow output is a change too.
            form: linking && !window.BizeEdits.changes(shown, setup()) ? undefined : setup(),
            send: function (body) {
              return api('PUT', '/api/compliant/nz-alcohol/excise/products', Object.assign({
                profile_id: p.profile_id, process_id: selection ? selection.process_id : null,
                output_id: selection ? selection.output_id : null,
              }, body));
            },
          });
          if (out.late) return;
          save.disabled = false;
          if (out.unchanged) return say('You haven\'t changed anything for this product.');
          if (out.error) return say(out.error);
          Object.assign(shown, sent);
          if (madeBy) madeBy.value = '';
          loadProducts(out.saved.saved_profile_id).catch(function (err) { fail(err.message); });
        });
        show({ product: p, form: f, refresh: refresh, typed: function () { return window.BizeEdits.changes(shown, setup()); }, unsaved: function () { return Boolean((madeBy && madeBy.value) || window.BizeEdits.changes(shown, setup())); } }, p);
      });
      if (focused && focused !== document.activeElement && wrap.contains(focused)) focused.focus({ preventScroll: true });
      renderRates(products);
      if (target) {
        target.classList.add('customs-product--focus');
        target.scrollIntoView({ block: 'center' });
      }
    }

    // The rates in force for the product types this org uses, from the built-in table.
    function renderRates(products) {
      var wrap = page.querySelector('[data-builtin-rates]');
      if (!wrap || !categories) return;
      wrap.replaceChildren();
      if (source) {
        var src = page.querySelector('[data-rates-source]');
        src.replaceChildren(document.createTextNode('From '), el('a', { href: source.url, target: '_blank', rel: 'noopener', text: source.title }), document.createTextNode(', checked ' + fmtDate(source.checked) + '. Updated every 1 July.'));
        var stale = page.querySelector('[data-rates-stale]');
        if (stale) stale.remove();
        if (guide && guide.out_of_date) {
          src.after(el('p', { className: 'customs-attention', role: 'note', 'data-rates-stale': '', text: 'These rates are out of date: Customs set new rates on ' + fmtDate(guide.next_review) + ' and they aren\'t built in yet. Until they are, add each new rate below from Customs\' table.' }));
        }
      }
      var used = {};
      (products || []).forEach(function (p) { if (p.excise_category) used[p.excise_category] = (used[p.excise_category] || []).concat(p.name); });
      var keys = Object.keys(used);
      if (!keys.length) { wrap.append(el('p', { className: 'excise-hint', text: 'Choose a product type for a product to see the rates it pays.' })); return; }
      var table = el('table', { className: 'customs-rates-table' });
      var hr = el('tr');
      ['Product type', 'Strength', 'Excise item', 'Rate today'].forEach(function (h) { hr.append(el('th', { scope: 'col', text: h })); });
      table.append(el('thead', {}, [hr]));
      var body = el('tbody');
      keys.forEach(function (key) {
        var c = categories.find(function (x) { return x.key === key; });
        if (!c) return;
        c.bands.forEach(function (b, i) {
          var row = el('tr');
          var strength = b.abv_up_to ? 'Over ' + Number(b.abv_above) + '% to ' + Number(b.abv_up_to) + '%' : 'Over ' + Number(b.abv_above) + '%';
          var name = el('td', { 'data-label': 'Product type' });
          if (i === 0) name.append(el('strong', { text: c.label }), el('span', { className: 'customs-rates-table__used', text: used[key].join(', ') }));
          row.append(name, el('td', { 'data-label': 'Strength', text: strength }), el('td', { className: 'mono', 'data-label': 'Excise item', text: b.item }), el('td', { className: 'num', 'data-label': 'Rate today', text: b.rate ? rateMoney(b.rate) + (b.basis === 'per_litre' ? ' per litre' : ' per LAL') : '—' }));
          body.append(row);
        });
      });
      table.append(body);
      wrap.append(el('div', { className: 'customs-table-wrap' }, [table]));
    }

    // Says what the typed item's rate is charged on, as the server will read it.
    function showRateBasis() {
      // Nothing is said until the built-in items have loaded: a known one must not be called unknown.
      var item = categories ? document.getElementById('excise-rate-tariff').value.trim().toUpperCase() : '';
      var basis = null;
      if (item) categories.forEach(function (c) { c.bands.forEach(function (b) { if (b.item === item) basis = b.basis; }); });
      var unit = basis === 'per_litre' ? 'litre of drink' : 'litre of alcohol';
      var input = document.getElementById('excise-rate-value');
      input.placeholder = !item ? 'Rate in $' : basis === 'per_litre' ? '$ per litre' : '$ per LAL';
      input.setAttribute('aria-label', item ? 'Rate per ' + unit : 'Rate in dollars');
      page.querySelector('[data-rate-basis]').textContent = !item ? ''
        : basis ? item + ' is charged per ' + unit + '.' : item + ' isn\'t a built-in item, so its rate is read as per litre of alcohol.';
    }

    function addedOn(at) {
      return new Date(at).toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'Pacific/Auckland' });
    }

    async function loadOverrides() {
      var data = await api('GET', '/api/compliant/nz-alcohol/excise/rates');
      var wrap = page.querySelector('[data-excise-rates]'); wrap.replaceChildren();
      if (!data.rates.length) { wrap.append(el('p', { className: 'excise-hint', text: 'No overrides: every product pays the built-in rate for its type.' })); return; }
      var ul = el('ul', { className: 'customs-plain-list' });
      data.rates.forEach(function (r) { ul.append(el('li', { text: r.tariff_item + ': ' + rateMoney(r.rate_per_lal) + (r.basis === 'per_litre' ? ' per litre' : ' per LAL') + ' from ' + fmtDate(r.effective_from) }, r.added_at ? [el('span', { className: 'customs-rate-added', text: 'Added ' + (r.added_by ? 'by ' + r.added_by + ' ' : '') + 'on ' + addedOn(r.added_at) + '.' })] : [])); });
      wrap.append(ul);
    }

    async function loadSettings() {
      var periods = await api('GET', '/api/compliant/nz-alcohol/excise/periods');
      var s = periods.settings || {};
      document.getElementById('excise-frequency').value = s.frequency || 'monthly';
      document.getElementById('excise-tracking-from').value = s.tracking_from || '';
      var pos = await api('GET', '/api/compliant/nz-alcohol/excise/position');
      var y = pos.year || {};
      var line = 'Duty over the last 12 months: ' + U.wholeMoney(y.duty) + '. ';
      if (y.twelve_monthly_allowed) line += 'Under ' + U.wholeMoney(y.twelve_monthly_limit) + ', so Customs can let you lodge yearly or six-monthly.';
      else if (y.six_monthly_allowed) line += 'Under ' + U.wholeMoney(y.six_monthly_limit) + ', so Customs can let you lodge six-monthly.';
      else line += 'Over ' + U.wholeMoney(y.six_monthly_limit) + ': Customs needs monthly entries.';
      if (y.monthly_until && y.monthly_until > U.todayIso()) line += ' New licensees lodge monthly for their first six months (until ' + fmtDate(y.monthly_until) + ').';
      page.querySelector('[data-lodging-eligibility]').textContent = line;
      var st = pos.stocktake || {};
      document.getElementById('customs-stocktake-frequency').value = st.frequency || 'annual';
      document.getElementById('customs-stocktake-tolerance').value = st.bulk_tolerance_percent || '0.5';
      var at = (st.sites || []).length > 1 ? ' at ' + st.site : '';
      page.querySelector('[data-stocktake-next]').textContent = st.next_due
        ? (st.overdue ? 'The stocktake' + at + ' was due ' + fmtDate(st.next_due) + '.' : 'Next stocktake due ' + fmtDate(st.next_due) + at + '.') + (st.last_completed_on ? ' Last counted ' + fmtDate(st.last_completed_on) + '.' : '')
        : 'No stocktake yet: the first one sets the schedule.';
    }

    page.querySelector('[data-excise-settings]').addEventListener('submit', async function (e) {
      e.preventDefault(); fail('');
      try { await api('PUT', '/api/compliant/nz-alcohol/excise/settings', { frequency: document.getElementById('excise-frequency').value, tracking_from: document.getElementById('excise-tracking-from').value || null }); await loadSettings(); }
      catch (err) { fail(err.message); }
    });
    page.querySelector('[data-stocktake-settings]').addEventListener('submit', async function (e) {
      e.preventDefault(); fail('');
      try { await api('PUT', '/api/core/stocktake-settings', { frequency: document.getElementById('customs-stocktake-frequency').value, bulk_tolerance_percent: document.getElementById('customs-stocktake-tolerance').value || '0.5' }); await loadSettings(); }
      catch (err) { fail(err.message); }
    });
    page.querySelector('[data-excise-rate-form]').addEventListener('submit', async function (e) {
      e.preventDefault(); fail(''); var f = e.currentTarget;
      try { await api('POST', '/api/compliant/nz-alcohol/excise/rates', { tariff_item: f.tariff_item.value, rate_per_lal: f.rate_per_lal.value, effective_from: f.effective_from.value }); f.reset(); showRateBasis(); await loadOverrides(); }
      catch (err) { fail(err.message); }
    });

    document.getElementById('excise-rate-tariff').addEventListener('input', showRateBasis);

    Promise.all([loadProducts(), loadOverrides(), loadSettings()])
      .catch(function (err) { fail(err.message); })
      .finally(function () { page.setAttribute('aria-busy', 'false'); });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
  document.addEventListener('htmx:afterSwap', init);
})();
