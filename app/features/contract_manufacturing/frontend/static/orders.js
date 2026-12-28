(() => {
  'use strict';
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
  // Fields that only mean something together (services/orders.py checks the same pairs).
  const PAIRS = [['quantity', 'unit'], ['duty_responsibility', 'customer_cca_reference']];
  const showError = (message) => {
    const target = document.querySelector('.contract-error');
    if (target) {
      target.textContent = message;
      target.hidden = false;
      target.scrollIntoView({ block: 'center' });
    }
  };
  const request = async (url, method, body) => {
    const response = await fetch(url, {
      method,
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf, Accept: 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = response.status === 204 ? {} : await response.json();
    if (!response.ok) throw Object.assign(new Error(data.error || 'Unable to save. Please try again.'), { body: data });
    return data;
  };
  const mapping = (record) => {
    if (record.product_mapping) {
      const [version, output] = record.product_mapping.split('|');
      record.process_id = null;
      record.process_version_id = version;
      record.source_output_id = output;
    }
    delete record.product_mapping;
    return record;
  };
  // What the page showed in each field, whatever has been typed or filled in since.
  const shownBy = (form) => Object.fromEntries(Array.from(form.elements).filter((field) => field.name).map((field) => {
    if (!field.options) return [field.name, field.defaultValue];
    const chosen = Array.from(field.options).find((option) => option.defaultSelected) || field.options[0];
    return [field.name, chosen ? chosen.value : ''];
  }));
  // Bound once per form element, so a boosted return (which runs this script again) does not
  // submit twice.
  document.querySelectorAll('form[data-contract-api]').forEach((form) => {
    if (form.dataset.contractBound) return;
    form.dataset.contractBound = 'true';
    const editing = form.dataset.method === 'PATCH';
    const shown = window.BizeEdits.open(editing ? shownBy(form) : {});
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const button = form.querySelector('button[type="submit"]');
      button.disabled = true;
      const typed = {};
      const line = {};
      new FormData(form).forEach((value, name) => {
        if (name.startsWith('line.')) line[name.slice(5)] = value;
        else typed[name] = value;
      });
      // An edit sends only what changed, so it can't put back what somebody else has just saved.
      const out = await window.BizeEdits.save({
        shown, on: form, form: editing ? typed : undefined, name: typed.reference || typed.product_name || typed.name,
        leave: 'reload the page', pairs: PAIRS.filter((pair) => pair.every((field) => field in typed)),
        send: (changes) => {
          const body = changes || typed;
          if (body.seen && 'is_active' in body.seen) body.seen.is_active = String(body.seen.is_active) === 'true';
          if ('is_active' in body) body.is_active = body.is_active === 'true';
          if (form.hasAttribute('data-create-order')) body.lines = [mapping(line)];
          return request(form.dataset.contractApi, form.dataset.method, mapping(body));
        },
      });
      if (out.late) return;
      if (out.error) {
        showError(out.error);
        button.disabled = false;
      } else if (form.hasAttribute('data-create-order')) {
        window.location.assign('/core/contracts/' + encodeURIComponent(out.saved.order.id));
      } else window.location.reload();
    });
  });
  document.querySelectorAll('[data-contract-delete]').forEach((button) => {
    if (button.dataset.contractBound) return;
    button.dataset.contractBound = 'true';
    button.addEventListener('click', async () => {
      button.disabled = true;
      try {
        await request(button.dataset.contractDelete, 'DELETE');
        window.location.reload();
      } catch (error) {
        showError(error.message);
        button.disabled = false;
      }
    });
  });

  // Contract orders home: due dates and quantities in words, the figures, and the forms that
  // open from their buttons.
  const DAY = 86400000;
  function daysUntil(iso) {
    const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso || '');
    if (!match) return null;
    const due = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
    const now = new Date();
    return Math.round((due - new Date(now.getFullYear(), now.getMonth(), now.getDate())) / DAY);
  }
  function dueWords(iso, open) {
    const days = daysUntil(iso);
    if (days === null) return { label: iso, state: 'later' };
    if (open && days < 0) return { label: -days + ' day' + (days === -1 ? '' : 's') + ' overdue', state: 'overdue' };
    if (open && days === 0) return { label: 'Due today', state: 'soon' };
    if (open && days === 1) return { label: 'Due tomorrow', state: 'soon' };
    if (open && days <= 7 && days > 0) return { label: 'Due in ' + days + ' days', state: 'soon' };
    const date = new Date(iso + 'T00:00:00');
    return { label: date.toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: days < -300 || days > 300 ? 'numeric' : undefined }), state: 'later' };
  }
  function init(root) {
    let overdue = 0;
    let week = 0;
    root.querySelectorAll('tr[data-order-status]').forEach((row) => {
      const open = row.dataset.orderStatus === 'draft' || row.dataset.orderStatus === 'confirmed';
      const due = row.querySelector('[data-due]');
      const words = dueWords(due.dataset.due, open);
      due.textContent = words.label;
      due.dataset.state = words.state;
      if (open) {
        const days = daysUntil(due.dataset.due);
        if (days < 0) overdue += 1;
        else if (days <= 7) week += 1;
      }
      row.querySelectorAll('[data-quantity]').forEach((amount) => {
        const value = Number(amount.dataset.quantity);
        if (Number.isFinite(value)) amount.textContent = value.toLocaleString('en-NZ', { maximumFractionDigits: 4 }) + ' ' + amount.dataset.unit;
      });
    });
    const set = (selector, text) => { const target = root.querySelector(selector); if (target) target.textContent = text; };
    set('[data-figure="overdue"]', String(overdue));
    set('[data-figure="week"]', String(week));
    set('[data-figure-note="overdue"]', overdue ? 'past their due date' : 'nothing is late');
    const overdueTile = root.querySelector('[data-figure-tile="overdue"]');
    if (overdueTile) overdueTile.dataset.state = overdue ? 'overdue' : 'clear';

    function toggle(id, show) {
      const target = root.querySelector('#' + id);
      if (!target) return;
      const opening = show === undefined ? target.hidden : show;
      target.hidden = !opening;
      root.querySelectorAll('[aria-controls="' + id + '"]').forEach((button) => button.setAttribute('aria-expanded', String(opening)));
      if (opening) target.querySelector('input, select')?.focus();
      else root.querySelector('[aria-controls="' + id + '"]')?.focus();
    }
    function onClick(event) {
      const toggleButton = event.target.closest('[data-toggle-form]');
      if (toggleButton) toggle(toggleButton.dataset.toggleForm);
    }
    root.addEventListener('click', onClick);
    return () => root.removeEventListener('click', onClick);
  }
  if (window.bize && window.bize.onPage) window.bize.onPage('[data-contracts-root]', init);
})();
