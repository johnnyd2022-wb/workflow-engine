(() => {
  'use strict';
  const error = (message) => { const target = document.querySelector('.contract-error'); target.textContent = message; target.hidden = false; target.scrollIntoView({block: 'center'}); };
  const send = async (path, method, body, upload = false) => {
    const headers = {'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content};
    if (!upload) headers['Content-Type'] = 'application/json';
    const response = await fetch(path, {method, credentials: 'same-origin', headers, body: body ? (upload ? body : JSON.stringify(body)) : undefined});
    const result = response.status === 204 ? {} : await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || 'Unable to save.');
    return result;
  };
  document.querySelectorAll('form[data-sharing-api]').forEach((form) => {
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const button = form.querySelector('button'); button.disabled = true;
      try {
        const data = new FormData(form);
        const body = form.hasAttribute('data-upload') ? data : Object.fromEntries(data);
        if (form.hasAttribute('data-publication')) {
          body.document_ids = data.getAll('document_ids');
          body.lab_results = [...form.querySelectorAll('[name="lab_batch"]')].filter((select) => select.value)
            .map((select) => ({document_id: select.dataset.document, batch_id: select.value}));
          body.lab_results_final = data.has('lab_results_final');
          delete body.lab_batch;
          body.share_ready_dates = data.has('share_ready_dates');
          body.shared_steps = [...form.querySelectorAll('[data-shared-step]:not([data-live-milestone])')].filter((row) => row.querySelector('[name="shared_step_id"]').checked).map((row) => ({
            execution_step_id: row.querySelector('[name="shared_step_id"]').value,
            label: row.querySelector('[name="shared_step_label"]').value,
          }));
          body.live_milestones = [...form.querySelectorAll('[data-live-milestone]')].filter((row) => row.querySelector('[name="live_key"]').checked).map((row) => ({
            key: row.dataset.liveMilestone,
            label: row.querySelector('[name="live_label"]').value,
          }));
          body.share_materials = data.has('share_materials');
          for (const name of ['live_ready_dates', 'share_quantities', 'share_delivery', 'share_quality', 'share_yield', 'share_trace']) body[name] = data.has(name);
          delete body.live_key;
          delete body.live_label;
          delete body.shared_step_id;
          delete body.shared_step_label;
        }
        const result = await send(form.dataset.sharingApi, 'POST', body, form.hasAttribute('data-upload'));
        if (form.hasAttribute('data-invite')) {
          const target = document.querySelector('[data-invite-result]');
          target.textContent = `Invitation: ${location.origin}${result.invite_link}`; target.hidden = false; button.disabled = false;
        } else location.reload();
      } catch (failure) { error(failure.message); button.disabled = false; }
    });
  });
  document.querySelectorAll('[data-sharing-delete]').forEach((button) => {
    button.addEventListener('click', async () => {
      button.disabled = true;
      try { await send(button.dataset.sharingDelete, 'DELETE'); location.reload(); }
      catch (failure) { error(failure.message); button.disabled = false; }
    });
  });
})();
