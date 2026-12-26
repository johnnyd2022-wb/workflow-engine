// The auditor's page (WB AUDIT-CONNECT). The link's token is in the address after "#", which browsers never
// send. It goes to the server only in a request body. No analytics or session recording run on this page.
(function () {
  'use strict';

  var pack = document.querySelector('[data-pack]');
  var refused = document.querySelector('[data-refused]');
  var loading = document.querySelector('[data-loading]');
  var form = document.querySelector('[data-open]');

  function when(iso, withTime) {
    var options = { day: 'numeric', month: 'long', year: 'numeric' };
    if (withTime) { options.hour = 'numeric'; options.minute = '2-digit'; }
    return new Date(iso).toLocaleString('en-NZ', options);
  }
  function size(details) {
    var megabytes = details.size_bytes / 1048576;
    return details.pages + (details.pages === 1 ? ' page, ' : ' pages, ') +
      (megabytes < 0.1 ? 'under 0.1' : megabytes.toFixed(1)) + ' MB';
  }
  function show(details) {
    pack.querySelector('[data-business]').textContent = details.business_name;
    pack.querySelector('[data-copied]').textContent = when(details.copied_at, true);
    pack.querySelector('[data-size]').textContent = size(details);
    pack.querySelector('[data-ends]').textContent = details.expires_at ? when(details.expires_at, true) : 'On the date you choose';
    pack.hidden = false;
  }
  function refuse(message) {
    loading.hidden = true;
    pack.hidden = true;
    if (message) refused.querySelector('[data-refused-text]').textContent = message;
    refused.hidden = false;
  }

  if (pack.dataset.details) { show(JSON.parse(pack.dataset.details)); return; }
  if (loading.hidden) return;  // the server already said this link doesn't work

  async function load() {
    var token = window.location.hash.slice(1);
    refused.hidden = true;
    pack.hidden = true;
    loading.hidden = false;
    var response;
    try {
      // nosemgrep: raw-fetch-post -- no session and no CSRF token here; the link's token is the permission
      response = await fetch('/audit-pack/details', {
        method: 'POST',
        credentials: 'omit',
        cache: 'no-store',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token: token }),
      });
    } catch (_error) {
      refuse("We couldn't reach biz-e. Check your connection and reload this page.");
      return;
    }
    if (response.status === 429) { refuse('Too many tries. Wait a minute, then reload this page.'); return; }
    if (response.status >= 500) { refuse('Something went wrong at our end. Reload this page to try again.'); return; }
    if (!response.ok) { refuse('It may have ended or been cancelled. Ask the business for a new one.'); return; }
    loading.hidden = true;
    form.elements.token.value = token;
    show(await response.json());
    pack.querySelector('[data-business]').focus();
  }

  window.addEventListener('hashchange', load);
  load();
})();
