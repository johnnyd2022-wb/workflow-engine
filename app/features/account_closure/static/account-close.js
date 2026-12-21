/* ACCOUNT-CLOSE: Settings -> Close account bottom sheet. The server checks everything again. */
(function () {
  'use strict';
  var sheet = document.querySelector('[data-ac-sheet]');
  var opener = document.querySelector('[data-ac-open]');
  if (!sheet || !opener) return;
  var form = sheet.querySelector('[data-ac-form]');
  var nameInput = sheet.querySelector('[data-ac-name]');
  var codeInput = sheet.querySelector('[data-ac-code]');
  var codeField = sheet.querySelector('[data-ac-code-field]');
  var passkeyBtn = sheet.querySelector('[data-ac-passkey]');
  var submit = sheet.querySelector('[data-ac-submit]');
  var errorBox = sheet.querySelector('[data-ac-error]');
  var orgNameEl = sheet.querySelector('[data-ac-org-name]');
  var orgName = '';
  var credential = null;

  function csrf() { var m = document.querySelector('meta[name="csrf-token"]'); return m ? m.content : ''; }
  function showError(msg) { errorBox.textContent = msg; errorBox.hidden = !msg; }
  function ready() {
    var named = nameInput.value.trim() === orgName && orgName !== '';
    var factor = credential !== null || /^\d{6}$/.test(codeInput.value.trim());
    submit.disabled = !(named && factor);
  }

  opener.addEventListener('click', async function () {
    showError('');
    credential = null;
    codeField.hidden = false;
    // A passkey confirmed and then cancelled doesn't carry over: the button is usable again.
    passkeyBtn.disabled = false;
    passkeyBtn.textContent = 'Use a passkey instead';
    form.reset();
    try {
      var res = await fetch('/api/core/account/closure', { credentials: 'same-origin' });
      var data = await res.json();
      orgName = data.org_name || '';
      orgNameEl.textContent = orgName;
    } catch (e) { orgName = ''; }
    passkeyBtn.hidden = !(window.BizePasskeys && window.BizePasskeys.supported());
    ready();
    sheet.showModal();
    // The heading, not the name field: the warnings come first, and focusing the field would scroll past them.
    sheet.querySelector('#ac-sheet-title').focus();
    sheet.scrollTop = 0;
  });
  sheet.querySelector('[data-ac-cancel]').addEventListener('click', function () { sheet.close(); });
  nameInput.addEventListener('input', ready);
  codeInput.addEventListener('input', ready);

  passkeyBtn.addEventListener('click', async function () {
    showError('');
    try {
      credential = await window.BizePasskeys.assertion({ optionsUrl: '/api/core/account/close/passkey-options', csrf: csrf() });
      codeField.hidden = true;
      passkeyBtn.textContent = 'Passkey confirmed';
      passkeyBtn.disabled = true;
    } catch (err) {
      credential = null;
      showError(window.BizePasskeys.friendlyError(err));
    }
    ready();
  });

  form.addEventListener('submit', async function (ev) {
    ev.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    submit.textContent = 'Closing…';
    showError('');
    var body = { confirm_name: nameInput.value };
    if (credential) body.credential = credential; else body.totp_code = codeInput.value.trim();
    try {
      // nosemgrep: raw-fetch-post -- X-CSRFToken attached below
      var res = await fetch('/api/core/account/close', {
        method: 'POST', credentials: 'same-origin', referrerPolicy: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() },
        body: JSON.stringify(body)
      });
      var data = {};
      try { data = await res.json(); } catch (e) { data = {}; }
      if (res.ok) { window.location.href = '/?login=1&closed=1'; return; }
      credential = null;
      codeField.hidden = false;
      passkeyBtn.disabled = false;
      passkeyBtn.textContent = 'Use a passkey instead';
      codeInput.value = '';
      showError(data.error || (res.status === 429 ? 'Too many tries. Wait a minute, then try again.' : 'Something went wrong. Please try again.'));
    } catch (e) {
      showError('Network error. Please try again.');
    }
    submit.textContent = 'Close account';
    ready();
  });
})();
