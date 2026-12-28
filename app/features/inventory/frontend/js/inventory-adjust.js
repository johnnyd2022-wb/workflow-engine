/**
 * Inventory item edit bottom sheet.
 * Backdrop and panel are direct <body> children (position:fixed).
 * Open/close = add/remove class on <body>. No display:none toggling.
 */
(function () {
  if (window._invAdjLoaded) return;
  window._invAdjLoaded = true;

  var panel    = null;
  var backdrop = null;
  var activeItemId = null;
  var countOnly = false; // someone limited to some sites corrects the quantity and nothing else
  var opening = 0;       // which opening of the sheet this is: a reply to an earlier one is not for this one
  var shown = {};        // what each field held when the sheet opened: only what differs is saved
  var FIELDS = {
    name: '#inv-e-name', inventory_type: '#inv-e-type', quantity: '#inv-e-qty', unit: '#inv-e-unit',
    supplier: '#inv-e-supplier', supplier_batch_number: '#inv-e-batch', purchase_date: '#inv-e-purchase',
    expiry_date: '#inv-e-expiry', barcode: '#inv-e-barcode',
  };

  function getCsrf() {
    var m = document.querySelector('meta[name="csrf-token"]');
    return m ? m.getAttribute('content') : '';
  }

  function ensureElements() {
    if (panel) return;

    backdrop = document.createElement('div');
    backdrop.className = 'inv-edit-backdrop';
    document.body.appendChild(backdrop);

    panel = document.createElement('div');
    panel.className = 'inv-edit-panel';
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-modal', 'true');
    panel.setAttribute('aria-labelledby', 'inv-edit-title');
    // nosemgrep: innerhtml-string-concat -- audited: static template only, no dynamic interpolation
    panel.innerHTML =
      '<div class="inv-edit-handle" aria-hidden="true"></div>' +
      '<div class="inv-edit-header">' +
        '<span class="inv-edit-title" id="inv-edit-title">Edit item</span>' +
      '</div>' +
      '<form class="inv-edit-form" id="inv-edit-form" novalidate>' +
        '<div class="inv-edit-field">' +
          '<label class="inv-edit-label" for="inv-e-name">Name</label>' +
          '<input type="text" id="inv-e-name" class="inv-edit-input" required>' +
        '</div>' +
        '<div class="inv-edit-field">' +
          '<label class="inv-edit-label" for="inv-e-type">Type</label>' +
          '<select id="inv-e-type" class="inv-edit-input">' +
            '<option value="raw_material">Raw material</option>' +
            '<option value="work_in_progress">Intermediate (WIP)</option>' +
            '<option value="final_product">Final product</option>' +
          '</select>' +
        '</div>' +
        '<div class="inv-edit-row">' +
          '<div class="inv-edit-field" data-inv-count>' +
            '<label class="inv-edit-label" for="inv-e-qty">Quantity</label>' +
            '<input type="number" id="inv-e-qty" class="inv-edit-input" step="any" min="0">' +
          '</div>' +
          '<div class="inv-edit-field">' +
            '<label class="inv-edit-label" for="inv-e-unit">Unit</label>' +
            '<input type="text" id="inv-e-unit" class="inv-edit-input">' +
          '</div>' +
        '</div>' +
        '<div class="inv-edit-field">' +
          '<label class="inv-edit-label" for="inv-e-supplier">Supplier</label>' +
          '<input type="text" id="inv-e-supplier" class="inv-edit-input">' +
        '</div>' +
        '<div class="inv-edit-field">' +
          '<label class="inv-edit-label" for="inv-e-batch">Batch number</label>' +
          '<input type="text" id="inv-e-batch" class="inv-edit-input">' +
        '</div>' +
        '<div class="inv-edit-row">' +
          '<div class="inv-edit-field">' +
            '<label class="inv-edit-label" for="inv-e-purchase">Purchase date</label>' +
            '<input type="date" id="inv-e-purchase" class="inv-edit-input">' +
          '</div>' +
          '<div class="inv-edit-field">' +
            '<label class="inv-edit-label" for="inv-e-expiry">Expiry date</label>' +
            '<input type="date" id="inv-e-expiry" class="inv-edit-input">' +
          '</div>' +
        '</div>' +
        '<div class="inv-edit-field">' +
          '<label class="inv-edit-label" for="inv-e-barcode">Barcode</label>' +
          '<input type="text" id="inv-e-barcode" class="inv-edit-input">' +
        '</div>' +
        '<p class="inv-edit-msg" id="inv-edit-msg" role="alert"></p>' +
        '<div class="inv-edit-actions">' +
          '<button type="button" class="inv-edit-cancel inv-edit-keep" hidden></button>' +
          '<button type="button" class="inv-edit-cancel" data-inv-close>Cancel</button>' +
          '<button type="submit" class="inv-edit-save">Save changes</button>' +
        '</div>' +
      '</form>';
    document.body.appendChild(panel);

    panel.querySelector('[data-inv-close]').addEventListener('click', closeSheet);
    panel.querySelector('.inv-edit-keep').addEventListener('click', function () {
      showStock();
      say('');
      panel.querySelector('.inv-edit-save').focus();
    });
    panel.querySelector('#inv-edit-form').addEventListener('submit', function (e) {
      e.preventDefault();
      saveEdit();
    });

    /* On mobile, keep the panel above the bottom nav bar */
    window.addEventListener('resize', adjustBottom);
  }

  function adjustBottom() {
    if (!panel) return;
    var sidebar = document.getElementById('sidebar');
    var navH = 0;
    if (sidebar) {
      var r = sidebar.getBoundingClientRect();
      if (r.top > window.innerHeight / 2) navH = Math.round(window.innerHeight - r.top);
    }
    panel.style.bottom = navH ? navH + 'px' : '';
  }

  function value(field) { return panel.querySelector(FIELDS[field]).value.trim(); }

  function changed(field) {
    var now = value(field);
    if (field === 'quantity') return now !== shown.quantity && Number(now) !== Number(shown.quantity);
    return now !== shown[field];
  }

  /** Put the quantity and unit the stock has now back in the form. */
  function showStock() {
    panel.querySelector('#inv-e-qty').value = shown.quantity;
    panel.querySelector('#inv-e-unit').value = shown.unit;
    labelQuantity();
  }

  function labelQuantity() {
    panel.querySelector('label[for="inv-e-qty"]').textContent =
      countOnly && shown.unit ? 'Quantity (' + shown.unit + ')' : 'Quantity';
  }

  /** The message under the form; a quantity that moved meanwhile also gets a button to keep it. */
  function say(text, keep) {
    var message = panel.querySelector('#inv-edit-msg');
    message.textContent = text;
    var button = panel.querySelector('.inv-edit-keep');
    button.hidden = !keep;
    button.textContent = keep || '';
    if (keep) message.scrollIntoView({ block: 'center' });
  }

  function openSheet(btn) {
    ensureElements();
    activeItemId = btn.dataset.itemId;
    opening += 1;

    panel.querySelector('#inv-e-name').value     = btn.dataset.name     || '';
    panel.querySelector('#inv-e-type').value     = btn.dataset.type     || 'raw_material';
    panel.querySelector('#inv-e-qty').value      = btn.dataset.current  || '';
    panel.querySelector('#inv-e-unit').value     = btn.dataset.unit     || '';
    panel.querySelector('#inv-e-supplier').value = btn.dataset.supplier || '';
    panel.querySelector('#inv-e-batch').value    = btn.dataset.batch    || '';
    panel.querySelector('#inv-e-purchase').value = btn.dataset.purchase || '';
    panel.querySelector('#inv-e-expiry').value   = btn.dataset.expiry   || '';
    panel.querySelector('#inv-e-barcode').value  = btn.dataset.barcode  || '';
    Object.keys(FIELDS).forEach(function (field) { shown[field] = value(field); });
    say('');

    countOnly = btn.dataset.countOnly === 'true';
    panel.querySelectorAll('.inv-edit-field').forEach(function (field) {
      field.hidden = countOnly && !field.hasAttribute('data-inv-count');
    });
    panel.querySelectorAll('.inv-edit-row').forEach(function (row) {
      row.hidden = countOnly && !row.querySelector('[data-inv-count]');
    });
    panel.querySelector('#inv-edit-title').textContent = countOnly ? 'Correct the count: ' + btn.dataset.name : 'Edit item';
    labelQuantity();

    var saveBtn = panel.querySelector('.inv-edit-save');
    saveBtn.disabled = false;
    saveBtn.textContent = 'Save changes';

    adjustBottom();
    document.body.classList.add('inv-edit-open');
    panel.querySelector(countOnly ? '#inv-e-qty' : '#inv-e-name').focus();
  }

  function closeSheet() {
    document.body.classList.remove('inv-edit-open');
    activeItemId = null;
    opening += 1;
  }

  /** The stock changed after the sheet opened. The person decides, from what is there now. */
  function stockMoved(now, typedQuantity) {
    var sameUnit = now.unit === shown.unit;
    shown.quantity = now.quantity;
    shown.unit = now.unit;
    if (sameUnit && typedQuantity) {
      say(now.error + ' Save again to make it ' + value('quantity') + ' ' + value('unit') + '.',
        'Keep ' + now.quantity + ' ' + now.unit);
      return;
    }
    // A number typed for another unit, or not typed at all, is not what they want now.
    showStock();
    say(now.error + ' The form shows that now. Check the quantity and unit, then save again.');
  }

  function saveEdit() {
    if (!activeItemId) return;
    var saveBtn = panel.querySelector('.inv-edit-save');
    var qty = value('quantity');

    if (!value('name')) { say('Name is required.'); return; }
    if (!value('unit')) { say('Unit is required.'); return; }
    if (qty === '' || isNaN(parseFloat(qty))) { say('A valid quantity is required.'); return; }

    var body = {};
    (countOnly ? ['quantity'] : Object.keys(FIELDS)).filter(changed).forEach(function (field) {
      body[field] = value(field) || null;
    });
    if (!Object.keys(body).length) { closeSheet(); return; }
    // What this page showed, so a sale made since is never written over.
    var typedQuantity = 'quantity' in body;
    if (typedQuantity || 'unit' in body) {
      body.quantity_seen = shown.quantity;
      body.unit_seen = shown.unit;
    }
    if (countOnly) body = { new_quantity: qty, quantity_seen: shown.quantity, unit_seen: shown.unit };

    saveBtn.disabled = true;
    saveBtn.textContent = 'Saving…';
    say('');

    var savedId = activeItemId;
    var savedOpening = opening;
    // nosemgrep: raw-fetch-post -- X-CSRFToken already attached below via getCsrf()
    fetch('/api/core/inventory/' + encodeURIComponent(savedId) + (countOnly ? '/adjust' : ''), {
      method: countOnly ? 'POST' : 'PUT',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCsrf(),
        'X-CSRF-Token': getCsrf(),
      },
      body: JSON.stringify(body),
    })
      .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, data: d }; }); })
      .then(function (res) {
        // Closed or opened again since: only the list behind the sheet needs to know, and only of a save.
        var late = savedOpening !== opening;
        if (late && !res.ok) return;
        if (!res.ok) {
          if (res.data.code === 'quantity_changed') {
            stockMoved(res.data, typedQuantity);
          } else {
            say(res.data.error || 'Save failed.');
          }
          saveBtn.disabled = false;
          saveBtn.textContent = 'Save changes';
          return;
        }
        if (!late) closeSheet();
        if (typeof window.invAdjustOnSave === 'function') window.invAdjustOnSave(savedId);
      })
      .catch(function () {
        if (savedOpening !== opening) return;
        say('Network error — try again.');
        saveBtn.disabled = false;
        saveBtn.textContent = 'Save changes';
      });
  }

  document.addEventListener('click', function (e) {
    var btn = e.target.closest('.inv-adj-btn');
    if (btn) openSheet(btn);
  });
})();
