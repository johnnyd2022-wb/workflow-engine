// Go-live stocktake (plan 1.3). The server validates everything (whole bottles, ABV
// range, go-live date first); this page collects the count and shows what's recorded.
(function () {
  'use strict';

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') : '';
  }

  async function api(method, url, body) {
    var headers = { 'Accept': 'application/json' };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (method !== 'GET') headers['X-CSRFToken'] = csrfToken();
    var resp = await fetch(url, { method: method, credentials: 'include', headers: headers,
      body: body === undefined ? undefined : JSON.stringify(body) });
    var data = {};
    try { data = await resp.json(); } catch (_) { /* empty */ }
    if (!resp.ok) throw new Error(data.error || ('Request failed (' + resp.status + ')'));
    return data;
  }

  // Quantities arrive as fixed-point strings ("40.0000"): show them as people write them.
  function plainQuantity(value) {
    var n = Number(value);
    return isFinite(n) ? n.toLocaleString('en-NZ', { maximumFractionDigits: 4 }) : String(value);
  }

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') node.textContent = attrs[k];
      else if (k === 'className') node.className = attrs[k];
      else node.setAttribute(k, attrs[k]);
    });
    (children || []).forEach(function (c) { if (c) node.append(c); });
    return node;
  }

  function field(label, input) { return el('label', { className: 'gl-field' }, [document.createTextNode(label), input]); }

  function init(root) {
    if (!root || root.dataset.glBound === '1') return;
    root.dataset.glBound = '1';
    var $ = function (sel) { return root.querySelector(sel); };
    var state = { status: null };

    function say(text, ok) {
      var m = $('[data-gl-message]');
      m.textContent = text || '';
      m.className = 'gl-message ' + (ok ? 'gl-message--ok' : 'gl-message--error');
      m.hidden = !text;
      if (text) m.scrollIntoView({ block: 'nearest' });
    }

    function lotRow(product) {
      var counted = !!product.counted;
      var row = el('div', { className: 'gl-lot', 'data-gl-lot': product.name });
      row.append(
        field('Batch ID', el('input', { type: 'text', 'data-k': 'batch_id', placeholder: 'e.g. VAT44', maxlength: '255' })),
        field('Quantity (' + product.unit + ')', el('input', { type: 'number', 'data-k': 'quantity', min: counted ? '1' : '0.0001', max: '99999999999999.9999', step: counted ? '1' : '0.0001', inputmode: counted ? 'numeric' : 'decimal' })),
        field('Bottled on', el('input', { type: 'date', 'data-k': 'bottled_on' })),
        field('ABV %', el('input', { type: 'number', 'data-k': 'abv_percent', min: '0', max: '100', step: '0.0001' })),
        el('button', { type: 'button', className: 'gl-remove', 'aria-label': 'Remove this batch', text: '×' })
      );
      row.querySelector('.gl-remove').addEventListener('click', function () { row.remove(); });
      return row;
    }

    function renderProducts(finals) {
      var wrap = $('[data-gl-products]');
      wrap.replaceChildren();
      if (!finals.length) {
        wrap.append(el('p', { className: 'gl-hint', text: 'Add a workflow first: each workflow\'s final output gets a row here.' }));
        return;
      }
      finals.forEach(function (product) {
        var lots = el('div', { style: 'display:flex; flex-direction:column; gap:8px;' });
        lots.append(lotRow(product));
        var add = el('button', { type: 'button', className: 'gl-link-btn', text: '+ Add another batch' });
        add.addEventListener('click', function () { lots.append(lotRow(product)); });
        var name = el('div', { className: 'gl-product-name', text: product.name });
        name.append(el('span', { className: 'gl-product-meta', text: product.workflow }));
        // The product is its workflow output, by id (wb NAMEID-FIFO): sales draw stock by it.
        var box = el('div', { className: 'gl-product', 'data-gl-product': product.name, 'data-unit': product.unit,
          'data-output-id': product.source_output_id || '' }, [name, lots, add]);
        if (product.counted) {
          box.append(el('div', { className: 'gl-row' }, [
            field('Library stock (mL, part-filled)', el('input', { type: 'number', min: '1', max: '99999999999999', step: '1', inputmode: 'numeric', 'data-gl-library': product.name, placeholder: '0' }))
          ]));
        }
        wrap.append(box);
      });
    }

    function wipRow() {
      var row = el('div', { className: 'gl-wip', 'data-gl-wip': '1' });
      var unit = el('select', { 'data-k': 'unit' });
      ['l', 'ml', 'kg', 'g', 'units'].forEach(function (u) { unit.append(el('option', { value: u, text: u === 'l' ? 'L' : (u === 'ml' ? 'mL' : u) })); });
      row.append(
        field('What', el('input', { type: 'text', 'data-k': 'name', list: 'gl-intermediate-names', maxlength: '255', placeholder: 'e.g. Aged gin' })),
        field('Quantity', el('input', { type: 'number', 'data-k': 'quantity', min: '0.0001', max: '99999999999999.9999', step: '0.0001' })),
        field('Unit', unit),
        field('ABV %', el('input', { type: 'number', 'data-k': 'abv_percent', min: '0', max: '100', step: '0.0001' })),
        field('Batch ID', el('input', { type: 'text', 'data-k': 'batch_id', placeholder: 'e.g. Barrel 3', maxlength: '255' })),
        el('button', { type: 'button', className: 'gl-remove', 'aria-label': 'Remove', text: '×' })
      );
      row.querySelector('.gl-remove').addEventListener('click', function () { row.remove(); });
      return row;
    }

    // A finished line with no product identity can't be sold: ask which product it is.
    function productPicker(item, products) {
      var box = el('div', { className: 'gl-needs-product' });
      box.append(el('p', { className: 'gl-hint', text: 'Which product is this? It can\'t be sold until you say.' }));
      var select = el('select', { className: 'gl-select', 'aria-label': 'Product for ' + item.name });
      select.append(el('option', { value: '', text: 'Choose the product…' }));
      (products || []).forEach(function (p) { select.append(el('option', { value: p.source_output_id, text: p.label })); });
      var save = el('button', { type: 'button', className: 'gl-link-btn', text: 'Save product' });
      save.addEventListener('click', async function () {
        if (!select.value) { select.focus(); return; }
        try {
          render(await api('PUT', '/api/core/opening-stock/' + encodeURIComponent(item.id) + '/product',
            { source_output_id: select.value }));
          say('Saved: ' + item.name + ' is ' + select.options[select.selectedIndex].text + '.', true);
        } catch (err) { say(err.message, false); }
      });
      box.append(el('div', { className: 'gl-choose' }, [select, save]));
      return box;
    }

    function renderOpening(items, products) {
      var wrap = $('[data-gl-opening-wrap]');
      var body = $('[data-gl-opening-rows]');
      body.replaceChildren();
      (items || []).forEach(function (i) {
        var what = el('td', { 'data-label': 'Item' }, [document.createTextNode(i.product_label || i.name)]);
        if (i.needs_product) what.append(productPicker(i, products));
        body.append(el('tr', {}, [
          what, el('td', { text: i.batch_id || '—', 'data-label': 'Batch' }),
          el('td', { text: plainQuantity(i.quantity) + ' ' + ({ l: 'L', ml: 'mL' }[String(i.unit).toLowerCase()] || i.unit), 'data-label': 'Quantity' }),
          el('td', { text: i.abv_percent ? plainQuantity(i.abv_percent) + '%' : '—', 'data-label': 'ABV' }),
          el('td', { text: i.bottled_on || '—', 'data-label': 'Bottled' })
        ]));
      });
      wrap.hidden = !(items && items.length);
    }

    function render(status) {
      state.status = status;
      var date = $('[data-gl-date]');
      date.value = status.go_live_date || new Date().toISOString().slice(0, 10);
      root.querySelector('[data-gl-step="date"]').classList.toggle('gl-step--done', !!status.go_live_date);
      var wf = status.workflow_count || 0;
      $('[data-gl-workflow-summary]').textContent = wf
        ? wf + (wf === 1 ? ' workflow' : ' workflows') + ' set up. Each one\'s final output appears under Finished goods below.'
        : 'No workflows yet. Start from a template for your type of production, or build one step by step.';
      root.querySelector('[data-gl-step="workflows"]').classList.toggle('gl-step--done', wf > 0);
      $('[data-gl-raw-summary]').textContent = (status.raw_material_count || 0) + ' raw material and packaging lines in stock. Add them the usual way, by hand, spreadsheet or barcode.';
      renderProducts(status.final_outputs || []);
      var dl = document.getElementById('gl-intermediate-names');
      dl.replaceChildren();
      (status.intermediate_outputs || []).forEach(function (o) { dl.append(el('option', { value: o.name })); });
      if (!$('[data-gl-wip-rows]').children.length) $('[data-gl-wip-rows]').append(wipRow());
      renderOpening(status.opening_items, status.products);
      root.querySelector('[data-gl-step="count"]').classList.toggle('gl-step--done', !!(status.opening_items || []).length);
    }

    function checkStockInputs() {
      for (var input of root.querySelectorAll('[data-gl-step="count"] input')) {
        if (!input.checkValidity()) {
          input.reportValidity();
          return input.validationMessage;
        }
      }
      for (var row of root.querySelectorAll('[data-gl-lot], [data-gl-wip]')) {
        var entered = Array.from(row.querySelectorAll('input')).some(function (input) { return input.value.trim(); });
        if (!entered) continue;
        var name = row.querySelector('[data-k="name"]');
        if (name && !name.value.trim()) return 'Enter a name for the work in progress.';
        if (!row.querySelector('[data-k="quantity"]').value.trim()) {
          return name ? 'Enter a quantity for the work in progress.' : 'Enter a quantity for the batch.';
        }
      }
      return '';
    }

    function collectRows() {
      var rows = [];
      root.querySelectorAll('[data-gl-product]').forEach(function (box) {
        var name = box.getAttribute('data-gl-product');
        var unit = box.getAttribute('data-unit');
        var outputId = box.getAttribute('data-output-id') || null;
        box.querySelectorAll('[data-gl-lot]').forEach(function (lot) {
          var get = function (k) { var i = lot.querySelector('[data-k="' + k + '"]'); return i ? i.value.trim() : ''; };
          if (!get('quantity')) return;
          rows.push({ name: name, unit: unit, inventory_type: 'final_product', quantity: get('quantity'),
            batch_id: get('batch_id'), bottled_on: get('bottled_on'), abv_percent: get('abv_percent'),
            source_output_id: outputId });
        });
        var lib = box.querySelector('[data-gl-library]');
        if (lib && lib.value.trim()) {
          rows.push({ name: name + ' - Library stock', unit: 'ml', inventory_type: 'final_product', quantity: lib.value.trim(),
            source_output_id: outputId, library: !!outputId });
        }
      });
      root.querySelectorAll('[data-gl-wip]').forEach(function (w) {
        var get = function (k) { var i = w.querySelector('[data-k="' + k + '"]'); return i ? i.value.trim() : ''; };
        if (!get('name') || !get('quantity')) return;
        rows.push({ name: get('name'), unit: get('unit'), inventory_type: 'work_in_progress', quantity: get('quantity'),
          abv_percent: get('abv_percent'), batch_id: get('batch_id') });
      });
      return rows;
    }

    $('[data-gl-add-wip]').addEventListener('click', function () { $('[data-gl-wip-rows]').append(wipRow()); });

    $('[data-gl-save-date]').addEventListener('click', async function () {
      if (!$('[data-gl-date]').reportValidity()) return;
      try {
        render(await api('PUT', '/api/core/go-live', { go_live_date: $('[data-gl-date]').value }));
        say('Go-live date saved. Tracing starts on ' + state.status.go_live_date + '.', true);
      } catch (err) { say(err.message, false); }
    });

    var sitePick = window.BizeSite ? window.BizeSite.mount($('[data-gl-step="count"] [data-site-pick]'), { label: 'Counting at' }) : null;
    $('[data-gl-save-count]').addEventListener('click', async function () {
      var error = $('[data-gl-count-error]');
      error.hidden = true;
      var invalid = checkStockInputs();
      if (invalid) { error.textContent = invalid; error.hidden = false; return; }
      var rows = collectRows();
      if (!rows.length) { error.textContent = 'Enter at least one quantity.'; error.hidden = false; return; }
      try {
        var body = { items: rows };
        if (window.BizeSite) window.BizeSite.into(body, sitePick);
        var result = await api('POST', '/api/core/opening-stock', body);
        $('[data-gl-wip-rows]').replaceChildren();
        render(result);
        say('Recorded ' + result.created + (result.created === 1 ? ' line' : ' lines') + ' of opening stock.' +
          (result.needs_product ? ' ' + result.needs_product + ' need you to say which product they are.' : ''), true);
      } catch (err) { error.textContent = err.message; error.hidden = false; }
    });

    api('GET', '/api/core/go-live').then(render).catch(function (err) {
      say(err.message, false);
      // The three "Loading…" lines never got their answer (GL-U04).
      ['[data-gl-workflow-summary]', '[data-gl-raw-summary]', '[data-gl-products]'].forEach(function (sel) {
        var node = $(sel);
        if (node) node.textContent = 'Not loaded. Reload the page to try again.';
      });
    });
  }

  // Runs at first load and after every boosted swap that brings the page in (page-init.js).
  bize.onPage('[data-go-live-root]', init);
})();
