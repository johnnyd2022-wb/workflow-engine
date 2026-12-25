// "Share with auditor" on the food safety pages (WB AUDIT-CONNECT). Copy, check, share, cancel.
// The full link exists only in this sheet, once: the server keeps a hash of it.
(function () {
  'use strict';

  var sheet = document.querySelector('[data-audit-share]');
  var opener = document.querySelector('[data-audit-share-open]');
  if (!sheet || !opener || sheet.dataset.bound === '1') return;
  sheet.dataset.bound = '1';

  var API = '/api/compliant/audit-links';
  var form = sheet.querySelector('[data-audit-form]');
  var tick = form.elements.confirmed;
  var create = form.querySelector('[type="submit"]');
  var make = sheet.querySelector('[data-audit-make]');
  var error = sheet.querySelector('[data-audit-error]');
  var url = sheet.querySelector('[data-audit-url]');
  var title = sheet.querySelector('#audit-share-title');
  var copyId = null;

  function say(message) { error.textContent = message || ''; error.hidden = !message; }
  function step(name) {
    sheet.querySelectorAll('[data-audit-step]').forEach(function (part) { part.hidden = part.dataset.auditStep !== name; });
  }
  function day(iso) {
    return new Date(iso).toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' });
  }
  function moment(iso) {
    return new Date(iso).toLocaleString('en-NZ', { day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit' });
  }
  async function call(path, body) {
    var options = { credentials: 'same-origin', cache: 'no-store' };
    if (body !== undefined) {
      var meta = document.querySelector('meta[name="csrf-token"]');
      options.method = 'POST';
      options.headers = { 'Content-Type': 'application/json', 'X-CSRFToken': meta ? meta.content : '' };
      options.body = JSON.stringify(body);
    }
    var response = await fetch(API + path, options);
    var answer = await response.json().catch(function () { return {}; });
    if (!response.ok) throw new Error(answer.error || "That didn't work. Try again.");
    return answer;
  }
  function node(tag, text, className) {
    var made = document.createElement(tag);
    if (text) made.textContent = text;
    if (className) made.className = className;
    return made;
  }

  var STATES = { working: ['Working', 'np3-tag np3-tag--good'], ended: ['Ended', 'np3-tag'], cancelled: ['Cancelled', 'np3-tag'] };
  function row(link) {
    var item = node('li');
    var words = node('div');
    var state = STATES[link.state];
    var ending = link.state === 'cancelled' ? 'Cancelled ' + day(link.cancelled_at)
      : (link.state === 'ended' ? 'Ended ' : 'Ends ') + day(link.expires_at);
    words.append(
      node('strong', link.label || 'Shared ' + day(link.shared_at)),
      node('span', (link.label ? 'Shared ' + day(link.shared_at) + '. ' : '') + ending, 'workspace-caption'),
      node('span', link.open_count
        ? 'Opened ' + (link.open_count === 1 ? 'once' : link.open_count + ' times') + ', last ' + moment(link.last_opened_at)
        : 'Not opened yet', 'workspace-caption')
    );
    item.append(words, node('span', state[0], state[1]));
    if (link.state === 'working') {
      var stop = node('button', 'Cancel link', 'np3-link');
      stop.type = 'button';
      stop.setAttribute('aria-label', 'Cancel link: ' + (link.label || 'shared ' + day(link.shared_at)));
      stop.addEventListener('click', async function () {
        stop.disabled = true;
        try {
          await call('/' + link.id + '/cancel', {});
          say('');
          await refresh();
          title.focus();
        } catch (problem) { stop.disabled = false; say(problem.message); }
      });
      item.append(stop);
    }
    return item;
  }
  async function refresh() {
    var links = (await call('')).links;
    var list = sheet.querySelector('[data-audit-links]');
    list.replaceChildren.apply(list, links.map(row));
    sheet.querySelector('[data-audit-history]').hidden = !links.length;
  }

  function reset() {
    copyId = null;
    url.value = '';
    form.reset();
    tick.disabled = true;
    create.disabled = true;
    make.disabled = false;
    sheet.querySelector('[data-audit-tick-hint]').hidden = false;
    sheet.querySelector('[data-audit-making]').textContent = '';
    sheet.querySelector('[data-audit-copied]').textContent = '';
    say('');
    step('start');
  }

  opener.addEventListener('click', function () {
    reset();
    sheet.showModal();
    refresh().catch(function (problem) { say(problem.message); });
  });
  sheet.querySelector('[data-audit-close]').addEventListener('click', function () { sheet.close(); });
  sheet.addEventListener('close', reset);

  make.addEventListener('click', async function () {
    make.disabled = true;
    say('');
    sheet.querySelector('[data-audit-making]').textContent = 'Making the copy. This can take a minute.';
    try {
      var copy = (await call('', {})).link;
      if (!sheet.open) return;
      copyId = copy.id;
      sheet.querySelector('[data-audit-copy-facts]').textContent = 'Copy made ' + moment(copy.copied_at) + ', ' +
        copy.pages + (copy.pages === 1 ? ' page.' : ' pages.') + " Records you add later won't be in it.";
      sheet.querySelector('[data-audit-file]').href = API + '/' + copy.id + '/file';
      sheet.querySelector('[data-audit-preview]').href = '/compliant/nz-alcohol/food-safety/audit-links/' + copy.id + '/preview';
      step('check');
      title.focus();
    } catch (problem) { say(problem.message); }
    make.disabled = false;
    sheet.querySelector('[data-audit-making]').textContent = '';
  });

  // The server checks this too: it refuses to share a copy nobody has opened.
  sheet.querySelector('[data-audit-file]').addEventListener('click', function () {
    tick.disabled = false;
    sheet.querySelector('[data-audit-tick-hint]').hidden = true;
  });
  tick.addEventListener('change', function () { create.disabled = !tick.checked; });

  form.addEventListener('submit', async function (event) {
    event.preventDefault();
    if (!copyId) return;
    create.disabled = true;
    say('');
    try {
      var made = await call('/' + copyId + '/share', {
        days: Number(form.elements.days.value), label: form.elements.label.value, confirmed: tick.checked,
      });
      url.value = window.location.origin + made.path;
      step('done');
      url.focus();
      url.select();
      refresh().catch(function () {});
    } catch (problem) { create.disabled = !tick.checked; say(problem.message); }
  });

  sheet.querySelector('[data-audit-copy]').addEventListener('click', async function () {
    var note = sheet.querySelector('[data-audit-copied]');
    url.select();
    try {
      await navigator.clipboard.writeText(url.value);
      note.textContent = 'Copied. Paste it into your own email to the auditor.';
    } catch (_error) {
      note.textContent = 'Press Ctrl+C, or hold the link, to copy it.';
    }
  });
})();
