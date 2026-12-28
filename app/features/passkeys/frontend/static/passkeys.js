/*
 * Passkeys in the browser (wb AUTH-PASSKEYS, .agents/plans/passkeys.md).
 *
 * The native WebAuthn API, no framework. The server sends the options as JSON (base64url for bytes); this turns
 * them into what navigator.credentials needs, and the result back into JSON. We don't use
 * PublicKeyCredential.parseCreationOptionsFromJSON: older Safari lacks it.
 *
 * window.BizePasskeys = { supported(), conditionalAvailable(), signIn(opts), passwordless(opts), register(opts), assertion(opts) }
 */
(function () {
  'use strict';

  function toBytes(b64url) {
    var b64 = String(b64url).replace(/-/g, '+').replace(/_/g, '/');
    while (b64.length % 4) b64 += '=';
    var raw = atob(b64);
    var bytes = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
    return bytes.buffer;
  }

  function toB64url(buffer) {
    if (!buffer) return null;
    var bytes = new Uint8Array(buffer);
    var raw = '';
    for (var i = 0; i < bytes.length; i++) raw += String.fromCharCode(bytes[i]);
    return btoa(raw).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }

  function descriptors(list) {
    return (list || []).map(function (d) {
      var out = { type: d.type || 'public-key', id: toBytes(d.id) };
      if (d.transports) out.transports = d.transports;
      return out;
    });
  }

  function creationOptions(o) {
    var out = Object.assign({}, o, {
      challenge: toBytes(o.challenge),
      user: Object.assign({}, o.user, { id: toBytes(o.user.id) }),
      excludeCredentials: descriptors(o.excludeCredentials)
    });
    return out;
  }

  function requestOptions(o) {
    return Object.assign({}, o, {
      challenge: toBytes(o.challenge),
      allowCredentials: descriptors(o.allowCredentials)
    });
  }

  function credentialJSON(cred) {
    var r = cred.response;
    var response = { clientDataJSON: toB64url(r.clientDataJSON) };
    if (r.attestationObject) {
      response.attestationObject = toB64url(r.attestationObject);
      response.transports = typeof r.getTransports === 'function' ? r.getTransports() : [];
    } else {
      response.authenticatorData = toB64url(r.authenticatorData);
      response.signature = toB64url(r.signature);
      if (r.userHandle) response.userHandle = toB64url(r.userHandle);
    }
    var out = { id: cred.id, rawId: toB64url(cred.rawId), type: cred.type, response: response };
    if (cred.authenticatorAttachment) out.authenticatorAttachment = cred.authenticatorAttachment;
    return out;
  }

  // Plain-English messages for what the browser can throw. NotAllowedError covers "cancelled" and "timed out".
  function friendlyError(err) {
    var name = err && err.name;
    if (name === 'NotAllowedError' || name === 'AbortError') return 'Passkey request cancelled or timed out. Try again when you’re ready.';
    if (name === 'InvalidStateError') return 'This device already has a passkey for your account.';
    if (name === 'SecurityError') return 'Passkeys can’t be used on this address.';
    if (name === 'NotSupportedError') return 'This device can’t make a passkey.';
    return (err && err.userMessage) || 'Something went wrong with the passkey. Please try again.';
  }

  // `send` stands in for fetch(): the sign-in form passes its own, so that closing it stops whatever comes next.
  async function post(url, body, csrf, send) {
    // nosemgrep: raw-fetch-post -- X-CSRFToken attached below (headers); these routes are CSRF-protected
    var res = await (send || fetch)(url, {
      method: 'POST',
      credentials: 'same-origin',
      // CSRF on HTTPS needs a same-origin Referer; pages such as Google sign-in's challenge send none by default.
      referrerPolicy: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf || '' },
      body: JSON.stringify(body || {})
    });
    var data = {};
    try { data = await res.json(); } catch (e) { data = {}; }
    if (!res.ok) {
      var error = new Error(data.error || 'Request failed');
      error.userMessage = data.error ||
        (res.status === 429 ? 'Too many tries. Wait a minute, then try again.' : 'Something went wrong. Please try again.');
      error.status = res.status;
      error.code = data.code;
      throw error;
    }
    return data;
  }

  function supported() {
    return !!(window.PublicKeyCredential && navigator.credentials && window.isSecureContext);
  }

  // Second factor at sign-in. Resolves with the server's sign-in answer ({message, user, next?}).
  async function signIn(opts) {
    var csrf = (opts && opts.csrf) || '';
    var start = await post('/auth/passkey/options', {}, csrf, opts && opts.fetch);
    var request = { publicKey: requestOptions(start.options) };
    if (opts && opts.signal) request.signal = opts.signal;
    var credential = await navigator.credentials.get(request);
    return post('/auth/passkey/verify', {
      credential: credentialJSON(credential),
      remember_device: !!(opts && opts.rememberDevice),
      device_fingerprint: (opts && opts.deviceFingerprint) || {}
    }, csrf, opts && opts.fetch);
  }

  // Whether the browser can offer passkeys in a field's autofill (mediation: "conditional").
  async function conditionalAvailable() {
    if (!supported() || typeof window.PublicKeyCredential.isConditionalMediationAvailable !== 'function') return false;
    try { return !!(await window.PublicKeyCredential.isConditionalMediationAvailable()); } catch (e) { return false; }
  }

  // Sign in with a passkey alone (wb AUTH-PASSKEYS-PASSWORDLESS): no email, no password. opts.conditional runs it
  // as the autofill request, opts.signal cancels it. Resolves with the server's sign-in answer ({message, user, next?}).
  async function passwordless(opts) {
    var csrf = (opts && opts.csrf) || '';
    var start = await post('/auth/passkey/passwordless/options', {}, csrf, opts && opts.fetch);
    var request = { publicKey: requestOptions(start.options) };
    if (opts && opts.conditional) request.mediation = 'conditional';
    if (opts && opts.signal) request.signal = opts.signal;
    var credential = await navigator.credentials.get(request);
    return post('/auth/passkey/passwordless/verify', { credential: credentialJSON(credential) }, csrf, opts && opts.fetch);
  }

  // Add a passkey to the signed-in account. Resolves with {passkey, backup_codes}.
  async function register(opts) {
    var csrf = (opts && opts.csrf) || '';
    var body = {};
    if (opts && opts.password) body.password = opts.password;
    if (opts && opts.replace) body.replace_passkey_id = opts.replace;
    var start = await post('/api/core/passkeys/register/options', body, csrf);
    var credential = await navigator.credentials.create({ publicKey: creationOptions(start.options) });
    var payload = { credential: credentialJSON(credential) };
    // Whether the browser made it discoverable (usable without a password): the Settings label only.
    var ext = typeof credential.getClientExtensionResults === 'function' ? credential.getClientExtensionResults() : {};
    if (ext && ext.credProps && typeof ext.credProps.rk === 'boolean') {
      payload.credential.clientExtensionResults = { credProps: { rk: ext.credProps.rk } };
    }
    if (opts && opts.name) payload.name = opts.name;
    return post('/api/core/passkeys/register', payload, csrf);
  }

  // The staff and portal realms have independent credentials and session issuers.
  function wireSiteKeys(panel) {
    var admin = panel.dataset.keySite === 'admin';
    var base = admin ? '/passkeys/' : '/portal/api/passkeys/';
    var csrf = admin ? panel.querySelector('[name="csrf_token"]').value :
      document.querySelector('meta[name="csrf-token"]').content;
    var error = panel.querySelector('[data-key-error]');
    var buttons = panel.querySelectorAll('[data-key-action]');
    buttons.forEach(function (button) {
      var action = button.dataset.keyAction;
      if (!supported() && action !== 'remove') return;
      button.hidden = false;
      button.addEventListener('click', async function () {
        error.hidden = true;
        if (action === 'remove' && !window.confirm('Remove this passkey?')) return;
        buttons.forEach(function (item) { item.disabled = true; });
        try {
          var path = base;
          if (!admin && action === 'login') path += encodeURIComponent(panel.dataset.keyCustomer) + '/';
          var body = {};
          if (action === 'remove') {
            path += 'remove/' + encodeURIComponent(button.dataset.keyId);
          } else {
            path += action === 'login' ? 'login' : 'register';
            var start = await post(path + '/options', {}, csrf);
            var cred = action === 'register'
              ? await navigator.credentials.create({ publicKey: creationOptions(start.options) })
              : await navigator.credentials.get({ publicKey: requestOptions(start.options) });
            body.credential = credentialJSON(cred);
          }
          var result = await post(path, body, csrf);
          if (!result.redirect) throw new Error('No redirect');
          window.location.assign(result.redirect);
        } catch (err) {
          error.textContent = friendlyError(err);
          error.hidden = false;
          buttons.forEach(function (item) { item.disabled = false; });
        }
      });
    });
  }

  document.querySelectorAll('[data-key-site]').forEach(wireSiteKeys);

  // A fresh passkey assertion for a sensitive action (ACCOUNT-CLOSE): asks opts.optionsUrl for a challenge and
  // resolves with the credential JSON, which the caller sends with its own request.
  async function assertion(opts) {
    var start = await post(opts.optionsUrl, {}, (opts && opts.csrf) || '');
    var credential = await navigator.credentials.get({ publicKey: requestOptions(start.options) });
    return credentialJSON(credential);
  }

  window.BizePasskeys = {
    assertion: assertion,
    supported: supported,
    conditionalAvailable: conditionalAvailable,
    signIn: signIn,
    passwordless: passwordless,
    register: register,
    friendlyError: friendlyError
  };
})();
