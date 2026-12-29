// People page (plan 0.4): list people, add by invite link, change roles, deactivate.
// The server enforces every rule (last admin, own role, auditor end dates); this page
// only presents them and shows the server's message when it refuses.
(function () {
  'use strict';

  function $(root, sel) { return root.querySelector(sel); }

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') : '';
  }

  async function api(method, url, body) {
    var headers = { 'Accept': 'application/json' };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (method !== 'GET') headers['X-CSRFToken'] = csrfToken();
    var resp = await fetch(url, {
      method: method, credentials: 'include', headers: headers,
      body: body === undefined ? undefined : JSON.stringify(body)
    });
    var data = {};
    try { data = await resp.json(); } catch (_) { /* empty body */ }
    if (!resp.ok) throw Object.assign(new Error(data.error || ('Request failed (' + resp.status + ')')), { body: data });
    return data;
  }

  function formatDate(iso) {
    if (!iso) return '';
    var d = new Date(iso);
    if (isNaN(d)) return '';
    return d.toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' });
  }

  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') n.textContent = attrs[k];
      else if (k === 'className') n.className = attrs[k];
      else n.setAttribute(k, attrs[k]);
    });
    (kids || []).forEach(function (c) { if (c) n.append(c); });
    return n;
  }

  function initials(name) {
    var parts = String(name || '?').replace(/@.*/, '').split(/[\s._-]+/).filter(Boolean);
    return ((parts[0] || '?')[0] + (parts.length > 1 ? parts[parts.length - 1][0] : '')).toUpperCase();
  }

  function plural(n, one, many) { return n + ' ' + (n === 1 ? one : many); }

  var STATUS_LABELS = { active: 'Active', invited: 'Invited', deactivated: 'Deactivated', expired: 'Access ended' };
  var STATUS_ORDER = { active: 0, invited: 1, expired: 2, deactivated: 3 };
  var AREAS = { production: 'Production', inventory: 'Inventory', costs: 'Costs', hub: 'Producer Hub', sales: 'Sales', compliance: 'Compliance', users: 'People', settings: 'Settings' };

  function init(root) {
    if (!root || root.dataset.peopleBound === '1') return;
    root.dataset.peopleBound = '1';

    var state = { people: [], roles: [], me: null };
    var rolesState = null;
    var rows = $(root, '[data-people-rows]');
    var roleList = $(root, '[data-people-role-guide]');
    var message = $(root, '[data-people-message]');
    var dialog = document.querySelector('[data-people-dialog]');
    var form = $(dialog, '[data-people-form]');
    var formError = $(dialog, '[data-people-form-error]');
    var roleSelect = $(dialog, '[data-people-role-select]');
    var roleHint = $(dialog, '[data-people-role-hint]');
    var expiryField = $(dialog, '[data-people-expiry-field]');
    var inviteResult = $(dialog, '[data-people-invite-result]');
    var roleDialog = document.querySelector('[data-role-dialog]');
    var roleForm = $(roleDialog, '[data-custom-role-form]');
    var roleError = $(roleDialog, '[data-role-error]');

    function say(text, ok) {
      message.textContent = text;
      message.className = 'pp-message ' + (ok ? 'pp-message--ok' : 'pp-message--error');
      message.hidden = !text;
    }

    function needsExpiry(value) {
      var r = state.roles.find(function (x) { return x.value === value; });
      return !!(r && r.needs_expiry);
    }

    function roleLabel(value) {
      var r = state.roles.find(function (x) { return x.value === value; });
      return r ? r.label : value;
    }

    // The list can be loaded again while an invitation is being typed (a late answer to something else), so an open
    // form keeps the role chosen in it. One that can't be given any more is never swapped for another.
    function fillInviteRoles() {
      var typing = dialog.open && !form.hidden;
      var chosen = roleSelect.value;
      var chosenLabel = roleSelect.selectedOptions.length ? roleSelect.selectedOptions[0].text : '';
      roleSelect.replaceChildren();
      state.roles.forEach(function (r) {
        var opt = el('option', { value: r.value, text: r.label });
        opt.disabled = r.assignable === false;
        if (r.value === 'member') { opt.selected = true; opt.setAttribute('selected', ''); }
        roleSelect.append(opt);
      });
      if (typing) {
        var still = state.roles.some(function (r) { return r.value === chosen && r.assignable !== false; });
        if (!still) roleSelect.prepend(el('option', { value: '', text: 'Choose a role' }));
        roleSelect.value = still ? chosen : '';
        if (!still && chosen) formProblem('“' + chosenLabel + '” can’t be given any more. Choose another role.');
      }
      syncRoleHint();
    }

    function formProblem(text) {
      formError.textContent = text;
      formError.hidden = false;
    }

    function syncRoleHint() {
      var r = state.roles.find(function (x) { return x.value === roleSelect.value; });
      roleHint.textContent = r ? r.description : '';
      expiryField.hidden = !needsExpiry(roleSelect.value);
    }

    // What a role could do when it was picked: the server refuses it if that has changed since (role_edits.py).
    var pickedMark = null;
    function roleMark(value) {
      var r = state.roles.find(function (x) { return x.value === value; });
      return (r && r.access_mark) || null;
    }
    function pickRole() { pickedMark = roleMark(roleSelect.value); syncRoleHint(); }
    function chosenRoleChanged(err) { return Boolean(err && err.code === 'chosen_role_changed'); }

    // --- one person ------------------------------------------------------------------------
    function statusWords(p) {
      var words = STATUS_LABELS[p.status] || p.status;
      if (p.status === 'invited' && p.invite_expires_at) words += ' · link expires ' + formatDate(p.invite_expires_at);
      else if (p.access_expires_at) words += (p.status === 'expired' ? ' · ended ' : ' · until ') + formatDate(p.access_expires_at);
      return words;
    }

    function roleControl(p, isMe) {
      var sel = el('select', { className: 'pp-role-select', 'aria-label': 'Role for ' + p.display_name });
      state.roles.forEach(function (r) {
        var o = el('option', { value: r.value, text: r.label });
        o.disabled = r.assignable === false;
        if (r.value === p.role) o.selected = true;
        sel.append(o);
      });
      // A role made since this page opened: say so, rather than let the first one in the list look like theirs.
      var unknown = !state.roles.some(function (r) { return r.value === p.role; });
      if (unknown) sel.append(el('option', { value: p.role, text: 'A newer role: reload', selected: '' }));
      sel.disabled = isMe || p.status === 'deactivated' || unknown;
      if (isMe) sel.title = "You can't change your own role. Ask another admin.";
      sel.addEventListener('change', function () { changeRole(p, sel); });
      return sel;
    }

    function actionButtons(p, isMe) {
      var wrap = el('div', { className: 'pp-actions' });
      function add(text, handler, danger) {
        var b = el('button', { type: 'button', className: 'pp-link' + (danger ? ' pp-link--danger' : ''), text: text });
        b.addEventListener('click', function (event) { event.stopPropagation(); handler(); });
        wrap.append(b);
      }
      if (p.status === 'invited') add('New invite link', function () { reissue(p); });
      if (!isMe && p.status !== 'deactivated' && needsExpiry(p.role)) add('Change end date', function () { changeEndDate(p); });
      if (!isMe && (p.status === 'active' || p.status === 'expired' || p.status === 'invited')) {
        add(p.status === 'invited' ? 'Cancel invite' : 'Deactivate', function () { deactivate(p); }, true);
      }
      if (p.status === 'deactivated') add('Reactivate', function () { reactivate(p); });
      return wrap;
    }

    function personRow(p) {
      var isMe = state.me && p.id === state.me.id;
      var li = el('li', { className: 'pp-person pp-person--' + p.status, 'data-person-id': p.id });
      var who = el('div', { className: 'pp-who' });
      var name = el('span', { className: 'pp-name', text: p.display_name });
      who.append(name);
      if (isMe) who.append(el('span', { className: 'pp-you', text: 'You' }));
      if (p.display_name !== p.email) who.append(el('span', { className: 'pp-email', text: p.email }));
      var twoFactor = p.status === 'invited' ? '' : (p.two_factor_enabled ? '2FA on' : '2FA off');
      li.append(
        el('span', { className: 'pp-avatar', 'aria-hidden': 'true', text: initials(p.display_name) }),
        who,
        el('span', { className: 'pp-role-text', text: roleLabel(p.role) }),
        el('div', { className: 'pp-role' }, [roleControl(p, isMe)]),
        el('span', { className: 'pp-status pp-status--' + p.status, text: statusWords(p) }),
        el('span', { className: 'pp-2fa' + (p.two_factor_enabled ? '' : ' pp-2fa--off'), text: twoFactor }),
        actionButtons(p, isMe)
      );
      return li;
    }

    function render() {
      rows.replaceChildren();
      if (!state.people.length) {
        rows.append(el('li', { className: 'pp-empty', text: 'No one here yet.' }));
      }
      var sorted = state.people.slice().sort(function (a, b) {
        return (STATUS_ORDER[a.status] || 0) - (STATUS_ORDER[b.status] || 0) || a.display_name.toLowerCase().localeCompare(b.display_name.toLowerCase());
      });
      sorted.forEach(function (p) { rows.append(personRow(p)); });
      var count = function (status) { return state.people.filter(function (p) { return p.status === status; }).length; };
      var parts = [plural(count('active'), 'person can sign in', 'people can sign in')];
      if (count('invited')) parts.push(plural(count('invited'), 'invite waiting', 'invites waiting'));
      if (count('expired')) parts.push(plural(count('expired'), 'auditor finished', 'auditors finished'));
      if (count('deactivated')) parts.push(count('deactivated') + ' deactivated');
      $(root, '[data-people-summary]').textContent = parts.join(' · ');
      renderRoles();
    }

    // --- roles ---------------------------------------------------------------------------------
    function holders(value) { return state.people.filter(function (p) { return p.role === value && p.status !== 'deactivated'; }).length; }

    function renderRoles() {
      roleList.replaceChildren();
      var customs = (rolesState && rolesState.custom_roles) || [];
      state.roles.forEach(function (r) {
        var custom = customs.find(function (c) { return c.value === r.value; });
        var li = el('li', { className: 'pp-role-row' + (r.custom ? ' pp-role-row--custom' : '') });
        var text = el('div', { className: 'pp-role-what' }, [el('strong', { text: r.label }), el('span', { text: r.description })]);
        if (r.custom && custom) {
          var base = (rolesState.built_in || []).find(function (b) { return b.value === custom.base_role; });
          var bits = ['From ' + (base ? base.label : custom.base_role), plural(custom.permissions.length, 'permission', 'permissions')];
          if (custom.site_access_mode === 'selected') bits.push('selected sites only');
          text.append(el('small', { text: bits.join(' · ') }));
        }
        li.append(text, el('span', { className: 'pp-holders', text: plural(holders(r.value), 'person', 'people') }));
        if (custom) {
          var edit = el('button', { type: 'button', className: 'pp-link', text: 'Edit', 'aria-label': 'Edit ' + r.label });
          edit.addEventListener('click', function () { openRole(custom); });
          li.append(edit);
        } else {
          li.append(el('span', { className: 'pp-builtin', text: 'Built in' }));
        }
        roleList.append(li);
      });
    }

    var loadError = $(root, '[data-people-load-error]');
    function showLoaded(ok, text) {
      root.querySelectorAll('[data-people-loaded]').forEach(function (n) { n.hidden = !ok; });
      loadError.hidden = ok;
      $(root, '[data-people-load-text]').textContent = text || '';
    }

    var loading = null;
    function load() { return (loading = fetchAll()); }

    async function fetchAll() {
      root.setAttribute('aria-busy', 'true');
      try {
        var me = await api('GET', '/auth/me');
        state.me = me.user;
        var data = await api('GET', '/org/users');
        state.people = data.users || [];
        state.roles = data.roles || [];
        fillInviteRoles();
        if (state.me && (state.me.permissions || []).indexOf('users.manage') !== -1) {
          try { rolesState = await api('GET', '/org/roles'); } catch (err) { say(err.message, false); }
        }
        render();
        showLoaded(true);
      } catch (err) {
        // Nothing half-loaded stays on screen to act on.
        showLoaded(false, err.message);
      } finally {
        root.setAttribute('aria-busy', 'false');
      }
    }

    function replacePerson(updated) {
      state.people = state.people.map(function (x) { return x.id === updated.id ? updated : x; });
      render();
    }

    // The day access ends, in New Zealand, as a date field holds it.
    function endDay(p) {
      return p.access_expires_at ? new Date(p.access_expires_at).toLocaleDateString('en-CA', { timeZone: 'Pacific/Auckland' }) : '';
    }

    // Switching someone to Auditor needs an end date; ask for it in a small dialog
    // (window.prompt doesn't work everywhere and can't show a date picker).
    function askExpiry(p, action, day) {
      return new Promise(function (resolve) {
        var dlg = document.querySelector('[data-people-expiry-dialog]');
        var input = dlg.querySelector('input[type="date"]');
        dlg.querySelector('[data-people-expiry-name]').textContent = p.display_name;
        input.value = day || '';
        dlg.querySelector('[data-people-expiry-ok]').textContent = action;
        var finish = function (value) { dlg.close(); resolve(value); };
        dlg.querySelector('[data-people-expiry-ok]').onclick = function () { finish(input.value || null); };
        dlg.querySelector('[data-people-expiry-cancel]').onclick = function () { finish(null); };
        dlg.showModal();
        setTimeout(function () { input.focus(); }, 0);
      });
    }

    async function changeRole(p, sel) {
      var body = { role: sel.value };
      if (roleMark(sel.value)) body.role_mark = roleMark(sel.value);
      if (needsExpiry(sel.value)) {
        var until = await askExpiry(p, 'Make auditor');
        if (!until) { sel.value = p.role; return; }
        body.access_expires_at = until;
      }
      if (!await savePerson(p, body, function (user) { return ' is now ' + roleLabel(user.role) + '.'; })) sel.value = p.role;
    }

    async function changeEndDate(p) {
      var until = await askExpiry(p, 'Save end date', endDay(p));
      if (!until) return;
      // The date field can't show a time. Sending the same day would move an earlier cutoff to the end of that day,
      // and could give back access that has already ended.
      if (until === endDay(p)) return sayEndDate(p);
      await savePerson(p, { role: p.role, access_expires_at: until }, function (user) { return ' has access until ' + formatDate(user.access_expires_at) + '.'; });
    }

    // Nothing was picked, so nothing is sent. Another admin may have moved the date since, so it's read again first.
    async function sayEndDate(p) {
      var now;
      try {
        now = ((await api('GET', '/org/users')).users || []).find(function (x) { return x.id === p.id; });
      } catch (_) { /* said below */ }
      if (!now) { say('Nothing was changed for ' + p.display_name + '. Choose another day to change their end date.', false); return; }
      replacePerson(now);
      if (now.access_expires_at === p.access_expires_at && now.role === p.role) {
        say(p.display_name + "'s end date is still " + formatDate(p.access_expires_at) + '. Choose another day to change it.', true);
      } else {
        var ends = now.access_expires_at ? 'their access ends ' + formatDate(now.access_expires_at) : 'their access has no end date';
        say(p.display_name + ' was changed while you had this open: they are ' + roleLabel(now.role) + ' and ' + ends + '. Nothing was saved.', false);
      }
    }

    // Sends what this page showed with the change, so an old page can't undo what another admin did meanwhile.
    async function savePerson(p, body, words) {
      body.seen = { role: p.role, access_expires_at: p.access_expires_at };
      try {
        var data = await api('PATCH', '/org/users/' + p.id, body);
        replacePerson(data.user);
        say(p.display_name + words(data.user), true);
        return true;
      } catch (err) {
        var now = window.BizeEdits.now(err);
        if (now) {
          // Show the role they have now; giving them another is a new choice. It may be a role made since this page
          // opened, so the people and the roles are fetched together.
          replacePerson(Object.assign({}, p, now));
          try {
            await refreshAfterRoleChange(await api('GET', '/org/roles'));
            say(p.display_name + ': ' + err.message + ' Choose again if you still want to change it.', false);
          } catch (_) {
            say(p.display_name + ': ' + err.message + ' Reload the page before changing it.', false);
          }
          return true; // the row has been drawn again
        }
        say(err.message, false);
        if (chosenRoleChanged(err.body)) {
          // Drawn again with the roles as they are now, so giving this one is a fresh choice.
          try { await refreshAfterRoleChange(await api('GET', '/org/roles')); return true; }
          catch (_) { say(err.message + ' Reload the page first.', false); }
        }
        return false;
      }
    }

    async function deactivate(p) {
      try {
        await api('DELETE', '/org/users/' + p.id);
        await load();
        say(p.status === 'invited' ? 'Invite cancelled for ' + p.email + '.' : p.display_name + " can't sign in any more.", true);
      } catch (err) { say(err.message, false); }
    }

    async function reactivate(p) {
      try {
        var data = await api('PATCH', '/org/users/' + p.id, { is_active: true });
        replacePerson(data.user);
        say(p.display_name + ' can sign in again.', true);
      } catch (err) { say(err.message, false); }
    }

    function showInvite(email, url) {
      form.hidden = true;
      inviteResult.hidden = false;
      $(dialog, '[data-people-invite-email]').textContent = email;
      $(dialog, '[data-people-invite-url]').value = url;
      if (!dialog.open) dialog.showModal();
    }

    async function reissue(p) {
      try {
        var data = await api('POST', '/org/users/' + p.id + '/invite');
        replacePerson(data.user);
        showInvite(p.email, data.invite_url);
      } catch (err) { say(err.message, false); }
    }

    var adding = null;
    function openAdd() {
      fillInviteRoles();
      form.reset();
      form.hidden = false;
      inviteResult.hidden = true;
      formError.hidden = true;
      pickRole();
      adding = window.BizeEdits.open({});
      dialog.showModal();
      setTimeout(function () { $(dialog, '#people-email').focus(); }, 0);
    }

    roleSelect.addEventListener('change', pickRole);
    $(root, '[data-people-add]').addEventListener('click', openAdd);
    $(root, '[data-people-retry]').addEventListener('click', load);
    $(dialog, '[data-people-cancel]').addEventListener('click', function () { dialog.close(); });
    $(dialog, '[data-people-done]').addEventListener('click', function () { dialog.close(); });
    $(dialog, '[data-people-copy]').addEventListener('click', function () {
      var input = $(dialog, '[data-people-invite-url]');
      input.select();
      var btn = this;
      var done = function () { btn.textContent = 'Copied'; setTimeout(function () { btn.textContent = 'Copy'; }, 1500); };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(input.value).then(done, function () { document.execCommand && document.execCommand('copy'); done(); });
      } else { document.execCommand && document.execCommand('copy'); done(); }
    });

    form.addEventListener('submit', async function (e) {
      e.preventDefault();
      formError.hidden = true;
      var fd = new FormData(form);
      var body = {
        email: (fd.get('email') || '').trim(),
        first_name: (fd.get('first_name') || '').trim(),
        last_name: (fd.get('last_name') || '').trim(),
        role: fd.get('role')
      };
      if (pickedMark) body.role_mark = pickedMark;
      if (needsExpiry(body.role)) body.access_expires_at = fd.get('access_expires_at') || '';
      var emailControl = form.elements.email;
      var domain = body.email.split('@')[1] || '';
      if (!emailControl.validity.valid || domain.split('.').length < 2 || domain.split('.').some(function (part) { return !part; })) {
        formProblem('Enter a valid email address.');
        emailControl.focus();
        return;
      }
      if (!body.role) {
        formProblem('Choose a role.');
        roleSelect.focus();
        return;
      }
      var out = await window.BizeEdits.save({
        shown: adding, current: function () { return dialog.open ? adding : null; }, on: root, name: body.email,
        send: function () { return api('POST', '/org/users', body); }
      });
      if (out.saved) {
        state.people.push(out.saved.user);
        render();
        if (out.late) say('Invite created for ' + body.email + '. Press New invite link beside their name to get the link.', true);
        else {
          showInvite(out.saved.user.email, out.saved.invite_url);
          say('Invite created for ' + out.saved.user.email + '.', true);
        }
      } else if (chosenRoleChanged(out.answer)) {
        var shown = adding;
        try { await refreshAfterRoleChange(await api('GET', '/org/roles')); }
        catch (_) { out.error += ' Reload the page first.'; }
        if (out.late || adding !== shown || !dialog.open) return;
        if (roleSelect.value) roleSelect.prepend(el('option', { value: '', text: 'Choose a role' }));
        roleSelect.value = '';
        pickRole();
        formProblem(out.error);
      } else if (!out.late) {
        formProblem(out.error);
      }
    });

    // --- custom roles (plan 0.4c), in one dialog for new and existing ----------------------------
    // Renaming must never touch what a role can do, so only what the person changed is sent (role_edits.py).
    var editing = null;
    var shownText = null;
    var shownAccess = null;

    // People and roles change together: a person's role must always be one the page can show.
    async function refreshAfterRoleChange(data) {
      var users = await api('GET', '/org/users');
      rolesState = data;
      state.people = users.users || [];
      state.roles = users.roles || [];
      fillInviteRoles();
      render();
    }

    function roleShown() { return roleDialog.open ? shownText : null; }

    function roleProblem(text) {
      roleError.textContent = text;
      roleError.hidden = false;
      roleError.scrollIntoView({ block: 'center' });
    }

    // Somebody else changed this role. Its boxes are drawn again from the roles and sites as they are now: a site
    // added since this page opened needs a box, or saving would quietly take it away.
    async function roleChangedElsewhere(role, opened, out) {
      var saveButton = $(roleDialog, '[data-role-submit]');
      try {
        await refreshAfterRoleChange(await api('GET', '/org/roles'));
      } catch (_) {
        if (roleShown() === opened) roleProblem(out.error + ' The role could not be loaded again: reload the page.');
        return;
      }
      if (roleShown() !== opened) return;
      if (out.answer.code === 'role_access_changed') {
        var fresh = rolesState.custom_roles.find(function (c) { return c.id === role.id; });
        if (!fresh) { roleProblem('This role has been deleted.'); return; }
        editing = fresh;
        showAccess(fresh);
      }
      saveButton.disabled = false;
      roleProblem(out.error);
    }

    // Grouped by area in plain words; admin-only permissions are shown, greyed, so it is clear
    // why a custom role can't have them.
    function permissionBoxes(selected) {
      var box = el('fieldset', { className: 'pp-perms' }, [el('legend', { text: 'What it can do' })]);
      var groups = {};
      rolesState.permissions.forEach(function (p) {
        var area = p.key.split('.')[0];
        (groups[area] = groups[area] || []).push(p);
      });
      Object.keys(groups).forEach(function (area) {
        var group = el('div', { className: 'pp-perm-group' }, [el('p', { className: 'pp-perm-area', text: AREAS[area] || area })]);
        groups[area].forEach(function (p) {
          var input = el('input', { type: 'checkbox', value: p.key });
          input.checked = selected.indexOf(p.key) !== -1;
          if (!p.grantable) { input.disabled = true; input.checked = false; }
          group.append(el('label', { className: 'pp-perm' + (p.grantable ? '' : ' pp-perm--admin') }, [
            input, el('span', { text: p.description + (p.grantable ? '' : ' (admins only)') })
          ]));
        });
        box.append(group);
      });
      return box;
    }

    function ticked(box) {
      return Array.prototype.filter.call(box.querySelectorAll('input[type="checkbox"]'), function (i) { return i.checked; })
        .map(function (i) { return i.value; });
    }

    function siteScopeFields(role) {
      var fs = el('fieldset', { className: 'pp-sites' });
      fs.append(el('legend', { text: 'Site access' }));
      var mode = el('select', { 'aria-label': 'Site access', id: 'pp-role-sites' });
      mode.append(el('option', { value: 'all', text: 'All sites' }), el('option', { value: 'selected', text: 'Selected sites' }));
      mode.value = role.site_access_mode || 'all';
      var choices = el('div', { className: 'pp-site-choices' });
      (rolesState.sites || []).forEach(function (site) {
        var input = el('input', { type: 'checkbox', value: site.id });
        input.checked = (role.site_ids || []).indexOf(site.id) !== -1;
        input.disabled = !site.is_active && !input.checked;
        choices.append(el('label', { className: 'pp-perm' }, [input, el('span', { text: site.name + (site.is_active ? '' : ' (inactive)') })]));
      });
      function sync() { choices.hidden = mode.value !== 'selected'; }
      mode.onchange = sync; sync();
      var effect = el('p', { className: 'pp-hint', 'data-site-effect': '', role: 'status' });
      fs.append(mode, choices, effect, el('p', { className: 'pp-hint', text: (rolesState.site_roles_assignable ? '' : 'A selected-sites role can be prepared now but not given to anyone yet. ') + 'No sites ticked means no access.' }));
      fs.scopeValue = function () { return { site_access_mode: mode.value, site_ids: mode.value === 'selected' ? ticked(choices) : [] }; };
      return fs;
    }

    function accessBoxes() {
      return Object.assign({ permissions: ticked($(roleDialog, '[data-custom-role-perms] .pp-perms')) },
        $(roleDialog, '[data-custom-role-sites] fieldset').scopeValue());
    }

    // A role limited to some sites uses only some of what is ticked. Say which before it is saved.
    function sayWhatWorks() {
      var effect = $(roleDialog, '[data-site-effect]');
      if (!effect) return;
      var access = accessBoxes();
      var limited = rolesState.limited_permissions;
      effect.hidden = access.site_access_mode !== 'selected' || !limited;
      if (effect.hidden) { effect.textContent = ''; return; }
      function held(key) { return access.permissions.indexOf(key) !== -1; }
      function named(key) {
        return '“' + rolesState.permissions.find(function (p) { return p.key === key; }).description + '”';
      }
      var usable = access.permissions.filter(function (key) { return limited[key]; });
      var works = usable.filter(function (key) { return limited[key].opens && (!limited[key].needs || held(limited[key].needs)); });
      var said = [works.length
        ? 'At its sites, this role can only: ' + works.map(function (key) { return limited[key].opens; }).join('; ') + '.'
        : 'Nothing ticked above works for a role limited to some sites. Its people could only open their own account.'];
      usable.forEach(function (key) {
        if (limited[key].needs && !held(limited[key].needs)) said.push(named(key) + ' also needs ' + named(limited[key].needs) + '.');
      });
      if (works.length && usable.length < access.permissions.length) said.push('The other ticks are kept but don’t apply until it covers all sites.');
      effect.textContent = said.join(' ');
    }
    roleForm.addEventListener('change', sayWhatWorks);

    function accessKey(access) {
      return JSON.stringify([access.permissions.slice().sort(), access.site_access_mode, access.site_ids.slice().sort()]);
    }

    function showAccess(role) {
      $(roleDialog, '[data-custom-role-perms]').replaceChildren(permissionBoxes(role.permissions));
      $(roleDialog, '[data-custom-role-sites]').replaceChildren(siteScopeFields(role));
      // Compare with the boxes as first drawn: one that can't be ticked is not the person's change.
      shownAccess = accessKey(accessBoxes());
      sayWhatWorks();
    }

    function roleChanges() {
      var body = window.BizeEdits.changes(shownText, { name: roleForm.name.value, description: roleForm.description.value });
      var access = accessBoxes();
      if (accessKey(access) === shownAccess) return body;
      body = body || { seen: {} };
      Object.assign(body, access);
      Object.assign(body.seen, {
        permissions: editing.permissions, site_access_mode: editing.site_access_mode, site_ids: editing.site_ids
      });
      return body;
    }

    function openRole(custom) {
      if (!rolesState) return;
      editing = custom || null;
      shownText = window.BizeEdits.open(custom ? { name: custom.name, description: custom.description } : {});
      $(roleDialog, '[data-role-submit]').disabled = false;
      roleForm.reset();
      roleError.hidden = true;
      $(roleDialog, '[data-role-title]').textContent = custom ? 'Edit ' + custom.name : 'New role';
      $(roleDialog, '[data-role-submit]').textContent = custom ? 'Save role' : 'Create role';
      $(roleDialog, '[data-role-base-field]').hidden = Boolean(custom);
      var del = $(roleDialog, '[data-role-delete]');
      del.hidden = !custom;
      del.dataset.armed = '';
      del.textContent = 'Delete role';
      del.disabled = Boolean(custom && custom.holders > 0);
      del.title = custom && custom.holders > 0 ? 'Give its people another role first' : '';
      var base = $(roleDialog, '[data-custom-role-base]');
      if (!base.options.length) {
        rolesState.built_in.filter(function (b) { return b.can_clone; }).forEach(function (b) { base.append(el('option', { value: b.value, text: b.label })); });
      }
      base.value = custom ? custom.base_role : 'production';
      roleForm.name.value = custom ? custom.name : '';
      roleForm.description.value = custom ? (custom.description || '') : '';
      var slot = $(roleDialog, '[data-custom-role-perms]');
      function reseed() {
        var b = rolesState.built_in.find(function (x) { return x.value === base.value; });
        slot.replaceChildren(permissionBoxes(b ? b.clone_permissions : []));
      }
      base.onchange = reseed;
      if (custom) {
        showAccess(custom);
      } else {
        reseed();
        $(roleDialog, '[data-custom-role-sites]').replaceChildren(siteScopeFields({}));
        sayWhatWorks();
      }
      roleDialog.showModal();
      setTimeout(function () { roleForm.name.focus(); }, 0);
    }

    // The button shows before the roles arrive: keep the click and open the form once they do.
    $(root, '[data-role-new]').addEventListener('click', async function () {
      if (!rolesState) await loading;
      if (root.isConnected && !roleDialog.open) openRole(null);
    });
    $(roleDialog, '[data-role-cancel]').addEventListener('click', function () { roleDialog.close(); });
    async function showSaved(data, words) {
      try { await refreshAfterRoleChange(data); say(words, true); }
      catch (err) { say(words + ' The list could not be refreshed: reload the page.', false); }
    }
    // Deleting asks twice in place, rather than through window.confirm.
    $(roleDialog, '[data-role-delete]').addEventListener('click', async function () {
      var btn = this;
      if (!editing) return;
      if (btn.dataset.armed !== '1') { btn.dataset.armed = '1'; btn.textContent = 'Delete ' + editing.name + '?'; return; }
      var role = editing;
      var out = await window.BizeEdits.save({
        shown: shownText, current: roleShown, on: root, name: role.name,
        send: function () { return api('DELETE', '/org/roles/' + role.id); }
      });
      if (out.saved) {
        if (!out.late) roleDialog.close();
        showSaved(out.saved, role.name + ' deleted.');
      } else if (!out.late) roleProblem(out.error);
    });
    roleForm.addEventListener('submit', async function (e) {
      e.preventDefault();
      roleError.hidden = true;
      var role = editing;
      var opened = shownText;
      var saveButton = $(roleDialog, '[data-role-submit]');
      var body = role ? roleChanges()
        : Object.assign({ name: roleForm.name.value, description: roleForm.description.value, base_role: roleForm.base_role.value }, accessBoxes());
      if (!body) { roleDialog.close(); return; }
      saveButton.disabled = true;
      var name = body.name || (role && role.name);
      var out = await window.BizeEdits.save({
        shown: opened, current: roleShown, on: root, name: role ? role.name : name, leave: 'press Cancel',
        send: function () { return role ? api('PATCH', '/org/roles/' + role.id, body) : api('POST', '/org/roles', body); }
      });
      if (out.saved) {
        if (!out.late) roleDialog.close();
        showSaved(out.saved, role ? name + ' saved.' + (!body.permissions ? '' : body.site_access_mode === 'selected' ? ' Everyone with it is limited to its sites.' : ' Everyone with it has the new permissions.') : name + ' created.');
      } else if (role && (out.now || (out.answer && out.answer.code === 'role_access_changed'))) {
        roleChangedElsewhere(role, opened, out);
      } else if (!out.late) {
        saveButton.disabled = false;
        roleProblem(out.error);
      }
    });

    function setView(view) {
      root.dataset.ppView = view;
      root.querySelectorAll('[data-pp-view]').forEach(function (a) {
        if (a.dataset.ppView === view) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
      });
    }
    root.querySelectorAll('[data-pp-view]').forEach(function (a) {
      a.addEventListener('click', function (event) { event.preventDefault(); setView(a.dataset.ppView); history.replaceState(null, '', '#' + a.dataset.ppView); });
    });
    setView(window.location.hash === '#roles' ? 'roles' : 'people');

    load();
  }

  // Runs at first load and after every boosted swap that brings the page in (page-init.js).
  bize.onPage('[data-people-root]', init);
})();
