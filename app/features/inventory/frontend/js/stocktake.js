// Stocktake (plan 2.6): stock position, count, and a reason for every difference. The
// server does the stock movements and validation; this page collects counts and reasons.
(function () {
  'use strict';

  var REASONS = {
    found_elsewhere: 'Found elsewhere (rep, event, other store)',
    removed_unrecorded: 'Removed but not recorded (tasting, samples, gift, missed sale)',
    broken: 'Broken, damaged or faulty',
    investigating: 'Still looking (hold open 14 days)',
    unexplained_loss: "Can't explain (confirmed loss)",
    returned: 'Came back from a rep or event',
    removal_not_happened: "A recorded removal didn't happen",
    under_recorded: 'Production was under-recorded',
    unexplained_gain: "Can't explain (adjustment)"
  };
  var SHORT = ['found_elsewhere', 'removed_unrecorded', 'broken', 'investigating', 'unexplained_loss'];
  var OVER = ['returned', 'removal_not_happened', 'under_recorded', 'unexplained_gain'];
  var NEEDS_PLACE = { found_elsewhere: true, returned: true };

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
    if (!resp.ok) {
      var failed = new Error(data.error || ('Request failed (' + resp.status + ')'));
      failed.wastage = data.wastage;
      throw failed;
    }
    return data;
  }

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') node.textContent = attrs[k];
      else if (k === 'className') node.className = attrs[k];
      else node.setAttribute(k, attrs[k]);
    });
    (children || []).forEach(function (c) { if (c) node.append(typeof c === 'string' ? document.createTextNode(c) : c); });
    return node;
  }

  function fmtDate(iso) {
    if (!iso) return '';
    var d = new Date(iso + 'T00:00:00');
    return d.toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' });
  }

  function signed(v) { return (v && v.charAt(0) !== '-' && v !== '0' ? '+' : '') + v; }

  function daysFrom(iso) {
    var today = new Date(); today.setHours(0, 0, 0, 0);
    return Math.round((new Date(iso + 'T00:00:00') - today) / 86400000);
  }

  function plural(n, one, many) { return n + ' ' + (n === 1 ? one : many); }

  // "6 L short", "2 units over": a difference in words, never just a signed number.
  function differenceWords(variance, unit) {
    var short = variance.charAt(0) === '-';
    return variance.replace('-', '') + ' ' + unit + (short ? ' short' : ' over');
  }

  function init(root) {
    if (!root || root.dataset.stBound === '1') return;
    root.dataset.stBound = '1';
    var $ = function (sel) { return root.querySelector(sel); };
    var canAdjust = root.dataset.canAdjust === '1';
    var canManage = root.dataset.canManage === '1';
    // Limited to some sites: no reconciliation, as it compares with what the whole business has declared.
    var limited = root.dataset.limited === '1';
    // They move stock inside one site, so a rep, an event or another store isn't what these mean for them.
    var reasonText = limited ? Object.assign({}, REASONS, { found_elsewhere: 'Found elsewhere at this site', returned: 'Came back from elsewhere at this site' }) : REASONS;
    var current = null;
    var counting = null;
    var openCounts = [];
    // Which site to count; no control, and no site sent, while multiple sites are off.
    var sitePick = window.BizeSite.mount($('[data-st-site]'), { label: 'Count at', onChange: offerCount });
    var labels = {};
    var filter = 'all';

    function setFigure(name, value, note) {
      $('[data-st-figure="' + name + '"]').textContent = value;
      var n = $('[data-st-figure-note="' + name + '"]');
      if (n) n.textContent = note || '';
    }

    function applyLabels(next) {
      labels = next || {};
      var visit = $('[data-st-start="customs_visit"]');
      visit.textContent = labels.authority ? labels.authority + ' is here' : 'Inspector is here';
      $('[data-st-position-hint]').textContent = 'Finished goods and work in progress by place and batch' +
        (labels.measure_long ? ', with ' + labels.measure_long + '.' + (limited ? '' : ' The download adds your ' + labels.declared_long + '.') : '.');
    }

    function say(text, ok) {
      var m = $('[data-st-message]');
      m.textContent = text;
      m.className = 'st-message ' + (ok ? 'st-message--ok' : 'st-message--error');
      m.hidden = !text;
    }
    function fail(err) { console.error(err); say(err.message || String(err), false); }

    function showHome(show) {
      root.querySelectorAll('[data-st-home]').forEach(function (n) { n.hidden = !show; });
      $('[data-st-count-view]').hidden = show;
      $('[data-st-recon-view]').hidden = show || limited;
    }

    // " at Bond store", or nothing when there is only one place to be.
    function atSite(name) { return name ? ' at ' + name : ''; }

    // --- home -----------------------------------------------------------------------------
    // The open count at the chosen site is the thing to get back to. Another site's count doesn't
    // stop this one: each site is counted on its own.
    function offerCount() {
      var site = sitePick.value();
      counting = openCounts.find(function (st) { return !site || !st.site_id || st.site_id === site; }) || null;
      $('[data-st-continue]').hidden = !counting;
      // A second scheduled count while one is open would count the same stock twice; finish
      // the open one first. An inspector's visit can still start its own count.
      $('[data-st-start="scheduled"]').hidden = Boolean(counting);
      $('[data-st-start="scheduled"]').classList.add('workspace-button--primary', 'st-primary');
    }

    function renderSchedule(s, every) {
      var sites = s.sites || [];
      var several = sites.length > 1;
      var text = 'Count every ' + every + (several ? ' at each site.' : '. ');
      if (!several) {
        text += s.last_completed_on ? 'Last finished ' + fmtDate(s.last_completed_on) + '. ' : 'No stocktake finished yet. ';
        if (s.next_due) text += (s.overdue ? 'Overdue since ' : 'Next due ') + fmtDate(s.next_due) + '.';
      }
      $('[data-st-schedule-text]').textContent = text;
      var rows = $('[data-st-schedule-sites]');
      rows.hidden = !several;
      rows.replaceChildren();
      if (!several) return;
      sites.forEach(function (site) {
        rows.append(el('li', { className: 'st-row-item' }, [
          el('div', { className: 'st-row-item__main' }, [el('strong', { text: site.site }),
            el('span', { className: 'st-row-item__meta', text: site.last_completed_on ? 'Last finished ' + fmtDate(site.last_completed_on) : 'Not counted yet' })]),
          el('span', { className: 'st-chip' + (site.overdue ? ' st-chip--bad' : ''), text: site.next_due ? (site.overdue ? 'Overdue since ' : 'Due ') + fmtDate(site.next_due) : 'No date yet' })]));
      });
    }

    async function loadHome() {
      showHome(true);
      var loaded = await Promise.all([api('GET', '/api/core/stocktakes'), sitePick.ready]);
      var list = loaded[0];
      applyLabels(list.labels);
      var s = list.schedule;
      var every = { monthly: 'month', quarterly: 'quarter', six_monthly: 'six months', annual: 'year' }[s.frequency];
      renderSchedule(s, every);
      $('[data-st-frequency]').value = s.frequency;
      if (s.bulk_tolerance_percent !== undefined) $('[data-st-tolerance]').value = s.bulk_tolerance_percent;
      $('[data-st-schedule-form]').hidden = !canManage;
      $('[data-st-start-actions]').hidden = !canAdjust;

      openCounts = list.stocktakes.filter(function (st) { return st.status !== 'done'; });
      offerCount();

      var due = s.next_due ? daysFrom(s.next_due) : null;
      var dueTile = $('[data-st-tile="due"]');
      setFigure('due', due === null ? 'Not set' : due < 0 ? plural(-due, 'day', 'days') + ' late' : due === 0 ? 'Today' : 'In ' + plural(due, 'day', 'days'),
        s.next_due ? fmtDate(s.next_due) + ((s.sites || []).length > 1 ? ' · ' + s.site : '') + ' · every ' + every : 'Finish a first stocktake to start the clock');
      dueTile.dataset.state = s.overdue ? 'bad' : due !== null && due <= 14 ? 'warn' : '';
      var open = openCounts[0];
      setFigure('counting', !open ? 'None' : openCounts.length > 1 ? openCounts.length + ' counts' : fmtDate(open.counted_on),
        !open ? 'No count open' : openCounts.length > 1 ? openCounts.map(function (st) { return st.site || fmtDate(st.counted_on); }).filter(function (name, i, all) { return all.indexOf(name) === i; }).join(', ')
          : (open.kind === 'customs_visit' ? (labels.authority || 'Inspector') + ' visit' : 'Stocktake') + atSite(open.site) + ' in progress');
      $('[data-st-tile="counting"]').dataset.state = open ? 'warn' : '';
      var overdueVariances = list.open_variances.filter(function (v) { return v.overdue; }).length;
      setFigure('differences', String(list.open_variances.length),
        list.open_variances.length ? (overdueVariances ? overdueVariances + ' overdue' : 'to resolve or investigate') : 'Every count explained');
      $('[data-st-tile="differences"]').dataset.state = overdueVariances ? 'bad' : list.open_variances.length ? 'warn' : '';

      var variances = $('[data-st-variances]');
      variances.replaceChildren();
      list.open_variances.forEach(function (v) {
        var money = v.measure ? v.measure + ' ' + labels.measure + (v.cost ? ', $' + v.cost + ' ' + labels.cost : '') : '';
        var a = el('a', { href: '?id=' + v.stocktake_id, text: v.product + (v.batch ? ' · ' + v.batch : '') });
        a.addEventListener('click', function (e) { e.preventDefault(); openStocktake(v.stocktake_id).catch(fail); });
        var state = v.overdue ? el('span', { className: 'st-chip st-chip--bad', text: 'Overdue' })
          : v.status === 'investigating' ? el('span', { className: 'st-chip st-chip--warn', text: 'Investigating until ' + fmtDate(v.investigate_until) })
            : el('span', { className: 'st-chip st-chip--bad', text: 'Not resolved' });
        variances.append(el('li', { className: 'st-row-item' }, [
          el('div', { className: 'st-row-item__main' }, [a, el('span', { className: 'st-row-item__meta', text: (v.site ? v.site + ' · ' : '') + differenceWords(v.variance, v.unit) + (money ? ' · ' + money : '') })]),
          state]));
      });
      $('[data-st-variances-wrap]').hidden = !list.open_variances.length;
      $('[data-st-variance-count]').textContent = list.open_variances.length ? plural(list.open_variances.length, 'difference', 'differences') : '';

      var historyList = $('[data-st-history]');
      historyList.replaceChildren();
      list.stocktakes.forEach(function (st) {
        var a = el('a', { href: '?id=' + st.id, text: fmtDate(st.counted_on) });
        a.addEventListener('click', function (e) { e.preventDefault(); openStocktake(st.id).catch(fail); });
        historyList.append(el('li', { className: 'st-row-item' }, [
          el('div', { className: 'st-row-item__main' }, [a, el('span', { className: 'st-row-item__meta', text: (st.kind === 'customs_visit' ? (labels.authority || 'Inspector') + ' visit' : 'Scheduled count') + (st.site ? ' · ' + st.site : '') })]),
          el('span', { className: 'st-chip' + (st.status === 'done' ? ' st-chip--ok' : ' st-chip--warn'), text: st.status === 'done' ? 'Finished' : 'In progress' })]));
      });
      $('[data-st-history-wrap]').hidden = !list.stocktakes.length;

      loadPosition().catch(fail);
    }

    async function loadPosition() {
      var pos = await api('GET', '/api/core/stock-position');
      var wrap = $('[data-st-position]');
      wrap.replaceChildren();
      var places = pos.places.filter(function (place) { return !place.system_place; });
      var lots = places.reduce(function (total, place) { return total + place.lots.length; }, 0);
      setFigure('lines', String(lots), lots ? plural(lots, 'line', 'lines') .replace(/^\d+ /, '') + ' in ' + plural(places.length, 'place', 'places') : 'Nothing finished or in progress');
      if (!places.length) { wrap.append(el('p', { className: 'st-hint', text: 'No finished goods or work in progress on hand.' })); return; }
      // A batch column of dashes says nothing; show it only when some lot has a batch.
      var hasBatch = places.some(function (place) { return place.lots.some(function (lot) { return lot.batch; }); });
      places.forEach(function (place) {
        var area = labels.controlled_area || 'controlled area';
        wrap.append(el('h3', { className: 'st-place-title', text: place.name + (place.inside_licensed_area ? '' : ' (outside the ' + area + ')') +
          (labels.measure ? ' · ' + place.total_measure + ' ' + labels.measure : '') }));
        var body = el('tbody');
        place.lots.forEach(function (lot) {
          body.append(el('tr', {}, [
            el('td', { text: lot.name }),
            hasBatch ? el('td', { className: 'st-stock-meta', text: lot.batch || '—' }) : null,
            el('td', { className: 'st-stock-meta', text: lot.stage }),
            el('td', { className: 'st-num st-stock-quantity', text: lot.quantity + ' ' + lot.unit }),
            labels.measure ? el('td', { className: 'st-stock-meta', text: lot.detail || '—' }) : null,
            labels.measure ? el('td', { className: 'st-num st-stock-measure', 'data-unit': lot.measure ? labels.measure : '', text: lot.measure || '—' }) : null
          ]));
        });
        wrap.append(el('div', { className: 'st-table-wrap' }, [el('table', { className: 'st-table' }, [
          el('thead', {}, [el('tr', {}, [el('th', { text: 'Product' }), hasBatch ? el('th', { text: 'Batch' }) : null, el('th', { text: 'Stage' }),
            el('th', { className: 'st-num', text: 'Quantity' }),
            labels.measure ? el('th', { text: 'Detail' }) : null,
            labels.measure ? el('th', { className: 'st-num', text: labels.measure }) : null])]),
          body])]));
      });
    }

    // --- counting -------------------------------------------------------------------------
    async function openStocktake(id) {
      say('');
      current = await api('GET', '/api/core/stocktakes/' + encodeURIComponent(id));
      applyLabels(current.labels);
      history.replaceState(null, '', '?id=' + encodeURIComponent(id));
      showHome(false);
      renderCount();
      loadRecon().catch(fail);
    }

    function lineSummary(sum) {
      var parts = [sum.lines + ' lines'];
      if (sum.not_counted) parts.push(sum.not_counted + ' to count');
      if (sum.to_resolve) parts.push(sum.to_resolve + ' to resolve');
      if (sum.investigating) parts.push(sum.investigating + ' under investigation');
      if (sum.raise_with_customs) parts.push(sum.raise_with_customs + ' to raise with ' + (labels.authority || 'the regulator'));
      return parts.join(' · ');
    }

    function renderCount() {
      var st = current;
      $('[data-st-count-title]').textContent = (st.kind === 'customs_visit' ? (labels.authority || 'Inspector') + ' visit count' : 'Stocktake') + atSite(st.site) + ', ' + fmtDate(st.counted_on);
      $('[data-st-count-summary]').textContent = lineSummary(st.summary) + (st.status === 'done' ? ' · Finished' : '');
      var wrap = $('[data-st-lines]');
      wrap.replaceChildren();
      var lastPlace;  // by id (null is the main area): two places can share a name
      st.lines.forEach(function (line) {
        if (line.place_id !== lastPlace) {
          wrap.append(el('div', { className: 'st-place', text: line.place + (line.inside_licensed_area ? '' : ' (outside)') }));
          lastPlace = line.place_id;
        }
        wrap.append(renderLine(line));
      });
      var counted = st.lines.filter(function (line) { return line.counted !== null; }).length;
      $('[data-st-progress-bar]').style.width = (st.lines.length ? Math.round(100 * counted / st.lines.length) : 0) + '%';
      var finished = st.status === 'done';
      $('[data-st-complete-wrap]').hidden = finished || !canAdjust || st.summary.not_counted > 0 || st.summary.to_resolve > 0;
      applyFind();
    }

    function toResolve(line) { return line.status === 'open' && line.counted !== null && line.variance !== '0'; }

    function statusChip(line) {
      if (line.counted === null) return el('span', { className: 'st-chip', text: 'Not counted' });
      if (line.status === 'matched') return el('span', { className: 'st-chip st-chip--ok', text: 'Matches' });
      if (line.status === 'resolved') return el('span', { className: 'st-chip st-chip--ok', text: 'Resolved' });
      if (line.status === 'investigating') return el('span', { className: 'st-chip st-chip--warn', text: 'Investigating until ' + fmtDate(line.investigate_until) });
      return el('span', { className: 'st-chip st-chip--bad', text: 'Difference to resolve' });
    }

    function renderLine(line) {
      var box = el('div', { className: 'st-line' + (toResolve(line) ? ' st-line--open' : ''), 'data-line-id': line.id,
        'data-state': line.counted === null ? 'count' : toResolve(line) ? 'resolve' : 'done',
        'data-find': (line.name + ' ' + (line.batch || '')).toLowerCase() });
      var variance = '';
      if (line.variance !== null && line.variance !== '0') {
        variance = ' · difference ' + signed(line.variance) + ' ' + line.unit;
        if (line.variance_measure) variance += ' (' + signed(line.variance_measure) + ' ' + labels.measure +
          (line.variance_cost ? ', $' + line.variance_cost.replace('-', '') + ' ' + labels.cost : '') + ')';
      }
      box.append(el('div', {}, [
        el('div', { className: 'st-line-name', text: line.name + (line.batch ? ' · ' + line.batch : '') }),
        el('div', { className: 'st-line-meta' }, ['Expected ' + line.expected + ' ' + line.unit + variance + ' ', statusChip(line)])
      ]));
      // A finished count's difference can be counted again until it's settled (can_count in stocktake.py).
      var editable = canAdjust && line.status !== 'resolved' &&
        (current.status !== 'done' || line.status === 'investigating' || toResolve(line));
      if (editable) {
        var input = el('input', { type: 'number', min: '0', step: line.whole_units ? '1' : 'any', inputmode: line.whole_units ? 'numeric' : 'decimal',
          'aria-label': 'Counted ' + line.name + (line.batch ? ' ' + line.batch : ''), value: line.counted === null ? '' : line.counted });
        var save = el('button', { type: 'button', className: 'workspace-button', text: line.counted === null ? 'Save' : 'Recount' });
        async function submit() {
          if (input.value === '') return;
          save.disabled = true;
          try {
            current = await api('PUT', '/api/core/stocktakes/' + current.id + '/lines/' + line.id, { counted: input.value });
            renderCount();
            loadRecon().catch(fail);
            var next = root.querySelector('.st-line[data-line-id="' + line.id + '"]');
            var after = next && next.nextElementSibling;
            while (after && !after.querySelector('input[type="number"]')) after = after.nextElementSibling;
            if (after) after.querySelector('input[type="number"]').focus();
            say('');
          } catch (err) { fail(err); save.disabled = false; }
        }
        save.addEventListener('click', submit);
        input.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); submit(); } });
        box.append(el('div', { className: 'st-count' }, [input, save]));
      } else {
        box.append(el('div', { className: 'st-count', text: line.counted === null ? '' : 'Counted ' + line.counted }));
      }
      if (line.resolutions.length) {
        var ul = el('ul', { className: 'st-done-list' });
        line.resolutions.forEach(function (r) {
          var bits = [r.quantity + ' ' + line.unit + ': ' + (reasonText[r.reason] || r.reason)];
          if (r.place) bits.push(r.place);
          if (r.dutiable) bits.push('dutiable removal');
          if (r.raise_with_customs) bits.push(r.reason === 'broken' ? 'claim remission' : 'raise with ' + (labels.authority || 'the regulator'));
          if (r.note) bits.push(r.note);
          (r.separate_wastage || []).forEach(function (w) { bits.push('separate from the wastage of ' + wastageText(w)); });
          ul.append(el('li', { text: bits.join(' · ') }));
        });
        box.append(el('div', { className: 'st-resolve' }, [ul]));
      }
      if (toResolve(line) && canAdjust) box.append(renderResolve(line));
      return box;
    }

    // Someone limited to some sites is offered the places this line's stock can move to (line.place_ids).
    function placesFor(line) {
      return current.places.filter(function (p) {
        return line.place_ids ? line.place_ids.indexOf(p.id) !== -1 : p.id !== line.place_id;
      });
    }

    function reasonOrder(line) {
      var short = line.variance.charAt(0) === '-';
      var list = (short ? SHORT : OVER).slice();
      // Someone at every site is offered these reasons whenever the count has a named place at all.
      var hasPlaces = (line.place_ids ? placesFor(line) : current.places).length > 0;
      if (!hasPlaces) list = list.filter(function (r) { return !NEEDS_PLACE[r]; });
      if (!short && !hasPlaces) list.unshift(list.splice(list.indexOf('under_recorded'), 1)[0]);
      return list;
    }

    function wastageText(w) {
      var when = new Date(w.recorded_at).toLocaleString('en-NZ', { day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit' });
      return w.quantity + ' ' + w.unit + ' on ' + when + (w.recorded_by ? ' by ' + w.recorded_by : '') + (w.reason ? ' (' + w.reason + ')' : '');
    }

    function renderResolve(line) {
      var wrap = el('div', { className: 'st-resolve' });
      var total = line.variance.replace('-', '');
      wrap.append(el('div', { className: 'st-line-meta', text: 'Explain the ' + total + ' ' + line.unit + (line.variance.charAt(0) === '-' ? ' short' : ' over') +
        '. Split it across reasons if you need to.' }));
      var partsBox = el('div');
      wrap.append(partsBox);
      var order = reasonOrder(line);
      function addPart(qty) {
        var reason = el('select', { 'aria-label': 'Reason' }, order.map(function (r) { return el('option', { value: r, text: reasonText[r] }); }));
        var quantity = el('input', { type: 'number', min: '0', step: line.whole_units ? '1' : 'any', value: qty || '', 'aria-label': 'Quantity' });
        var place = el('select', { 'aria-label': 'Place' }, [el('option', { value: '', text: 'Where?' })].concat(placesFor(line)
          .map(function (p) { return el('option', { value: p.id, text: p.picker_label }); })));
        var when = el('input', { type: 'date', 'aria-label': 'Date it happened', max: window.localIsoDate() });
        var note = el('input', { type: 'text', maxlength: '500', placeholder: 'Note', 'aria-label': 'Note' });
        var remove = el('button', { type: 'button', className: 'st-remove', 'aria-label': 'Remove this reason', text: '×' });
        var row = el('div', { className: 'st-part' }, [
          el('label', { className: 'st-field' }, ['Reason', reason]),
          el('label', { className: 'st-field' }, ['Qty', quantity]),
          el('label', { className: 'st-field' }, ['Place', place]),
          el('label', { className: 'st-field' }, ['Date', when]),
          el('label', { className: 'st-field' }, ['Note', note]),
          remove]);
        function syncPlace() { place.parentNode.hidden = !NEEDS_PLACE[reason.value]; }
        reason.addEventListener('change', syncPlace);
        remove.addEventListener('click', function () { if (partsBox.children.length > 1) row.remove(); });
        syncPlace();
        row._value = function () {
          var v = { reason: reason.value, quantity: quantity.value, note: note.value };
          if (NEEDS_PLACE[reason.value]) v.location_id = place.value;
          if (when.value) v.occurred_on = when.value;
          return v;
        };
        partsBox.append(row);
      }
      addPart(total);
      var more = el('button', { type: 'button', className: 'st-link-btn', text: 'Split across another reason' });
      more.addEventListener('click', function () { addPart(''); });
      var go = el('button', { type: 'button', className: 'workspace-button workspace-button--primary st-primary', text: 'Resolve' });
      // Beside the button: on a long count the message at the top of the page is off screen.
      var problem = el('div', { className: 'st-message st-message--error', role: 'alert', hidden: true });
      // Wastage recorded after the count may be this same shortage. Only the person counting can say.
      var ask = el('div', { className: 'st-ask', role: 'group', tabindex: '-1', 'aria-label': 'Wastage recorded since you counted', hidden: true });
      function askAbout(wastage) {
        var same = el('button', { type: 'button', className: 'workspace-button', text: 'Yes, count again' });
        var separate = el('button', { type: 'button', className: 'workspace-button', text: 'No, a separate loss' });
        same.addEventListener('click', function () {
          ask.hidden = true;
          actions.hidden = false;
          problem.textContent = 'Count it again, so the wastage isn\'t taken off twice.';
          problem.hidden = false;
          wrap.parentNode.querySelector('.st-count input').focus();
        });
        separate.addEventListener('click', function () {
          same.disabled = separate.disabled = true;
          resolve(wastage.map(function (w) { return w.id; }));
        });
        ask.replaceChildren(
          el('p', { text: 'Wastage was recorded after you counted this:' }),
          el('ul', {}, wastage.map(function (w) { return el('li', { text: wastageText(w) }); })),
          el('p', { className: 'st-ask__question', text: 'Is it part of the ' + total + ' ' + line.unit + ' short?' }),
          el('div', { className: 'st-row' }, [same, separate]));
        ask.hidden = false;
        actions.hidden = true;
        ask.focus();
      }
      async function resolve(differentWastage) {
        go.disabled = true;
        problem.hidden = true;
        try {
          var reasons = Array.prototype.map.call(partsBox.children, function (r) { return r._value(); });
          current = await api('POST', '/api/core/stocktakes/' + current.id + '/lines/' + line.id + '/resolve',
            { reasons: reasons, different_wastage_ids: differentWastage, count_ref: line.count_ref });
          renderCount();
          loadRecon().catch(fail);
          say('Recorded.', true);
        } catch (err) {
          go.disabled = false;
          if (err.wastage) { askAbout(err.wastage); return; }
          console.error(err);
          ask.hidden = true;
          actions.hidden = false;
          problem.textContent = err.message || String(err);
          problem.hidden = false;
        }
      }
      go.addEventListener('click', function () { resolve([]); });
      var actions = el('div', { className: 'st-row' }, [more, go]);
      wrap.append(problem, ask, actions);
      return wrap;
    }

    function applyFind() {
      var q = ($('[data-st-find]').value || '').trim().toLowerCase();
      var shown = 0;
      root.querySelectorAll('.st-line').forEach(function (n) {
        n.hidden = Boolean((q && n.dataset.find.indexOf(q) === -1) || (filter !== 'all' && n.dataset.state !== filter));
        if (!n.hidden) shown += 1;
      });
      // A place heading with nothing under it is noise.
      root.querySelectorAll('.st-place').forEach(function (heading) {
        var next = heading.nextElementSibling;
        var any = false;
        while (next && !next.classList.contains('st-place')) { if (!next.hidden) any = true; next = next.nextElementSibling; }
        heading.hidden = !any;
      });
      $('[data-st-filter-empty]').hidden = shown > 0;
    }
    root.querySelectorAll('[data-st-filter]').forEach(function (button) {
      button.addEventListener('click', function () {
        filter = button.dataset.stFilter;
        root.querySelectorAll('[data-st-filter]').forEach(function (b) { b.setAttribute('aria-pressed', String(b === button)); });
        applyFind();
      });
    });

    async function loadRecon() {
      if (limited) return;
      var rec = await api('GET', '/api/core/stocktakes/' + current.id + '/reconciliation');
      var perSite = Boolean(rec.site_id);
      $('[data-st-recon-sent]').hidden = !perSite;
      $('[data-st-recon-hint]').textContent = (rec.since ? 'Since the stocktake on ' + fmtDate(rec.since) : 'Since tracking began') +
        '. Opening + produced and in − removed − ' + (perSite ? 'sent to other sites − ' : '') + 'losses = expected.' + (rec.labels.flows ? ' ' + rec.labels.flows + '.' : '');
      $('[data-st-recon-declared]').textContent = rec.labels.declared || '';
      $('[data-st-recon-declared]').hidden = !rec.labels.declared;
      var body = $('[data-st-recon-rows]');
      body.replaceChildren();
      rec.products.forEach(function (p) {
        if (p.declared_only) {
          body.append(el('tr', {}, [
            el('td', { className: 'st-recon-product', text: p.product + (p.unmatched_output ? ' · output unknown' : '') }),
            el('td', { className: 'st-recon-spacer', colspan: perSite ? '9' : '8' }),
            el('td', { className: 'st-num', 'data-label': rec.labels.declared, text: p.declared }),
          ]));
          return;
        }
        var diff = p.variance === null ? 'counting' : signed(p.variance);
        // data-label lets a phone show each row as a labelled card instead of ten squeezed columns.
        body.append(el('tr', {}, [el('td', { className: 'st-recon-product', text: p.product }),
          el('td', { className: 'st-num', 'data-label': 'Opening', text: p.opening === null ? '—' : p.opening }),
          el('td', { className: 'st-num', 'data-label': 'Produced and in', text: p.produced_and_in === null ? '—' : p.produced_and_in }),
          el('td', { className: 'st-num', 'data-label': 'Removed', text: p.removed }), perSite ? el('td', { className: 'st-num', 'data-label': 'Sent to other sites', text: p.sent_to_sites }) : null, el('td', { className: 'st-num', 'data-label': 'Losses', text: p.losses }),
          el('td', { className: 'st-num', 'data-label': 'Expected', text: p.expected + ' ' + p.unit }),
          el('td', { className: 'st-num', 'data-label': 'Counted', text: p.counted === null ? '—' : p.counted }),
          el('td', { className: 'st-num', 'data-label': 'Difference', text: diff }),
          el('td', { className: 'st-num', 'data-label': 'Explained', text: p.variance === null || p.variance === '0' ? '—' : signed(p.explained) }),
          rec.labels.declared ? el('td', { className: 'st-num', 'data-label': rec.labels.declared, text: p.declared || '—' }) : null]));
      });
    }

    // --- actions --------------------------------------------------------------------------
    root.querySelectorAll('[data-st-start]').forEach(function (b) {
      b.addEventListener('click', async function () {
        b.disabled = true;
        try {
          var st = await api('POST', '/api/core/stocktakes', window.BizeSite.into({ kind: b.dataset.stStart }, sitePick));
          await openStocktake(st.id);
        } catch (err) { fail(err); } finally { b.disabled = false; }
      });
    });
    $('[data-st-save-schedule]').addEventListener('click', async function () {
      try {
        var body = { frequency: $('[data-st-frequency]').value };
        if ($('[data-st-tolerance]').value !== '') body.bulk_tolerance_percent = $('[data-st-tolerance]').value;
        await api('PUT', '/api/core/stocktake-settings', body);
        say('Schedule saved.', true);
        loadHome().catch(fail);
      } catch (err) { fail(err); }
    });
    $('[data-st-back]').addEventListener('click', function () {
      current = null;
      history.replaceState(null, '', location.pathname);
      say('');
      loadHome().catch(fail);
    });
    $('[data-st-find]').addEventListener('input', applyFind);
    $('[data-st-find]').addEventListener('keydown', function (e) {
      if (e.key !== 'Enter') return;
      e.preventDefault();
      var hit = Array.prototype.find.call(root.querySelectorAll('.st-line'), function (n) { return !n.hidden; });
      var input = hit && hit.querySelector('input[type="number"]');
      if (input) input.focus();
    });
    $('[data-st-complete]').addEventListener('click', async function () {
      try {
        current = await api('POST', '/api/core/stocktakes/' + current.id + '/complete');
        renderCount();
        say('Stocktake finished.', true);
      } catch (err) { fail(err); }
    });

    $('[data-st-continue]').addEventListener('click', function () { if (counting) openStocktake(counting.id).catch(fail); });

    var id = new URLSearchParams(location.search).get('id');
    (id ? openStocktake(id) : loadHome()).catch(fail);
  }

  // Runs at first load and after every boosted swap that brings the page in (page-init.js).
  bize.onPage('[data-stocktake-root]', init);
})();
