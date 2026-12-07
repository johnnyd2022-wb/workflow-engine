/*
 * Settings → Two-factor authentication, with passkeys (wb AUTH-PASSKEYS).
 *
 * Owns the methods UI of the card: the "Passkey (recommended) / Authenticator app" choice for someone with no
 * 2FA, the list of passkeys, and the calm "Add a passkey" nudge for someone who only has an authenticator app.
 * The authenticator-app set-up itself is still settings-controller.js's modal (we press its button), which
 * tells us when it changes something with a "bize:2fa-changed" event.
 *
 * Text is set with textContent only; the passkey row id lives in a data attribute, never in the text.
 */
(function () {
  'use strict';

  var card = document.querySelector('[data-passkeys-card]');
  if (!card || !window.BizePasskeys) return;

  var supported = window.BizePasskeys.supported();
  // settings-controller.js reads this: with passkeys on offer it doesn't jump straight into the
  // authenticator-app set-up for an administrator who must enrol.
  window.bizePasskeysOffered = supported;

  var NUDGE_KEY = 'bize.passkeyNudgeDismissed';
  var sheet = document.querySelector('[data-pk-sheet]');
  var state = { passkeys: [], totp: false, twoFactor: false, required: false, returnTo: null, enrolRequired: false };
  var sheetSubmit = null;

  function $(sel, root) { return (root || card).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || card).querySelectorAll(sel)); }
  function csrf() { var m = document.querySelector('meta[name="csrf-token"]'); return m ? m.content : ''; }

  function fmtDate(iso) {
    if (!iso) return '';
    try {
      return new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric' }).format(new Date(iso));
    } catch (e) { return ''; }
  }

  function showError(message) {
    var el = $('[data-pk-error]');
    el.textContent = message || '';
    el.hidden = !message;
  }

  async function request(method, url, body) {
    var res = await fetch(url, {
      method: method,
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() },
      body: body === undefined ? undefined : JSON.stringify(body)
    });
    var data = {};
    try { data = await res.json(); } catch (e) { data = {}; }
    if (!res.ok) {
      var err = new Error(data.error || 'Request failed');
      err.userMessage = data.error || 'Something went wrong. Please try again.';
      err.code = data.code;
      err.status = res.status;
      throw err;
    }
    return data;
  }

  // --- rendering -------------------------------------------------------------------------------------------

  var PASSWORDLESS = {
    yes: 'Works for passwordless sign-in',
    unknown: 'Passwordless sign-in not confirmed yet',
    no: 'Needs setting up again for passwordless sign-in'
  };

  var KEY_ICON = 'M15 7a4 4 0 1 0-3.9 4.9L4 19v2h3v-2h2v-2h2l1.1-1.1A4 4 0 0 0 15 7Zm1.5-.5a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0Z';

  function renderItem(p) {
    var li = document.createElement('li');
    li.className = 'pk-item';
    li.dataset.passkeyId = p.id;

    var icon = document.createElement('span');
    icon.className = 'pk-item__icon';
    icon.setAttribute('aria-hidden', 'true');
    var svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('width', '18');
    svg.setAttribute('height', '18');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'currentColor');
    var path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    path.setAttribute('d', KEY_ICON);
    svg.appendChild(path);
    icon.appendChild(svg);

    var text = document.createElement('div');
    text.className = 'pk-item__text';
    var name = document.createElement('p');
    name.className = 'pk-item__name';
    name.textContent = p.name;
    var meta = document.createElement('p');
    meta.className = 'pk-item__meta';
    var bits = [p.device_label, 'Added ' + fmtDate(p.created_at)];
    bits.push(p.last_used_at ? 'Last used ' + fmtDate(p.last_used_at) : 'Not used yet');
    meta.textContent = bits.join(' · ');
    text.appendChild(name);
    text.appendChild(meta);
    // Passwordless sign-in (wb AUTH-PASSKEYS-PASSWORDLESS): "unknown" when the browser didn't say, so neutral.
    var pw = document.createElement('p');
    pw.className = 'pk-item__pw pk-item__pw--' + (PASSWORDLESS[p.passwordless] ? p.passwordless : 'unknown');
    pw.textContent = PASSWORDLESS[p.passwordless] || PASSWORDLESS.unknown;
    text.appendChild(pw);

    var actions = document.createElement('div');
    actions.className = 'pk-item__actions';
    var rename = document.createElement('button');
    rename.type = 'button';
    rename.className = 'workspace-button pk-quiet';
    rename.textContent = 'Rename';
    rename.setAttribute('aria-label', 'Rename ' + p.name);
    rename.addEventListener('click', function () { openRename(p); });
    var remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'workspace-button pk-quiet';
    remove.textContent = 'Remove';
    remove.setAttribute('aria-label', 'Remove ' + p.name);
    remove.addEventListener('click', function () { openRemove(p); });
    if (p.passwordless === 'no' && supported) {
      var again = document.createElement('button');
      again.type = 'button';
      again.className = 'workspace-button';
      again.textContent = 'Set up again';
      again.setAttribute('aria-label', 'Set up ' + p.name + ' again for passwordless sign-in');
      again.addEventListener('click', function () { openAdd(p); });
      actions.appendChild(again);
    }
    actions.appendChild(rename);
    actions.appendChild(remove);

    li.appendChild(icon);
    li.appendChild(text);
    li.appendChild(actions);
    return li;
  }

  function render() {
    card.hidden = false;
    var legacy = document.getElementById('2fa-action-buttons');
    if (legacy) legacy.hidden = true;

    var status = document.getElementById('2fa-status-value');
    if (status) {
      status.textContent = state.twoFactor ? (state.required ? 'On (required for administrators)' : 'On') : 'Off';
      status.style.color = state.twoFactor ? 'var(--azure-blue)' : 'var(--text-secondary)';
    }
    var banner = document.getElementById('2fa-required-banner');
    if (banner) banner.hidden = !(state.required && !state.twoFactor);

    $('[data-pk-choose]').hidden = state.twoFactor;
    $('[data-pk-methods]').hidden = !state.twoFactor;
    $('[data-pk-unsupported]').hidden = supported;
    $$('[data-pk-add]').forEach(function (b) { b.hidden = !supported; });
    if (!supported) {
      var recommended = $('.pk-option--recommended');
      if (recommended) recommended.hidden = true;
    }

    var list = $('[data-pk-list]');
    list.textContent = '';
    state.passkeys.forEach(function (p) { list.appendChild(renderItem(p)); });
    $('[data-pk-empty]').hidden = state.passkeys.length > 0;

    $('[data-pk-totp-state]').textContent = !state.totp
      ? 'Off. Set one up as a backup to your passkeys.'
      : (state.passkeys.length
        ? 'On. You can type a 6-digit code instead of using a passkey.'
        : 'On. You type a 6-digit code from the app when you sign in.');
    $('[data-pk-totp-start]', $('[data-pk-methods]')).hidden = state.totp;
    var canTurnOff = state.totp && (state.passkeys.length > 0 || !state.required);
    $('[data-pk-totp-off]').hidden = !canTurnOff;

    var dismissed = false;
    try { dismissed = localStorage.getItem(NUDGE_KEY) === '1'; } catch (e) { dismissed = false; }
    var nudge = supported && state.totp && state.passkeys.length === 0 && !dismissed;
    $('[data-pk-nudge]').hidden = !nudge;
    // The nudge stands in for the empty Passkeys list, so "Add a passkey" isn't offered twice.
    $('[data-pk-passkeys-section]').hidden = nudge;
  }

  async function load() {
    try {
      var data = await request('GET', '/api/core/passkeys');
      if (!data.passkeys_enabled) return;
      state.passkeys = data.passkeys || [];
      state.totp = !!data.totp_enabled;
      state.twoFactor = !!data.two_factor_enabled;
      state.required = !!data.two_factor_required;
      showError('');
      render();
    } catch (err) {
      if (err.status === 401) return; // the page's own session handling takes over
      card.hidden = false;
      showError('Your passkeys couldn’t be loaded. Refresh the page to try again.');
    }
  }

  // --- the bottom sheet --------------------------------------------------------------------------------------

  function openSheet(opts) {
    $('[data-pk-sheet-title]', sheet).textContent = opts.title;
    $('[data-pk-sheet-lead]', sheet).textContent = opts.lead || '';
    $('[data-pk-sheet-lead]', sheet).hidden = !opts.lead;
    $('[data-pk-field-name]', sheet).hidden = !opts.name;
    $('[data-pk-input-name]', sheet).value = opts.nameValue || '';
    $('[data-pk-input-name]', sheet).placeholder = opts.namePlaceholder || '';
    $('[data-pk-field-password]', sheet).hidden = !opts.password;
    $('[data-pk-input-password]', sheet).value = '';
    $('[data-pk-codes]', sheet).hidden = true;
    $('[data-pk-codes]', sheet).textContent = '';
    sheetError('');
    var ok = $('[data-pk-sheet-ok]', sheet);
    ok.textContent = opts.ok || 'Continue';
    ok.hidden = !!opts.noOk;
    ok.disabled = false;
    $('[data-pk-sheet-cancel]', sheet).textContent = opts.cancel || 'Cancel';
    $('[data-pk-sheet-cancel]', sheet).hidden = !!opts.noCancel;
    sheetSubmit = opts.submit || null;
    if (!sheet.open) sheet.showModal();
    var focus = opts.name ? $('[data-pk-input-name]', sheet) : (opts.password ? $('[data-pk-input-password]', sheet) : ok);
    setTimeout(function () { focus.focus(); }, 30);
  }

  function sheetError(message) {
    var el = $('[data-pk-sheet-error]', sheet);
    el.textContent = message || '';
    el.hidden = !message;
  }

  function closeSheet() { if (sheet.open) sheet.close(); sheetSubmit = null; }

  $('[data-pk-sheet-cancel]', sheet).addEventListener('click', closeSheet);
  sheet.addEventListener('cancel', function () { sheetSubmit = null; });
  $('[data-pk-sheet-form]', sheet).addEventListener('submit', async function (event) {
    event.preventDefault();
    if (!sheetSubmit) { closeSheet(); return; }
    var ok = $('[data-pk-sheet-ok]', sheet);
    ok.disabled = true;
    sheetError('');
    try {
      await sheetSubmit({
        name: $('[data-pk-input-name]', sheet).value,
        password: $('[data-pk-input-password]', sheet).value
      });
    } catch (err) {
      sheetError((err && err.userMessage) || window.BizePasskeys.friendlyError(err));
    } finally {
      ok.disabled = false;
    }
  });

  // --- flows -----------------------------------------------------------------------------------------------

  function finishFirstFactor() {
    if (state.enrolRequired) {
      window.location.href = state.returnTo || '/dashboard';
      return;
    }
    closeSheet();
    load();
  }

  function showBackupCodes(codes) {
    openSheet({
      title: 'Save your backup codes',
      lead: 'If you lose your devices, each code lets you sign in once. Keep them somewhere safe: they won’t be shown again.',
      ok: 'I’ve saved them',
      noCancel: true,
      submit: async function () { finishFirstFactor(); }
    });
    var list = $('[data-pk-codes]', sheet);
    codes.forEach(function (code) {
      var li = document.createElement('li');
      li.textContent = code;
      list.appendChild(li);
    });
    list.hidden = false;
  }

  // Add a passkey; with `replacing`, set that one up again so it works without a password. The new one is saved
  // first, then the old one is removed, so the account is never left without it.
  function openAdd(replacing) {
    var again = replacing && replacing.id ? replacing : null;
    openSheet({
      title: again ? 'Set up “' + again.name + '” again' : 'Add a passkey',
      lead: again
        ? 'This makes it work for signing in without your email or password. Use the same device or security key; it replaces the old one.'
        : 'Your device will ask for your fingerprint, face or screen lock. You can also use a security key or your phone.',
      name: !again,
      namePlaceholder: 'e.g. Work laptop',
      ok: 'Continue',
      submit: async function (values) {
        try {
          var result = await window.BizePasskeys.register({
            csrf: csrf(),
            name: again ? null : (values.name.trim() || null),
            password: values.password || null,
            replace: again ? again.id : null
          });
          if (result.backup_codes && result.backup_codes.length) {
            showBackupCodes(result.backup_codes);
          } else {
            closeSheet();
            load();
          }
        } catch (err) {
          if (err.code === 'reauth_required') {
            $('[data-pk-field-password]', sheet).hidden = false;
            $('[data-pk-sheet-lead]', sheet).textContent = 'For your security, confirm your password, then continue.';
            $('[data-pk-input-password]', sheet).focus();
            if (values.password) throw err; // a wrong password: say so
            return;
          }
          err.userMessage = window.BizePasskeys.friendlyError(err);
          throw err;
        }
      }
    });
  }

  function openRename(p) {
    openSheet({
      title: 'Rename passkey',
      name: true,
      nameValue: p.name,
      ok: 'Save',
      submit: async function (values) {
        await request('PATCH', '/api/core/passkeys/' + encodeURIComponent(p.id), { name: values.name });
        closeSheet();
        load();
      }
    });
  }

  function openRemove(p) {
    var last = state.passkeys.length === 1 && !state.totp;
    if (last && state.required) {
      openSheet({
        title: 'Keep this passkey for now',
        lead: 'Administrators must keep two-factor authentication on. Add another passkey or an authenticator app first, then remove this one.',
        noOk: true,
        cancel: 'Close'
      });
      return;
    }
    openSheet({
      title: 'Remove “' + p.name + '”?',
      lead: last
        ? 'This is your only way to confirm it’s you. Removing it turns two-factor authentication off and deletes your backup codes.'
        : 'You won’t be able to sign in with it any more. Your other ways to confirm it’s you stay as they are.',
      password: last,
      ok: 'Remove',
      submit: async function (values) {
        await request('DELETE', '/api/core/passkeys/' + encodeURIComponent(p.id), last ? { password: values.password } : {});
        closeSheet();
        load();
      }
    });
  }

  function openTotpOff() {
    var lastFactor = state.passkeys.length === 0;
    openSheet({
      title: 'Turn off the authenticator app?',
      lead: lastFactor
        ? 'This turns two-factor authentication off and deletes your backup codes.'
        : 'You’ll confirm it’s you with a passkey or a backup code instead.',
      ok: 'Turn off',
      submit: async function (values) {
        try {
          await request('POST', '/auth/2fa/disable', values.password ? { password: values.password } : {});
        } catch (err) {
          if (err.code !== 'reauth_required' || values.password) throw err;
          $('[data-pk-field-password]', sheet).hidden = false;
          $('[data-pk-sheet-lead]', sheet).textContent = 'Confirm your password. If you sign in with Google, sign in again to continue.';
          $('[data-pk-input-password]', sheet).focus();
          return;
        }
        closeSheet();
        load();
      }
    });
  }

  function openAuthenticatorSetup() {
    var legacy = document.getElementById('enable-2fa-btn');
    if (legacy) legacy.click();
  }

  // With a passkey already protecting the account, adding an authenticator app needs the same fresh proof as
  // adding a passkey: a recent sign-in, or the password.
  async function startAuthenticatorApp() {
    if (!state.twoFactor) { openAuthenticatorSetup(); return; }
    try {
      await request('POST', '/api/core/passkeys/reauth', {});
      openAuthenticatorSetup();
      return;
    } catch (err) {
      if (err.code !== 'reauth_required') { showError(err.userMessage); return; }
    }
    openSheet({
      title: 'Confirm it’s you',
      lead: 'Enter your password to add an authenticator app.',
      password: true,
      ok: 'Continue',
      submit: async function (values) {
        await request('POST', '/api/core/passkeys/reauth', { password: values.password });
        closeSheet();
        openAuthenticatorSetup();
      }
    });
  }

  card.addEventListener('click', function (event) {
    var target = event.target.closest('button');
    if (!target) return;
    if (target.hasAttribute('data-pk-add')) openAdd(null);
    else if (target.hasAttribute('data-pk-totp-start')) startAuthenticatorApp(); else if (target.hasAttribute('data-pk-totp-off')) openTotpOff();
    else if (target.hasAttribute('data-pk-dismiss')) {
      try { localStorage.setItem(NUDGE_KEY, '1'); } catch (e) { /* private mode: dismiss for this view only */ }
      $('[data-pk-nudge]').hidden = true;
      $('[data-pk-passkeys-section]').hidden = false;
    }
  });

  document.addEventListener('bize:2fa-changed', load);

  (async function init() {
    try {
      var me = await request('GET', '/auth/me');
      if (me.user) {
        state.enrolRequired = !!me.user.two_factor_enrollment_required;
        var returnTo = me.user.return_to;
        state.returnTo = (typeof returnTo === 'string' && returnTo.indexOf('/oauth/authorize?') === 0) ? returnTo : null;
      }
    } catch (e) { /* the list load below reports problems */ }
    load();
  })();
})();
