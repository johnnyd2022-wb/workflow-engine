(function () {
    'use strict';

    var ROOT_SELECTOR = '[data-dashboard-root]';

    function byData(root, selector) {
        return root.querySelector(selector);
    }

    function setText(root, selector, value) {
        var node = byData(root, selector);
        if (!node) return;
        node.textContent = value == null ? '' : String(value);
    }

    function formatPct(value) {
        if (value == null || Number.isNaN(Number(value))) return 'n/a';
        var n = Number(value);
        return (n > 0 ? '+' : '') + n.toFixed(1) + '%';
    }

    function formatCurrency(value) {
        var safe = Number(value || 0);
        return new Intl.NumberFormat('en-US', {
            style: 'currency',
            currency: 'USD',
            maximumFractionDigits: 0,
        }).format(safe);
    }

    function formatCurrencyVariance(value) {
        if (value == null || Number.isNaN(Number(value))) return 'n/a';
        var n = Number(value);
        var amount = formatCurrency(Math.abs(n));
        if (n > 0) return '+' + amount;
        if (n < 0) return '-' + amount;
        return amount;
    }

    function formatGoalPct(value) {
        if (value == null || Number.isNaN(Number(value))) return 'n/a';
        return Number(value).toFixed(1) + '%';
    }

    function severityLabel(level) {
        var normalized = String(level || '').toLowerCase();
        if (!normalized) return 'Action';
        return normalized.charAt(0).toUpperCase() + normalized.slice(1);
    }

    function escapeHtml(value) {
        return String(value || '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function formatDateTime(raw) {
        if (!raw) return 'Unknown time';
        var d = new Date(raw);
        if (Number.isNaN(d.getTime())) return raw;
        var time = d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
        var now = new Date();
        if (d.toDateString() === now.toDateString()) return time;
        return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short' }) + ', ' + time;
    }

    function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text != null) node.textContent = text;
        return node;
    }

    var SEVERITY_ORDER = { critical: 0, high: 1, warning: 2, medium: 2, low: 3, informational: 4 };

    // Use the same ranked queue for the headline and the list. Never infer
    // the size of the whole queue from the server’s capped list.
    function actionUrl(item) {
        const href = item.href;
        return typeof href === 'string' && /^\/[a-z]/i.test(href) &&
            new URL(href, location.origin).origin === location.origin ? href : '/core/notifications';
    }

    const tasksByKey = {
        expired_raw: ['Expired raw materials in stock', 'Check stock', 'stock'],
        untracked_items: ['Stock to reconcile', 'Check stock', 'stock'],
        output_expired: ['Expired products', 'Review findings', 'stock'],
        output_not_ready: ['Products waiting for their ready date', 'Review findings', 'clock'],
        overdue_tasks: ['Overdue customer tasks', 'Review tasks', 'tasks'],
        tasks_due_today: ['Customer tasks due today', 'Review tasks', 'tasks'],
        stalled_batches: ['Batches idle for over 48 hours', 'Check batches', 'clock'],
        compliant_evidence: ['Evidence to review', 'Review evidence', 'tasks'],
    };

    function actionCopy(item) {
        return Object.hasOwn(tasksByKey, item.key) ? tasksByKey[item.key] :
            [item.label || 'Action item', 'View details', 'alert'];
    }

    function showNext(root, first, work, active) {
        const link = byData(root, '[data-next-action]');
        const board = byData(root, '.dash-plan a');
        let message = 'Nothing needs your attention right now.';
        let label = '';
        if (first) {
            const [title, action] = actionCopy(first);
            message = title + ' · ' + first.count;
            if (first.key === 'expired_raw') {
                message = first.count === 1 ? 'One raw material in stock has expired.' :
                    first.count + ' raw materials in stock have expired.';
            }
            link.href = actionUrl(first);
            label = action;
        } else if (board && work && work.total) {
            message = work.total === 1 ? 'One batch to review.' : work.total + ' batches to review.';
            link.href = board.getAttribute('href');
            label = 'Review plan';
        } else if (board && active > 0) {
            message = active === 1 ? 'One batch in progress.' : active + ' batches in progress.';
            link.href = '/core/executions/live';
            label = 'View batches';
        } else if (board && work) {
            link.href = board.getAttribute('href');
            label = 'View plan';
        }
        setText(root, '[data-next-summary]', message);
        link.hidden = !label;
        link.querySelector('span').textContent = label;
    }

    function renderActionList(root, actionBoard, work, active) {
        var list = byData(root, '[data-action-list]');
        if (!list) return;

        var rows = (actionBoard && Array.isArray(actionBoard.items)) ? actionBoard.items.slice() : [];
        list.replaceChildren();
        if (!rows.length) showNext(root, null, work, active);
        if (rows.length === 0) {
            var empty = el('li', 'dash-empty');
            empty.appendChild(el('strong', '', 'Nothing needs you right now'));
            empty.appendChild(el('span', '', 'Findings, overdue work and expiring stock will show here.'));
            list.appendChild(empty);
            return;
        }

        function rank(item) {
            var value = SEVERITY_ORDER[String(item.severity || '').toLowerCase()];
            return value == null ? 3 : value;
        }
        rows.sort(function (a, b) { return rank(a) - rank(b); });

        showNext(root, rows[0], work, active);
        rows.forEach(function (item) {
            var severity = String(item.severity || '').toLowerCase();
            const [title, , icon] = actionCopy(item);
            var li = el('li', 'dash-attention__item');
            var link = el('a', 'dash-attention__row dash-attention__row--' + (severity || 'action'));
            link.href = actionUrl(item);
            const tile = el('span', 'ui-icon-tile');
            tile.setAttribute('aria-hidden', 'true');
            tile.append(byData(root, '[data-home-icons]').content.querySelector('[data-icon="' + icon + '"]').cloneNode(true));
            link.append(tile);
            var main = el('span', 'dash-attention__main');
            main.appendChild(el('span', 'dash-attention__title', title));
            var priority = severity === 'informational' ? 'For information' : severityLabel(item.severity) + ' priority';
            main.appendChild(el('span', 'dash-attention__meta', (item.workspace || 'Workspace') + ' · ' + priority));
            link.appendChild(main);
            link.appendChild(el('span', 'dash-attention__count', String(Number(item.count || 0))));
            link.appendChild(el('span', 'dash-attention__go', '›'));
            li.appendChild(link);
            list.appendChild(li);
        });
    }

    var COMPLIANCE_STATES = {
        healthy: 'On track',
        degraded: 'Needs attention',
        critical: 'Action required',
        unknown: 'No checks run yet',
    };

    /* One compliance figure for the whole business and the parts it is the mean of. */
    function renderCompliance(root, overall) {
        var card = byData(root, '[data-dashboard-compliance]');
        if (!card) return;
        var parts = overall && Array.isArray(overall.components) ? overall.components : [];
        card.hidden = !parts.length;
        if (!parts.length) return;

        var state = COMPLIANCE_STATES[overall.state] ? overall.state : 'unknown';
        var score = Math.max(0, Math.min(100, Math.round(Number(overall.score) || 0)));
        card.dataset.complianceLevel = state;
        setText(root, '[data-compliance-score]', score);
        setText(root, '[data-compliance-state]', COMPLIANCE_STATES[state]);
        var arc = byData(root, '[data-compliance-arc]');
        // As a style, not an attribute: the stylesheet's resting value would win over an attribute.
        if (arc) arc.style.strokeDasharray = score + ' 100';
        var ring = byData(root, '[data-compliance-ring]');
        if (ring) ring.setAttribute('aria-label', 'Compliance score ' + score + ' out of 100, ' + COMPLIANCE_STATES[state].toLowerCase());

        var list = byData(root, '[data-compliance-parts]');
        if (!list) return;
        list.replaceChildren();
        parts.forEach(function (part) {
            var partState = COMPLIANCE_STATES[part.state] ? part.state : 'unknown';
            var partScore = Math.max(0, Math.min(100, Math.round(Number(part.score) || 0)));
            var li = el('li');
            var link = el('a', 'dash-part dash-part--' + partState);
            link.href = typeof part.href === 'string' && part.href.charAt(0) === '/' && part.href.charAt(1) !== '/' ? part.href : '/core';
            var head = el('span', 'dash-part__head');
            head.appendChild(el('span', 'dash-part__label', part.label || 'Compliance'));
            head.appendChild(el('strong', 'dash-part__score', String(partScore)));
            link.appendChild(head);
            var bar = el('span', 'dash-part__bar');
            var fill = el('span');
            fill.style.width = partScore + '%';
            bar.appendChild(fill);
            link.appendChild(bar);
            link.appendChild(el('span', 'dash-part__detail', part.detail || ''));
            li.appendChild(link);
            list.appendChild(li);
        });
    }

    function pluralize(count, singular, plural) {
        return String(count) + ' ' + (count === 1 ? singular : (plural || singular + 's'));
    }

    /* With one compliance module the tile opens it directly; with several, the workspace.
       The module's score and evidence count are in the Compliance card, not repeated here. */
    function linkCompliantTile(root, compliantWorkspace) {
        var card = byData(root, '[data-dashboard-compliant-card]');
        var cardLink = byData(root, '[data-dashboard-compliant-link]');
        if (!card || !cardLink) return;
        var modules = Array.isArray((compliantWorkspace || {}).modules) ? compliantWorkspace.modules : [];
        var onlyModule = modules.length === 1 ? modules[0] : null;
        card.href = onlyModule && typeof onlyModule.href === 'string' && onlyModule.href.charAt(0) === '/'
            ? onlyModule.href
            : '/compliant';
        card.setAttribute('aria-label', onlyModule ? String(onlyModule.action_label || 'Open module') : 'Open Compliance workspace');
        cardLink.textContent = onlyModule ? String(onlyModule.action_label || 'Open module') + ' →' : 'Open Compliance →';
    }

    function renderWorkspaceSummaries(root, operations, compliantWorkspace, tasks, sales) {
        var activeBatches = Number((operations || {}).active_executions || 0);
        setText(
            root,
            '[data-dashboard-core-summary]',
            activeBatches ? pluralize(activeBatches, 'active batch', 'active batches') + ' in progress.' : 'No active batches right now.'
        );

        var compliant = compliantWorkspace || {};
        setText(
            root,
            '[data-dashboard-compliant-summary]',
            compliant.label || 'Compliance is not enabled for this organisation.'
        );
        linkCompliantTile(root, compliant);

        var safeTasks = tasks || {};
        var safeSales = sales || {};
        var taskCount = Number(safeTasks.due_this_week_count || 0);
        if (safeTasks.enabled === false) {
            setText(root, '[data-dashboard-crm-summary]', 'Sales is not enabled for this organisation.');
        } else if (taskCount) {
            setText(root, '[data-dashboard-crm-summary]', pluralize(taskCount, 'customer task') + ' due this week.');
        } else if (safeSales.baseline_target_mtd != null) {
            setText(root, '[data-dashboard-crm-summary]', 'Revenue is tracking ' + formatGoalPct(safeSales.baseline_attainment_pct) + ' of the monthly baseline.');
        } else {
            setText(root, '[data-dashboard-crm-summary]', 'No customer tasks due this week.');
        }
    }

    var AUDIT_VISIBLE = 6;

    function renderAuditList(root, auditLog, selectedPeriod) {
        var list = byData(root, '[data-audit-list]');
        var meta = byData(root, '[data-audit-meta]');
        var more = byData(root, '[data-audit-more]');
        if (!list) return;

        var key = selectedPeriod === 'week' ? 'week' : 'day';
        var bucket = (auditLog && auditLog[key]) ? auditLog[key] : { total: 0, items: [] };
        var rows = Array.isArray(bucket.items) ? bucket.items : [];
        var total = Number(bucket.total || 0);
        var periodLabel = key === 'week' ? 'this week' : 'today';

        if (meta) {
            meta.textContent = total === 0
                ? 'Nothing recorded ' + periodLabel + '.'
                : String(total) + (total === 1 ? ' entry ' : ' entries ') + periodLabel +
                    (total > rows.length ? ', latest first.' : '.');
        }

        list.replaceChildren();
        rows.forEach(function (row, index) {
            var li = el('li', 'dash-activity__row');
            li.hidden = index >= AUDIT_VISIBLE;
            var body = el('div', 'dash-activity__body');
            body.appendChild(el('span', 'dash-activity__text', row.summary || row.event_type || 'Activity'));
            var details = Array.isArray(row.details) ? row.details : [];
            if (details.length) {
                var disclosure = el('details', 'dash-activity__details');
                disclosure.appendChild(el('summary', '', 'View ' + details.length + ' sale update' + (details.length === 1 ? '' : 's')));
                var inner = el('ul');
                details.forEach(function (detail) { inner.appendChild(el('li', '', detail)); });
                disclosure.appendChild(inner);
                body.appendChild(disclosure);
            }
            li.appendChild(body);
            li.appendChild(el('span', 'dash-activity__meta', (row.actor || 'System') + ' · ' + formatDateTime(row.at)));
            list.appendChild(li);
        });

        if (more) {
            var extra = rows.length - AUDIT_VISIBLE;
            more.hidden = extra <= 0;
            more.textContent = 'Show ' + extra + ' more';
            more.onclick = function () {
                Array.prototype.forEach.call(list.children, function (li) { li.hidden = false; });
                more.hidden = true;
            };
        }
    }

    function safeTrendSeries(series) {
        if (!series || !Array.isArray(series.points) || series.points.length === 0) {
            return {
                start_label: '',
                end_label: '',
                points: [{ value: 0 }],
            };
        }
        return series;
    }

    function buildLinePath(points, chartW, chartH, padX, padY) {
        var vals = points.map(function (pt) { return Number(pt.value || 0); });
        var min = Math.min.apply(Math, vals);
        var max = Math.max.apply(Math, vals);
        var range = max - min;
        var denom = range <= 0 ? 1 : range;
        var flat = range <= 0;
        var step = points.length <= 1 ? 0 : chartW / (points.length - 1);

        var coords = points.map(function (pt, idx) {
            var value = Number(pt.value || 0);
            var x = padX + (idx * step);
            var y = flat ? (padY + (chartH / 2)) : (padY + chartH - (((value - min) / denom) * chartH));
            if (!Number.isFinite(y)) y = padY + chartH;
            return { x: x, y: y };
        });

        var line = coords.map(function (pt, idx) {
            return (idx === 0 ? 'M' : 'L') + pt.x.toFixed(2) + ' ' + pt.y.toFixed(2);
        }).join(' ');

        return { path: line, coords: coords };
    }

    function renderSparkLine(root, key, series) {
        var host = byData(root, '[data-kpi-spark="' + key + '"]');
        if (!host) return;

        var safeSeries = safeTrendSeries(series);
        var points = safeSeries.points;
        // A flat line says nothing and reads as a rule under the number; draw only what moves.
        var values = points.map(function (pt) { return Number(pt.value || 0); });
        var moves = values.length > 1 && Math.max.apply(Math, values) !== Math.min.apply(Math, values);
        host.hidden = !moves;
        if (!moves) { host.replaceChildren(); return; }

        var width = 160;
        var height = 32;
        var padX = 4;
        var padY = 4;
        var chartW = width - (padX * 2);
        var chartH = height - (padY * 2);

        var built = buildLinePath(points, chartW, chartH, padX, padY);
        var circles = built.coords.map(function (pt) {
            return '<circle cx="' + pt.x.toFixed(2) + '" cy="' + pt.y.toFixed(2) + '" r="1.9"></circle>';
        }).join('');

        // nosemgrep: innerhtml-string-concat -- audited: all dynamic values here go through escapeHtml() or are numeric
        host.innerHTML =
            '<svg class="dash-kpi-trend-svg" viewBox="0 0 ' + width + ' ' + height + '" preserveAspectRatio="none" aria-hidden="true">' +
            '<path class="dash-kpi-trend-line" d="' + built.path + '"></path>' +
            circles +
            '</svg>' +
            '<div class="dash-kpi-trend-range">' +
            '<span>' + escapeHtml(safeSeries.start_label || '') + '</span>' +
            '<span>' + escapeHtml(safeSeries.end_label || '') + '</span>' +
            '</div>';
    }

    function wireAuditPeriodToggle(root, auditLog) {
        var buttons = root.querySelectorAll('[data-audit-period]');
        var current = root.dataset.auditPeriod === 'week' ? 'week' : 'day';
        function apply() {
            root.dataset.auditPeriod = current;
            Array.prototype.forEach.call(buttons, function (button) {
                button.setAttribute('aria-pressed', button.dataset.auditPeriod === current ? 'true' : 'false');
            });
            renderAuditList(root, auditLog, current);
        }
        Array.prototype.forEach.call(buttons, function (button) {
            // Reassigned on every summary refresh so the handler always closes over fresh data.
            button.onclick = function () {
                current = button.dataset.auditPeriod === 'week' ? 'week' : 'day';
                apply();
            };
        });
        apply();
    }

    // The API sends quantities as fixed-point strings ("40.0000"); show them as people write them
    // ("40", "12.5"). Anything that isn't a number is shown as sent.
    function plainQuantity(value) {
        var n = Number(value);
        if (value === null || value === undefined || value === '' || !isFinite(n)) return String(value);
        return n.toLocaleString('en-NZ', { maximumFractionDigits: 4 });
    }

    function renderPlannedWork(root, work) {
        var list = byData(root, '[data-planned-work-list]');
        if (!list) return;
        const toggle = byData(root, '[data-plan-toggle]');
        toggle.hidden = true;
        const expanded = new Set(Array.from(list.querySelectorAll('details[open]'),
            node => node.parentElement.dataset.plannedBatchId));
        list.replaceChildren();
        if (!work) {
            setText(root, '[data-planned-work-summary]', 'Planned production is unavailable.');
            return;
        }
        setText(root, '[data-planned-work-summary]', work.total
            ? work.total + (work.total === 1 ? ' batch' : ' batches') + ' planned for today or earlier. Check the board before starting.'
            : 'No batches planned for today or earlier.');
        (work.items || []).forEach(function (batch) {
            var item = document.createElement('li');
            item.dataset.plannedBatchId = batch.id;
            var title = document.createElement('strong');
            title.textContent = batch.product_name + ' · ' + batch.reference;
            var detail = el('span', 'dash-batch-meta');
            detail.textContent = 'Batch ' + batch.batch_number + ' · ' + plainQuantity(batch.quantity) + ' ' + batch.unit + ' · ' + batch.site_name;
            const disclosure = document.createElement('details');
            const summary = document.createElement('summary');
            const flags = (batch.overdue ? ' · Overdue' : '') + (batch.pinned ? ' · Pinned' : '')
                + (batch.status === 'blocked' ? ' · Checks pending' : '');
            if (flags) detail.append(el('b', 'dash-batch-flags', flags));
            summary.append(title, detail);
            var state = document.createElement('p');
            state.textContent = 'Priority ' + batch.priority + ' · Proposed ' + batch.proposed_start_date;
            disclosure.open = expanded.has(String(batch.id));
            disclosure.append(summary, state);
            item.append(disclosure);
            list.append(item);
        });
        // Leave overdue and blocked work visible even on a long production day.
        const later = Array.from(list.children).filter((_, i) =>
            i >= 3 && !work.items[i].overdue && work.items[i].status !== 'blocked');
        if (later.length) {
            const display = open => {
                toggle.setAttribute('aria-expanded', String(open));
                toggle.textContent = open ? 'Show fewer batches' : 'Show ' + later.length +
                    (later.length === 1 ? ' more batch' : ' more batches');
                later.forEach(row => { row.hidden = !open; });
            };
            toggle.hidden = false;
            display(toggle.getAttribute('aria-expanded') === 'true');
            toggle.onclick = () => display(toggle.getAttribute('aria-expanded') !== 'true');
        }
        if (work.truncated) {
            var more = document.createElement('li');
            more.textContent = 'Showing the first 20 batches. Review the production board for the rest.';
            list.append(more);
        }
    }

    function renderDashboard(root, data) {
        var tasks = data.tasks || {};
        var operations = data.operations || {};
        var sales = data.sales || {};
        var compliantWorkspace = data.compliant_workspace || {};
        var actionBoard = data.action_board || {};
        var operatorActions = data.operator_actions || {};
        var auditLog = data.audit_log || {};
        var insightSeries = data.insight_series || {};

        var now = new Date();
        setText(root, '[data-dashboard-date]', now.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' }));
        const greeting = now.getHours() < 12 ? 'Good morning' : now.getHours() < 18 ? 'Good afternoon' : 'Good evening';
        setText(root, '#dashboard-page-title', greeting);
        setText(root, '[data-dashboard-today]', now.toLocaleDateString('en-NZ', { weekday: 'long', day: 'numeric', month: 'long' }));

        setText(root, '[data-kpi-operator-actions]', operatorActions.week_to_date || 0);
        setText(root, '[data-kpi-active-batches]', operations.active_executions || 0);
        setText(root, '[data-kpi-open-action-items]', actionBoard.critical_actions_total || 0);
        var openActions = byData(root, '[data-open-actions-figure]');
        if (openActions) openActions.classList.toggle('dash-figure--attention', Number(actionBoard.critical_actions_total || 0) > 0);
        setText(root, '[data-kpi-tasks-week]', tasks.due_this_week_count || 0);
        setText(root, '[data-kpi-overdue]', tasks.overdue_count || 0);
        setText(root, '[data-kpi-throughput-vs-last-week]', formatPct(operations.completed_vs_last_week_pct));
        var throughputCard = byData(root, '[data-kpi-throughput-card]');
        var throughputFallback = byData(root, '[data-kpi-throughput-fallback]');
        if (throughputCard) throughputCard.hidden = operations.completed_vs_last_week_pct == null;
        if (throughputFallback) throughputFallback.hidden = operations.completed_vs_last_week_pct != null;
        var failedFigure = byData(root, '[data-ops-failed-figure]');
        if (failedFigure) failedFigure.classList.toggle('dash-figure--alert', Number(operations.failed_or_cancelled_this_week || 0) > 0);

        renderSparkLine(root, 'operator_actions', insightSeries.operator_actions_week);
        renderSparkLine(root, 'open_action_items', insightSeries.open_action_items);
        renderSparkLine(root, 'active_batches', insightSeries.active_batches_week);
        renderSparkLine(root, 'monthly_goal', insightSeries.revenue_goal_mtd);
        renderSparkLine(root, 'tasks_week', insightSeries.tasks_due_week);
        renderSparkLine(root, 'throughput_vs_week', insightSeries.batch_completion_week);

        renderPlannedWork(root, data.planned_work);
        renderActionList(root, actionBoard, data.planned_work, operations.active_executions);
        renderCompliance(root, data.compliance_overall);
        renderWorkspaceSummaries(root, operations, compliantWorkspace, tasks, sales);
        wireAuditPeriodToggle(root, auditLog);

        setText(root, '[data-ops-started-week]', operations.started_this_week || 0);
        setText(root, '[data-ops-completed-week]', operations.completed_this_week || 0);
        setText(root, '[data-ops-failed-week]', operations.failed_or_cancelled_this_week || 0);

        setText(root, '[data-sales-revenue-mtd]', formatCurrency(sales.current_month_revenue));
        if (sales.enabled === false) {
            setText(root, '[data-sales-caption]', 'Sales is turned off');
        } else if (sales.baseline_target_mtd == null) {
            setText(root, '[data-sales-caption]', 'Set a target to track it');
        } else {
            setText(root, '[data-sales-caption]', formatGoalPct(sales.baseline_attainment_pct) + ' of ' +
                formatCurrency(sales.baseline_target_mtd) + ' target');
        }
    }

    /* The access-denied notice and the go-live strip. Both were inline scripts in the template. */
    var GO_LIVE_HIDDEN_KEY = 'dashboard.goLiveHidden';

    function wireNotices(root) {
        var params = new URLSearchParams(window.location.search);
        if (params.get('denied') === '1') {
            var denied = byData(root, '[data-dashboard-denied]');
            if (denied) denied.hidden = false;
            params.delete('denied');
            var rest = params.toString();
            window.history.replaceState(window.history.state, '', window.location.pathname + (rest ? '?' + rest : ''));
        }

        var strip = byData(root, '[data-dashboard-go-live]');
        if (!strip) return;
        var dismissed = false;
        try { dismissed = window.localStorage.getItem(GO_LIVE_HIDDEN_KEY) === '1'; } catch (e) { /* private mode */ }
        if (dismissed) return;
        var hide = byData(root, '[data-dashboard-go-live-hide]');
        if (hide) {
            hide.addEventListener('click', function () {
                strip.hidden = true;
                try { window.localStorage.setItem(GO_LIVE_HIDDEN_KEY, '1'); } catch (e) { /* private mode */ }
            });
        }
        // GL-P09: the strip leads to Getting started until every step is done.
        fetch('/api/core/getting-started', { credentials: 'include', headers: { Accept: 'application/json' } })
            .then(function (response) { return response.ok ? response.json() : null; })
            .then(function (state) {
                if (!state || state.complete || !strip.isConnected) return;
                byData(strip, '[data-dashboard-setup-done]').textContent = state.done;
                byData(strip, '[data-dashboard-setup-total]').textContent = state.total;
                var next = (state.steps || []).find(function (s) { return s.key === state.next; });
                if (next) byData(strip, '[data-dashboard-setup-next]').textContent = 'Next: ' + next.title + '.';
                strip.hidden = false;
            })
            .catch(function () { /* the strip is an invitation, not a requirement */ });
    }

    var pendingLoad = null;

    function abortPendingLoad() {
        if (pendingLoad) {
            pendingLoad.abort();
            pendingLoad = null;
        }
    }

    async function loadDashboard(root, options) {
        var loading = byData(root, '[data-dashboard-loading]');
        var error = byData(root, '[data-dashboard-error]');
        // A background refresh must not flash "Loading" under a page that is already drawn.
        if (loading) loading.hidden = !!(options && options.quiet);
        if (error) error.hidden = true;

        abortPendingLoad();
        var controller = new AbortController();
        pendingLoad = controller;

        try {
            if (!window.CoreAPI || typeof window.CoreAPI.getDashboardSummary !== 'function') {
                throw new Error('Dashboard API client unavailable');
            }
            var data = await window.CoreAPI.getDashboardSummary(30, { signal: controller.signal });
            if (!root.isConnected) return;
            renderDashboard(root, data || {});
            root.dataset.ready = 'true';
            if (loading) loading.hidden = true;
        } catch (err) {
            // The request was aborted because the page navigated away (hx-boost swaps
            // the dashboard root out mid-flight). Nothing to show an error on.
            if ((err && err.name === 'AbortError') || !root.isConnected) return;
            console.error('Failed to load dashboard summary', err);
            if (loading) loading.hidden = true;
            if (error) {
                error.hidden = false;
                byData(root, '[data-next-action]').hidden = true;
                setText(root, '[data-next-summary]', '');
            }
            // A real failure: let a later htmx:afterSettle retry (a navigation-abort
            // returned above and never gets here).
            delete root.dataset.dashboardLoaded;
        } finally {
            if (pendingLoad === controller) pendingLoad = null;
            delete root.dataset.dashboardLoading;
        }
    }

    function initDashboardPage() {
        var root = document.querySelector(ROOT_SELECTOR);
        if (!root) return;
        // DOMContentLoaded and htmx:afterSettle can both fire for one navigation; don't
        // start a second fetch over a root that is already loading or rendered.
        if (root.dataset.dashboardLoading === '1' || root.dataset.dashboardLoaded === '1') return;
        root.dataset.dashboardLoading = '1';
        root.dataset.dashboardLoaded = '1';
        const topbar = document.querySelector('.main-header-inner > div');
        if (topbar) {
            const org = topbar.querySelector('.dash-org') || el('span', 'dash-org');
            org.textContent = root.dataset.organisation;
            topbar.append(org);
        }
        byData(root, '[data-retry]').onclick = () => loadDashboard(root);
        wireNotices(root);
        loadDashboard(root);
    }

    // The script follows its root and CoreAPI is already available. Start now:
    // DOMContentLoaded waits for unrelated shared/CRM scripts on the first login.
    initDashboardPage();

    // This file sits inside #page-content, so it runs again on every boosted visit. The page
    // root is new each time; the document is not, so its listeners are bound once and reach
    // whichever run is current through window.
    window.__dashboardInit = initDashboardPage;
    window.__dashboardAbort = abortPendingLoad;
    if (!window.__dashboardShellBound) {
        window.__dashboardShellBound = true;
        document.body.addEventListener('htmx:afterSettle', function () {
            if (document.querySelector(ROOT_SELECTOR)) window.__dashboardInit();
        });
        // History restoration does not emit afterSettle. Its HTML can also carry
        // loading/loaded markers from a fetch aborted when the user left Home.
        document.body.addEventListener('htmx:historyRestore', function () {
            var root = document.querySelector(ROOT_SELECTOR);
            if (!root) return;
            window.__dashboardAbort();
            delete root.dataset.dashboardLoading;
            delete root.dataset.dashboardLoaded;
            window.__dashboardInit();
        });
        // Cancel an in-flight summary fetch the moment the page starts to go away, so it
        // doesn't surface as a "Failed to fetch" error against a detached root.
        document.body.addEventListener('htmx:beforeSwap', function () { window.__dashboardAbort(); });
        window.addEventListener('pagehide', function () { window.__dashboardAbort(); });
        window.addEventListener('pageshow', function (event) {
            // Browser Back can restore a document frozen while its request was
            // aborted by pagehide. Refresh its live data instead of trusting markers.
            if (!event.persisted) return;
            var root = document.querySelector(ROOT_SELECTOR);
            if (!root) return;
            delete root.dataset.dashboardLoading;
            delete root.dataset.dashboardLoaded;
            window.__dashboardInit();
        });
    }

    // Live: the summary aggregates batches, tasks and events -- refresh it when a
    // colleague changes any of those, debounced so a burst is one reload. live-sync.js
    // loads *after* #page-content (this script), so defer the subscribe until it exists.
    var liveTimer = null;
    function subscribeDashboardLive() {
        window.LiveSync.subscribe({
            key: 'dashboard',
            match: function (evt) {
                var t = evt.entity_type;
                return t === 'process' || t === 'execution' || t === 'execution_step' || t === 'inventory_item' || t === 'operational_case';
            },
            onChange: function () {
                if (liveTimer) return;
                liveTimer = setTimeout(function () {
                    liveTimer = null;
                    var root = document.querySelector(ROOT_SELECTOR);
                    if (!root) return;
                    delete root.dataset.dashboardLoaded;
                    delete root.dataset.dashboardLoading;
                    loadDashboard(root);
                    if (typeof window.liveSyncFlash === 'function') window.liveSyncFlash('Updated just now');
                }, 500);
            },
        });
    }
    // A wall screen nobody touches still has to stay current, and not every change that moves
    // a figure is an event LiveSync carries (evidence falling due, a date rolling over).
    var REFRESH_MS = 60000;
    if (window.__dashboardTimer) clearInterval(window.__dashboardTimer);
    window.__dashboardTimer = setInterval(function () {
        var root = document.querySelector(ROOT_SELECTOR);
        if (!root) { clearInterval(window.__dashboardTimer); window.__dashboardTimer = null; return; }
        if (document.visibilityState === 'hidden' || root.dataset.dashboardLoading === '1') return;
        loadDashboard(root, { quiet: true });
    }, REFRESH_MS);

    if (window.LiveSync) {
        subscribeDashboardLive();
    } else {
        document.addEventListener('DOMContentLoaded', function () {
            if (window.LiveSync) subscribeDashboardLive();
        });
    }
})();
