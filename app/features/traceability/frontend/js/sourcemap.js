/* ─────────────────────────────────────────────────────────────
   Sourcemap V2  –  sourcemap.js
   Script lives inside #page-content so HTMX re-executes on swap.
───────────────────────────────────────────────────────────────*/

(function () {
  'use strict';

  /* ── State ─────────────────────────────────────────────── */
  let allProcesses = [];
  let allInventory = [];
  let allExecutions = [];
  let _smAllActivity = [];
  let _smActivityEntityType = ''; // '' = all, or 'inventory_item' | 'process' | 'execution'
  let _smActivityOperator = '';   // '' = all operators
  let allOutOfStockRawMaterials = [];
  let checkNeededData = { expired_raw_materials: [], impacted_items: [], connections: [], untracked_items: [] };
  let findingsData = { expired: [], untracked: [], expiry: [], ready: [] };

  let tracedItemId = null;
  let tracedItemName = '';
  let tracedItemBatch = '';
  let lastTraceResult = null;
  let temporalAsOf = ''; // ISO date string for temporal replay; '' = live
  // The map needs width; a phone opens on the timeline.
  let currentView = window.matchMedia && window.matchMedia('(min-width: 768px)').matches ? 'map' : 'timeline'; // | 'table' | 'recall'
  let recallMode = false;             // recall tab: unique customers instead of every linked sale
  let currentBrowseTab = 'inventory'; // 'inventory' | 'batches' | 'suppliers' | 'operators' | 'activity'
  let showWastage = false;
  let currentFindingsTab = 'all';
  let allInventoryForSearch = [];
  let filterQuery = '';
  let filterTimeout = null;
  let activityStartDate = '';
  let activityEndDate = '';

  /* ── Boot ──────────────────────────────────────────────── */
  function smBoot() {
    if (!document.getElementById('sm-trace-area')) return;
    smBindControls();
    document.querySelectorAll('.sm-view-btn').forEach(btn => {
      btn.classList.toggle('sm-view-btn--active', btn.dataset.view === currentView);
      btn.setAttribute('aria-selected', btn.dataset.view === currentView ? 'true' : 'false');
    });
    smInitSearch();
    smBindModal();
    smLoadAllData();
    smSubscribeLive();
  }

  /* ── Live sync ─────────────────────────────────────────────
     A colleague's mutation (batch run, item added/consumed/disposed) changes what the
     browse grid and Findings show. Refetch and re-render in place. If a trace is open,
     only refresh Findings + the search pool -- never yank the trace view away. */
  let _smLiveTimer = null;
  function smSubscribeLive() {
    if (!window.LiveSync) return;
    window.LiveSync.subscribe({
      key: 'sourcemap',
      match: function (evt) {
        const t = evt.entity_type;
        return t === 'inventory_item' || t === 'process' || t === 'execution' || t === 'execution_step';
      },
      onChange: function () {
        if (_smLiveTimer) return;
        _smLiveTimer = setTimeout(smLiveRefresh, 500);
      },
    });
  }

  async function smLiveRefresh() {
    _smLiveTimer = null;
    try {
      const [invData, oosData] = await Promise.all([
        CoreAPI.getInventory(null, null, { compact: true }).catch(() => null),
        CoreAPI.getOutOfStockRawMaterials().catch(() => null),
      ]);
      if (invData) allInventory = invData.inventory_items || [];
      if (oosData) allOutOfStockRawMaterials = oosData.inventory_items || [];
      smUpdateSearchPool();

      if (!tracedItemId && !showWastage) {
        _smSecondaryLoaded = false;
        smLoadSecondaryData();     // processes / executions / activity, for the Activity tab
        smRenderBrowseGrid();
      }
      smLoadFindings();
      if (typeof window.liveSyncFlash === 'function') window.liveSyncFlash('Updated just now');
    } catch (e) {
      /* non-fatal: the page keeps its current data */
    }
  }

  /* ── Data loading ──────────────────────────────────────── */
  async function smLoadAllData() {
    smShowAreaLoading();
    try {
      // First paint only needs the inventory dataset the browse grid groups over
      // (by name / supplier batch / supplier). Everything else is for interactions
      // that come later -- trace views (processes + executions), the Findings section
      // (DAG-backed checks), the Activity tab (event feed) -- so it loads off the
      // critical path below.
      const [inventoryData, outOfStockData] = await Promise.all([
        // No catch here: stock that failed to load must not read as "No inventory items found" (GL-U04).
        CoreAPI.getInventory(null, null, { compact: true }),
        CoreAPI.getOutOfStockRawMaterials().catch(() => ({ inventory_items: [] })),
      ]);

      allInventory = inventoryData.inventory_items || [];
      allOutOfStockRawMaterials = outOfStockData.inventory_items || [];

      smUpdateSearchPool();
      const params = new URLSearchParams(window.location.search);
      const tabParam = (params.get('tab') || '').toLowerCase().trim();
      if (['inventory', 'batches', 'suppliers', 'activity'].includes(tabParam)) {
        currentBrowseTab = tabParam;
      }
      smRenderBrowseGrid();

      const invoiceParam = params.get('invoice');
      if (invoiceParam) smTraceRecallInvoiceId(invoiceParam);

      smLoadSecondaryData();
      smLoadFindings();

      if (params.get('show') === 'check-needed') smSwitchFindingsTab('expired');
    } catch (err) {
      console.error('[sourcemap] load failed', err);
      const area = document.getElementById('sm-trace-area');
      if (area) area.innerHTML = smEmptyState('Failed to load data. Please refresh the page.');
    }
  }

  let _smSecondaryLoaded = false;

  /** Processes + executions + activity feed: needed for trace views and the Activity
   *  tab, not for first paint. Fetched once, after the browse grid has rendered. */
  /* Roles without production access (e.g. Sales) see stock and traces but not batches
     or the activity feed; the server refuses those anyway (plan 0.4). */
  function smCanSeeProduction() {
    const el = document.querySelector('[data-sm-can-production]');
    return !el || el.dataset.smCanProduction !== 'false';
  }

  async function smLoadSecondaryData() {
    if (_smSecondaryLoaded) return;
    _smSecondaryLoaded = true;
    if (!smCanSeeProduction()) return;
    const [processesData, executionsData, activityData] = await Promise.all([
      CoreAPI.getProcesses(true).catch(() => ({ processes: [] })),
      CoreAPI.getExecutions().catch(() => ({ executions: [] })),
      fetch('/api/core/entities/activity?limit=200', { credentials: 'same-origin' })
        .then(r => r.json()).catch(() => ({ events: [] })),
    ]);
    allProcesses = processesData.processes || [];
    allExecutions = (executionsData.executions || []).filter(e => e && e.id);
    _smAllActivity = activityData.events || [];
    // the Activity tab may have rendered empty before this landed
    if (currentBrowseTab === 'activity') {
      const grid = document.querySelector('.sm-browse-grid');
      if (grid) smRefreshBrowseCards(grid);
    }
  }

  /* ── Browse grid (idle state) ────────────────────────────── */
  function smRenderBrowseGrid() {
    const area = document.getElementById('sm-trace-area');
    if (!area) return;
    area.innerHTML = '';

    smSetControlsVisible(false);
    const recallWrap = document.getElementById('sm-recall-wrap');
    if (recallWrap) recallWrap.style.display = 'none';

    const container = document.createElement('div');
    container.className = 'sm-browse';

    // Category tabs
    const tabs = [
      { key: 'inventory', label: 'Inventory' },
      { key: 'batches',   label: 'Batches' },
      { key: 'suppliers', label: 'Suppliers' },
      { key: 'activity',  label: 'Activity' },
    ].filter(t => smCanSeeProduction() || (t.key !== 'batches' && t.key !== 'activity'));

    const tabStrip = document.createElement('div');
    tabStrip.className = 'sm-browse-seg';
    tabStrip.setAttribute('role', 'tablist');
    tabs.forEach(t => {
      const btn = document.createElement('button');
      btn.className = 'sm-browse-seg__btn' + (t.key === currentBrowseTab ? ' sm-browse-seg__btn--active' : '');
      btn.dataset.browseTab = t.key;
      btn.textContent = t.label;
      btn.setAttribute('role', 'tab');
      btn.setAttribute('aria-selected', t.key === currentBrowseTab ? 'true' : 'false');
      btn.addEventListener('click', () => {
        currentBrowseTab = t.key;
        tabStrip.querySelectorAll('.sm-browse-seg__btn').forEach(b => {
          b.classList.toggle('sm-browse-seg__btn--active', b.dataset.browseTab === t.key);
          b.setAttribute('aria-selected', b.dataset.browseTab === t.key ? 'true' : 'false');
        });
        // Activity tab uses block layout; all others use grid
        grid.style.display = t.key === 'activity' ? 'block' : '';
        smRefreshBrowseCards(grid);
      });
      tabStrip.appendChild(btn);
    });
    container.appendChild(tabStrip);

    const grid = document.createElement('div');
    grid.className = 'sm-browse-grid';
    container.appendChild(grid);

    area.appendChild(container);
    smRefreshBrowseCards(grid);
  }

  function smRefreshBrowseCards(grid) {
    grid.innerHTML = '';
    const q = filterQuery.toLowerCase();

    switch (currentBrowseTab) {
      case 'inventory': {
        const items = allInventoryForSearch.filter(it => {
          if (!it || !it.name) return false;
          if (!q) return true;
          return it.name.toLowerCase().includes(q)
            || (it.supplier_batch_number || '').toLowerCase().includes(q)
            || (it.supplier || '').toLowerCase().includes(q);
        });

        // Use the same stock-line key as Live Inventory: name, type and unit.
        const stockGroups = window.InventoryStockSummary.group(items);

        if (!stockGroups.length) {
          grid.innerHTML = smBrowseEmpty(q ? `No inventory items matching "${q}"` : 'No inventory items found.');
          return;
        }

        stockGroups
          .sort((a, b) => a.name.toLowerCase().localeCompare(b.name.toLowerCase()))
          .forEach(group => grid.appendChild(smBuildInventoryBrowseCard(group.name, group.lots)));
        break;
      }

      case 'batches': {
        const batchMap = new Map();
        allInventoryForSearch.forEach(it => {
          const bn = it.supplier_batch_number;
          if (!bn) return;
          if (q && !bn.toLowerCase().includes(q) && !(it.name || '').toLowerCase().includes(q)) return;
          if (!batchMap.has(bn)) batchMap.set(bn, []);
          batchMap.get(bn).push(it);
        });

        if (!batchMap.size) {
          grid.innerHTML = smBrowseEmpty(q ? `No batches matching "${q}"` : 'No batch numbers recorded.');
          return;
        }

        [...batchMap.entries()]
          .sort(([a], [b]) => a.localeCompare(b))
          .forEach(([bn, items]) => grid.appendChild(smBuildBatchBrowseCard(bn, items)));
        break;
      }

      case 'suppliers': {
        const supplierMap = new Map();
        allInventoryForSearch.forEach(it => {
          const sup = it.supplier;
          if (!sup) return;
          if (q && !sup.toLowerCase().includes(q)) return;
          if (!supplierMap.has(sup)) supplierMap.set(sup, []);
          supplierMap.get(sup).push(it);
        });

        if (!supplierMap.size) {
          grid.innerHTML = smBrowseEmpty(q ? `No suppliers matching "${q}"` : 'No suppliers recorded.');
          return;
        }

        [...supplierMap.entries()]
          .sort(([a], [b]) => a.localeCompare(b))
          .forEach(([sup, items]) => grid.appendChild(smBuildSupplierBrowseCard(sup, items)));
        break;
      }

      case 'activity': {
        grid.style.display = 'block';

        // ── Filters bar ──────────────────────────────────────
        const hasDateFilter = activityStartDate || activityEndDate;
        const controls = document.createElement('div');
        controls.className = 'sm-act-controls';
        const operators = [...new Set((_smAllActivity || []).map(ev => ev.actor).filter(Boolean))].sort();
        const opOptions = operators.map(op =>
          `<option value="${smEsc(op)}"${_smActivityOperator === op ? ' selected' : ''}>${smEsc(op)}</option>`
        ).join('');

        // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
        controls.innerHTML = `
          <div class="sm-act-type-filter">
            <button class="sm-act-type-btn${_smActivityEntityType === '' ? ' sm-act-type-btn--active' : ''}" data-type="">All</button>
            <button class="sm-act-type-btn${_smActivityEntityType === 'inventory_item' ? ' sm-act-type-btn--active' : ''}" data-type="inventory_item">Inventory</button>
            <button class="sm-act-type-btn${_smActivityEntityType === 'process' ? ' sm-act-type-btn--active' : ''}" data-type="process">Processes</button>
            <button class="sm-act-type-btn${_smActivityEntityType === 'execution' ? ' sm-act-type-btn--active' : ''}" data-type="execution">Executions</button>
            <button class="sm-act-type-btn${_smActivityEntityType === 'user' ? ' sm-act-type-btn--active' : ''}" data-type="user">Users</button>
            <button class="sm-act-type-btn${_smActivityEntityType === 'org' ? ' sm-act-type-btn--active' : ''}" data-type="org">Settings</button>
            ${operators.length > 0 ? `<select class="sm-act-operator-select" id="sm-act-operator" aria-label="Filter by operator">
              <option value="">All operators</option>
              ${opOptions}
            </select>` : ''}
          </div>
          <div class="sm-act-picker">
            <label class="sm-act-picker__label" for="sm-act-start">From</label>
            <input type="date" class="sm-act-date-input" id="sm-act-start" value="${smEsc(activityStartDate)}">
            <label class="sm-act-picker__label" for="sm-act-end">To</label>
            <input type="date" class="sm-act-date-input" id="sm-act-end" value="${smEsc(activityEndDate)}">
            <button class="sm-act-filter-btn" id="sm-act-apply">Apply</button>
            ${hasDateFilter ? '<button class="sm-act-clear-btn" id="sm-act-clear">Clear</button>' : ''}
          </div>
        `;
        grid.appendChild(controls);

        // Wire type filter toggles
        controls.querySelectorAll('.sm-act-type-btn').forEach(btn => {
          btn.addEventListener('click', () => {
            _smActivityEntityType = btn.dataset.type;
            smRefreshBrowseCards(grid);
          });
        });

        // Wire operator filter
        const opSelect = controls.querySelector('#sm-act-operator');
        if (opSelect) {
          opSelect.addEventListener('change', () => {
            _smActivityOperator = opSelect.value;
            smRefreshBrowseCards(grid);
          });
        }

        // Wire date filters
        const wireApply = () => {
          activityStartDate = (controls.querySelector('#sm-act-start') || {}).value || '';
          activityEndDate   = (controls.querySelector('#sm-act-end')   || {}).value || '';
          smRefreshBrowseCards(grid);
        };
        const applyBtn = controls.querySelector('#sm-act-apply');
        if (applyBtn) applyBtn.addEventListener('click', wireApply);
        const clearBtn = controls.querySelector('#sm-act-clear');
        if (clearBtn) {
          clearBtn.addEventListener('click', () => {
            activityStartDate = '';
            activityEndDate   = '';
            smRefreshBrowseCards(grid);
          });
        }
        controls.querySelectorAll('.sm-act-date-input').forEach(inp => {
          inp.addEventListener('keydown', e => { if (e.key === 'Enter') wireApply(); });
        });

        // ── Filter events ─────────────────────────────────────
        const startD = activityStartDate ? new Date(activityStartDate + 'T00:00:00') : null;
        const endD   = activityEndDate   ? new Date(activityEndDate   + 'T23:59:59') : null;

        let filtered = [...(_smAllActivity || [])];
        if (_smActivityEntityType) {
          filtered = filtered.filter(ev => ev.entity_type === _smActivityEntityType);
        }
        if (_smActivityOperator) {
          filtered = filtered.filter(ev => ev.actor === _smActivityOperator);
        }
        if (q) {
          const ql = q.toLowerCase();
          filtered = filtered.filter(ev =>
            (ev.summary || '').toLowerCase().includes(ql) ||
            (ev.actor || '').toLowerCase().includes(ql) ||
            (ev.event_type || '').toLowerCase().includes(ql)
          );
        }
        if (startD) filtered = filtered.filter(ev => new Date(ev.at || 0) >= startD);
        if (endD)   filtered = filtered.filter(ev => new Date(ev.at || 0) <= endD);

        // ── Render ────────────────────────────────────────────
        if (!filtered.length) {
          const msg = (hasDateFilter || q || _smActivityEntityType || _smActivityOperator)
            ? 'No activity matching these filters.'
            : 'No activity recorded yet.';
          // nosemgrep: insertadjacenthtml -- audited: all dynamic values here go through smEsc()
          grid.insertAdjacentHTML('beforeend', `<div class="sm-browse-empty" style="margin-top:16px">${smEsc(msg)}</div>`);
        } else {
          grid.appendChild(smBuildActivityFeed(filtered));
        }
        break;
      }
    }
  }

  function smBuildInventoryBrowseCard(name, group) {
    const inStock = group.filter(it => !it._oos && window.InventoryStockSummary.isVisible(it));
    const primary = inStock[0] || group[0];
    const typeClass = smTypeClass(primary.inventory_type);
    const hasCheck = group.some(it => smIsCheckNeeded(it.id));

    const card = document.createElement('div');
    card.className = 'sm-browse-card sm-browse-card--inventory' + (hasCheck ? ' sm-browse-card--check' : '');

    const total = inStock.reduce((sum, item) => sum + window.InventoryStockSummary.onHand(item), 0);
    const totalText = `${window.InventoryStockSummary.format(total)}${primary.unit ? ' ' + primary.unit : ''}`;
    const batchText = group.length === 1 && primary.supplier_batch_number ? `Batch ${primary.supplier_batch_number}` : '';
    const supplierText = group.length === 1 ? (primary.supplier || '') : '';

    // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
    card.innerHTML = `
      <div class="sm-browse-card__header">
        <span class="sm-type-badge sm-type-badge--${typeClass}">${smTypeLabelShort(primary.inventory_type)}</span>
        ${hasCheck ? '<span class="sm-check-pill">⚠</span>' : ''}
      </div>
      <div class="sm-browse-card__name">${smEsc(name)}</div>
      <div class="sm-browse-card__meta">${smEsc(totalText)}</div>
      ${batchText ? `<div class="sm-browse-card__meta sm-browse-card__meta--muted">${smEsc(batchText)}</div>` : ''}
      ${supplierText ? `<div class="sm-browse-card__meta sm-browse-card__meta--muted">${smEsc(supplierText)}</div>` : ''}
      <div class="sm-browse-card__count">${inStock.length} ${inStock.length === 1 ? 'lot' : 'lots'} in stock</div>
    `;

    card.addEventListener('click', () => {
      if (group.length === 1) {
        const it = group[0];
        smTraceItem(it.id, it.name, it.supplier_batch_number, it.inventory_type !== 'raw_material');
      } else {
        smShowBatchModal(name, group);
      }
    });

    return card;
  }

  function smBuildBatchBrowseCard(batchNumber, items) {
    const uniqueItems = [...new Map(items.map(it => [it.name, it])).values()];
    const suppliers = [...new Set(items.map(it => it.supplier).filter(Boolean))];

    const card = document.createElement('div');
    card.className = 'sm-browse-card sm-browse-card--batch';
    // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
    card.innerHTML = `
      <div class="sm-browse-card__header">
        <span class="sm-browse-card__type-label">Batch</span>
      </div>
      <div class="sm-browse-card__name">${smEsc(batchNumber)}</div>
      <div class="sm-browse-card__meta">${uniqueItems.length} item type${uniqueItems.length !== 1 ? 's' : ''}</div>
      ${suppliers.length ? `<div class="sm-browse-card__meta sm-browse-card__meta--muted">${smEsc(suppliers.join(', '))}</div>` : ''}
    `;

    card.addEventListener('click', () => {
      if (items.length === 1) {
        const it = items[0];
        smTraceItem(it.id, it.name, it.supplier_batch_number, it.inventory_type !== 'raw_material');
      } else {
        smShowBatchModal(`Batch: ${batchNumber}`, items);
      }
    });

    return card;
  }

  function smBuildSupplierBrowseCard(supplier, items) {
    const uniqueNames = [...new Set(items.map(it => it.name).filter(Boolean))];

    const card = document.createElement('div');
    card.className = 'sm-browse-card sm-browse-card--supplier';
    // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
    card.innerHTML = `
      <div class="sm-browse-card__header">
        <span class="sm-browse-card__type-label">Supplier</span>
      </div>
      <div class="sm-browse-card__name">${smEsc(supplier)}</div>
      <div class="sm-browse-card__meta">${uniqueNames.length} item type${uniqueNames.length !== 1 ? 's' : ''}</div>
      ${uniqueNames.slice(0, 3).map(n => `<div class="sm-browse-card__meta sm-browse-card__meta--muted">${smEsc(n)}</div>`).join('')}
      ${uniqueNames.length > 3 ? `<div class="sm-browse-card__meta sm-browse-card__meta--muted">+ ${uniqueNames.length - 3} more</div>` : ''}
    `;

    card.addEventListener('click', () => smShowBatchModal(`Supplier: ${supplier}`, items));
    return card;
  }

  /* Shared timeline builder used by both inline Activity tab and smRenderActivityLog */
  function smBuildInlineActivityTimeline(execs) {
    const groups = smBuildActivityGroups(execs);

    const tl = document.createElement('div');
    tl.className = 'sm-timeline sm-activity-log';
    tl.style.marginTop = '16px';

    if (!groups.length) {
      tl.innerHTML = '<div class="sm-timeline-empty">No production steps recorded for these executions.</div>';
      return tl;
    }

    groups.forEach((group, idx) => {
      const isLast = idx === groups.length - 1;
      const entry = document.createElement('div');
      entry.className = 'sm-timeline-entry' + (isLast ? ' sm-timeline-entry--last' : '');
      const detailId = `sm-act-tl-${idx}`;

      const stepsHtml = group.steps.map(step => {
        const stepData = step.tos.length && step.tos[0].step_data ? step.tos[0].step_data : null;
        const stepDate = stepData ? stepData.completed_at : null;
        return `
          <div class="sm-timeline-step-row">
            <span class="sm-timeline-label">Step</span>
            ${step.stepName ? `<span class="sm-timeline-step-name">${smEsc(step.stepName)}</span>` : '<span class="sm-timeline-step-name">—</span>'}
            ${stepDate ? `<span class="sm-timeline-step-date">${smFmtDate(stepDate)}</span>` : ''}
            ${stepData && stepData.entered_later ? `<span class="sm-entered-later" title="Entered ${smEsc(smFmtDate(stepData.entered_at))}">Entered later</span>` : ''}
          </div>`;
      }).join('');

      // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
      entry.innerHTML = `
        <div class="sm-timeline-dot-col" aria-hidden="true">
          <div class="sm-timeline-dot"></div>
          ${!isLast ? '<div class="sm-timeline-line"></div>' : ''}
        </div>
        <div class="sm-timeline-content">
          <div class="sm-timeline-meta">
            <span class="sm-timeline-label">Process</span>
            <span class="sm-timeline-process">${smEsc(group.processName)}</span>
            ${group.executionDate ? `<span class="sm-timeline-date">${smFmtDate(group.executionDate)}</span>` : ''}
          </div>
          ${stepsHtml ? `<div class="sm-timeline-steps-list">${stepsHtml}</div>` : ''}
          ${group.operator ? `<div class="sm-timeline-operator">
            <span class="sm-timeline-label">Completed by</span>
            <span>${smEsc(group.operator)}</span>
          </div>` : ''}
          <button class="sm-timeline-expand-btn" aria-expanded="false" aria-controls="${detailId}">Details ›</button>
          <div class="sm-timeline-detail" id="${detailId}" hidden></div>
        </div>
      `;

      const detailDiv = entry.querySelector(`#${detailId}`);
      if (group.steps.some(s => s.tos.length)) {
        group.steps.forEach(step => {
          if (!step.tos.length) return;
          const section = document.createElement('div');
          section.className = 'sm-tl-step-section';
          if (step.stepName) {
            const hdr = document.createElement('div');
            hdr.className = 'sm-tl-step-header';
            hdr.textContent = step.stepName;
            section.appendChild(hdr);
          }
          const lbl = document.createElement('div');
          lbl.className = 'sm-tl-io-label sm-tl-io-label--out';
          lbl.textContent = 'Produced';
          section.appendChild(lbl);
          const grid2 = document.createElement('div');
          grid2.className = 'sm-tl-detail-grid';
          const labels = smProducedLabels(step.tos);
          step.tos.forEach(item => {
            grid2.appendChild(smBuildItemCard(item, smTypeClass(item.inventory_type), false, group, {
              ...smRecordedOutputOptions(item), displayName: labels.get(item.id),
            }));
          });
          section.appendChild(grid2);
          detailDiv.appendChild(section);
        });
      } else {
        detailDiv.innerHTML = '<div class="sm-findings-empty" style="padding:8px 0">No items recorded.</div>';
      }

      entry.querySelector('.sm-timeline-expand-btn').addEventListener('click', function () {
        const detail = document.getElementById(detailId);
        const isOpen = !detail.hidden;
        detail.hidden = isOpen;
        this.setAttribute('aria-expanded', String(!isOpen));
        this.textContent = isOpen ? 'Details ›' : 'Hide ‹';
      });

      tl.appendChild(entry);
    });

    return tl;
  }

  function smBuildActivityExecutionCard(exec) {
    const proc = allProcesses.find(p => p.id === exec.process_id);
    const procName = proc ? proc.name : (exec.process_name || 'Unknown Process');
    const operator = exec.completed_by || null;
    const date = exec.started_at || exec.created_at;
    const stepCount = (exec.execution_steps || []).length;
    const statusLabel = { completed: 'Done', in_progress: 'In progress', pending: 'Pending', failed: 'Failed' }[exec.status] || exec.status || '';

    const card = document.createElement('div');
    card.className = 'sm-browse-card sm-browse-card--activity';
    // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
    card.innerHTML = `
      <div class="sm-browse-card__header">
        <span class="sm-browse-card__type-label">${smEsc(statusLabel)}</span>
      </div>
      <div class="sm-browse-card__name">${smEsc(procName)}</div>
      ${date ? `<div class="sm-browse-card__meta">${smFmtDate(date)}</div>` : ''}
      ${operator ? `<div class="sm-browse-card__meta sm-browse-card__meta--muted">${smEsc(operator)}</div>` : ''}
      ${stepCount ? `<div class="sm-browse-card__meta sm-browse-card__meta--muted">${stepCount} step${stepCount !== 1 ? 's' : ''}</div>` : ''}
    `;

    card.addEventListener('click', (e) => {
      if (e.target.closest('.sm-story-btn')) return;
      smRenderActivityLog([exec], { type: 'activity', label: procName });
      const input = document.getElementById('sm-search-input');
      if (input) { input.value = procName; filterQuery = procName; }
      smShowSearchClear();
      smSetControlsVisible(true);
    });

    if (exec.id) {
      const storyBtn = document.createElement('button');
      storyBtn.type = 'button';
      storyBtn.className = 'sm-story-btn';
      storyBtn.textContent = 'Audit history';
      storyBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        smOpenStoryPanel(exec.id, procName, 'execution');
      });
      card.appendChild(storyBtn);
    }

    return card;
  }

  function smBrowseEmpty(msg) {
    return `<div class="sm-browse-empty">${smEsc(msg)}</div>`;
  }

  /* ── All-entity activity feed ────────────────────────────── */
  const _SM_ENTITY_BADGE = {
    inventory_item: { label: 'Inventory', cls: 'sm-act-badge--inventory' },
    process:        { label: 'Process',   cls: 'sm-act-badge--process' },
    execution:      { label: 'Execution', cls: 'sm-act-badge--execution' },
    user:           { label: 'User',      cls: 'sm-act-badge--user' },
    org:            { label: 'Settings',  cls: 'sm-act-badge--org' },
  };

  function smBuildActivityFeed(events) {
    const feed = document.createElement('div');
    feed.className = 'sm-act-feed';

    events.forEach((ev, idx) => {
      const isLast = idx === events.length - 1;
      const entry = document.createElement('div');
      entry.className = 'sm-act-entry' + (isLast ? ' sm-act-entry--last' : '');

      const badge = _SM_ENTITY_BADGE[ev.entity_type] || { label: ev.entity_type, cls: '' };
      const hasDiff = ev.diff_rows && ev.diff_rows.length;
      const diffId = `sm-act-diff-${idx}`;

      let diffHtml = '';
      if (hasDiff) {
        const rows = ev.diff_rows.map(r => {
          let rh = `<span class="sm-story-diff__label">${smEsc(r.label)}</span>`;
          if (r.before != null) rh += `<span class="sm-story-diff__before">${smEsc(r.before)}</span>`;
          if (r.before != null && r.after != null) rh += `<span class="sm-story-diff__arrow">→</span>`;
          if (r.after != null) rh += `<span class="sm-story-diff__after">${smEsc(r.after)}</span>`;
          return `<li class="sm-story-diff__row">${rh}</li>`;
        }).join('');
        diffHtml = `<ul class="sm-story-diff sm-act-diff" id="${diffId}" hidden>${rows}</ul>`;
      }

      // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
      entry.innerHTML = `
        <div class="sm-act-entry__dot-col" aria-hidden="true">
          <div class="sm-act-entry__dot"></div>
          ${!isLast ? '<div class="sm-act-entry__line"></div>' : ''}
        </div>
        <div class="sm-act-entry__body">
          <div class="sm-act-entry__header">
            <span class="sm-act-badge ${badge.cls}">${smEsc(badge.label)}</span>
            <span class="sm-act-entry__summary">${smEsc(ev.summary || ev.event_type)}</span>
            ${hasDiff ? `<button class="sm-act-entry__expand" aria-expanded="false" aria-controls="${diffId}">Details ›</button>` : ''}
            <button class="sm-act-entry__history sm-act-clear-btn" data-entity-id="${smEsc(ev.entity_id || '')}" data-entity-type="${smEsc(ev.entity_type || '')}" data-entity-name="${smEsc(ev.summary || ev.event_type)}">Audit history</button>
          </div>
          ${diffHtml}
          <div class="sm-act-entry__footer">
            ${ev.actor ? `<span class="sm-act-entry__actor">${smEsc(ev.actor)}</span>` : ''}
            <span class="sm-act-entry__time">${ev.at ? smFmtDate(ev.at) : ''}</span>
          </div>
        </div>
      `;

      if (hasDiff) {
        const expandBtn = entry.querySelector('.sm-act-entry__expand');
        const diffEl = entry.querySelector(`#${diffId}`);
        if (expandBtn && diffEl) {
          expandBtn.addEventListener('click', () => {
            const open = !diffEl.hidden;
            diffEl.hidden = open;
            expandBtn.setAttribute('aria-expanded', String(!open));
            expandBtn.textContent = open ? 'Details ›' : 'Hide ‹';
          });
        }
      }

      const historyBtn = entry.querySelector('.sm-act-entry__history');
      if (historyBtn) {
        historyBtn.addEventListener('click', () => {
          const eid = historyBtn.dataset.entityId;
          const etype = historyBtn.dataset.entityType;
          const ename = historyBtn.dataset.entityName;
          if (eid && etype) smOpenStoryPanel(eid, ename, etype);
        });
      }

      feed.appendChild(entry);
    });

    return feed;
  }

  /* ── Trace: call API then render ────────────────────────── */
  async function smTraceItem(itemId, itemName, itemBatch, isBackward) {
    tracedItemId = itemId;
    tracedItemName = itemName;
    tracedItemBatch = itemBatch || '';
    showWastage = false;
    smSetWastageChip(false);
    smShowAreaLoading();
    smSetControlsVisible(true);

    if (temporalAsOf) {
      return smRunTemporalTrace(itemId, itemName);
    }

    try {
      // The unified graph traces both upstream and downstream so any clicked item
      // can show its source batches, production steps, and FIFO-linked sales.
      const endpoint = `/api/core/inventory/trace-graph/${itemId}`;
      const res = await fetch(endpoint, { headers: smCsrfHeader() });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      smRenderTrace(data);
    } catch (err) {
      console.error('[sourcemap] trace failed', err);
      const area = document.getElementById('sm-trace-area');
      if (area) area.innerHTML = smEmptyState('Trace failed. Please try again.');
    }
  }

  async function smRunTemporalTrace(itemId, itemName) {
    smShowAreaLoading();
    try {
      // nosemgrep: raw-fetch-post -- X-CSRFToken already attached via smCsrfHeader()
      const res = await fetch('/api/core/sourcemap/trace', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...smCsrfHeader() },
        body: JSON.stringify({ root_type: 'inventory_item', root_id: itemId, as_of: temporalAsOf, depth: 5 }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      smRenderTemporalTrace(data, itemName);
    } catch (err) {
      console.error('[sourcemap] temporal trace failed', err);
      const area = document.getElementById('sm-trace-area');
      if (area) area.innerHTML = smEmptyState('Temporal trace failed. Please try again.');
    }
  }

  function smRenderTemporalTrace(result, rootName) {
    const area = document.getElementById('sm-trace-area');
    if (!area) return;
    area.innerHTML = '';

    const asOfDate = result.as_of ? new Date(result.as_of).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' }) : '?';
    const nodes = result.nodes || [];
    const edges = result.edges || [];
    const story = result.story || [];

    // Banner
    const banner = document.createElement('div');
    banner.className = 'sm-temporal-banner';
    // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
    banner.innerHTML = `<span class="sm-temporal-banner__icon">⏱</span> Showing provenance as of <strong>${smEsc(asOfDate)}</strong> — not current state`;
    area.appendChild(banner);

    if (!nodes.length) {
      // nosemgrep: insertadjacenthtml -- audited: smEmptyState() only ever receives a static string literal here
      area.insertAdjacentHTML('beforeend', smEmptyState('No provenance data recorded before this date.'));
      return;
    }

    // Node cards
    const grid = document.createElement('div');
    grid.className = 'sm-temporal-grid';
    nodes.forEach(node => {
      const s = node.state || {};
      const card = document.createElement('div');
      card.className = 'sm-temporal-node' + (node.is_root ? ' sm-temporal-node--root' : '');
      const typeLabel = { raw_material: 'Raw', work_in_progress: 'WIP', final_product: 'Final' }[s.inventory_type] || (node.type || '');
      const qty = s.quantity != null ? `${s.quantity}${s.unit ? ' ' + s.unit : ''}` : null;
      // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
      card.innerHTML = `
        <div class="sm-temporal-node__type">${smEsc(typeLabel)}</div>
        <div class="sm-temporal-node__name">${smEsc(s.name || node.id)}</div>
        ${qty ? `<div class="sm-temporal-node__qty">${smEsc(qty)}</div>` : ''}
        ${node.is_root ? '<div class="sm-temporal-node__root-tag">Root</div>' : ''}
      `;
      grid.appendChild(card);
    });
    area.appendChild(grid);

    // Connections summary
    if (edges.length) {
      const connEl = document.createElement('div');
      connEl.className = 'sm-temporal-conn';
      connEl.textContent = `${edges.length} connection${edges.length !== 1 ? 's' : ''} recorded before this date`;
      area.appendChild(connEl);
    }

    // Event timeline
    if (story.length) {
      const tl = document.createElement('div');
      tl.className = 'sm-temporal-timeline';
      const tlTitle = document.createElement('div');
      tlTitle.className = 'sm-temporal-timeline__title';
      tlTitle.textContent = 'Events up to this date';
      tl.appendChild(tlTitle);
      const ol = document.createElement('ol');
      ol.className = 'pl-story-timeline';
      story.slice().reverse().forEach(ev => {
        const li = document.createElement('li');
        li.className = 'pl-story-timeline__item';
        const atStr = ev.at ? new Date(ev.at).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' }) : '';
        // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
        li.innerHTML = `
          <span class="pl-story-timeline__dot"></span>
          <div class="pl-story-timeline__content">
            <span class="pl-story-timeline__text">${smEsc(ev.summary || ev.event_type)}</span>
            ${ev.actor ? `<span class="pl-story-timeline__actor">${smEsc(ev.actor)}</span>` : ''}
          </div>
          <span class="pl-story-timeline__time">${smEsc(atStr)}</span>
        `;
        ol.appendChild(li);
      });
      tl.appendChild(ol);
      area.appendChild(tl);
    }
  }

  function smClearTrace() {
    tracedItemId = null;
    tracedItemName = '';
    tracedItemBatch = '';
    lastTraceResult = null;
    temporalAsOf = '';
    showWastage = false;
    smSetWastageChip(false);
    const tClr = document.getElementById('sm-temporal-clear');
    const tDate = document.getElementById('sm-temporal-date');
    if (tClr) tClr.style.display = 'none';
    if (tDate) tDate.value = '';
    const input = document.getElementById('sm-search-input');
    if (input) { input.value = ''; filterQuery = ''; }
    smHideSearchClear();
    smRenderBrowseGrid();
    smClearTable();
    const recallWrap = document.getElementById('sm-recall-wrap');
    if (recallWrap) { recallWrap.style.display = 'none'; recallWrap.innerHTML = ''; }
  }

  /* ── Show/hide controls bar ─────────────────────────────── */
  function smSetControlsVisible(visible) {
    const bar = document.getElementById('sm-controls');
    if (bar) bar.style.display = visible ? '' : 'none';
  }

  /* ── Render: dispatch by view ────────────────────────────── */
  function smRenderTrace(traceResult) {
    lastTraceResult = traceResult;
    const area = document.getElementById('sm-trace-area');
    if (!area) return;
    area.innerHTML = '';

    const allItems = traceResult.all_items || [];
    const connections = traceResult.connections || [];
    const sales = allItems.filter(item => item.node_type === 'sale');
    const productionConnections = connections.filter(connection => connection.edge_type !== 'sale');
    // raw_material = forward trace root; traced_item = backward trace root
    const tracedItem = traceResult.raw_material || traceResult.traced_item || allItems[0];

    if (!tracedItem) {
      area.innerHTML = smEmptyState('No items found for this trace.');
      return;
    }

    const groups = productionConnections.length ? smBuildExecutionGroups(allItems, productionConnections) : [];

    const rawCountMap = new Map();
    groups.forEach(g => g.raws.forEach(r => rawCountMap.set(r.id, (rawCountMap.get(r.id) || 0) + 1)));
    const sharedSourceIds = new Set([...rawCountMap.entries()].filter(([, c]) => c > 1).map(([id]) => id));

    const saleEdges = connections.filter(connection => connection.edge_type === 'sale');
    const recall = smBuildRecallScope(tracedItem, allItems, productionConnections, sales, saleEdges, traceResult.recall_start_item_ids || []);
    // Recall has its own summary line and export; its header carries the same figures.
    area.appendChild(smBuildImpactHeader(tracedItem, groups, currentView === 'recall' ? null : recall));

    // Plan 1.3: opening stock was counted at go-live, so the trace starts there.
    const opening = allItems.filter(item => item && item.extra_data && item.extra_data.opening_stock);
    if (opening.length) {
      const asOf = opening[0].extra_data.opening_as_of;
      const note = document.createElement('p');
      note.className = 'sm-opening-note';
      note.textContent = 'Opening stock' + (asOf ? ' counted at go-live on ' + new Date(asOf).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' }) : ' counted at go-live') +
        '. History before then wasn\'t recorded; production and sales from that date on are traced.';
      area.appendChild(note);
    }

    if (!productionConnections.length && !sales.length) {
      const lone = document.createElement('div');
      lone.className = 'sm-lone-item';
      lone.appendChild(smBuildItemCard(tracedItem, smTypeClass(tracedItem.inventory_type), false, null));
      area.appendChild(lone);
      if (currentView === 'table') smUpdateTraceTable(allItems, [], tracedItem.id);
      return;
    }

    if (currentView === 'timeline') {
      area.appendChild(smRenderTimeline(groups, sharedSourceIds));
    } else if (currentView === 'map') {
      area.appendChild(smRenderLineage(allItems, connections, tracedItem));
    } else if (currentView === 'recall') {
      const recallWrap = document.getElementById('sm-recall-wrap');
      if (recallWrap) {
        recallWrap.style.display = 'block';
        smRenderRecall(recallWrap, tracedItem, groups, recall, traceResult.recall_origin_invoice || '');
      }
    }
    // The map already ends in a customers column.
    if (currentView === 'timeline' && sales.length) area.appendChild(smBuildSalesTerminal(sales));

    if (currentView === 'table') smUpdateTraceTable(allItems, connections, tracedItem.id);
  }

  /* ── Impact header ─────────────────────────────────────── */
  function smBuildImpactHeader(tracedItem, groups, recall) {
    const div = document.createElement('div');
    div.className = 'sm-impact-header';

    const typeClass = smTypeClass(tracedItem.inventory_type);
    const tracedBatch = tracedItem.batch_id || tracedItem.supplier_batch_number;

    const top = document.createElement('div');
    top.className = 'sm-impact-header__top';
    const name = document.createElement('div');
    name.className = 'sm-impact-header__name';
    const badge = document.createElement('span');
    badge.className = `sm-type-badge sm-type-badge--${typeClass}`;
    badge.textContent = smTypeLabelShort(tracedItem.inventory_type);
    const title = document.createElement('span');
    title.className = 'sm-impact-header__item-name';
    title.textContent = tracedItem.name || 'Unknown item';
    name.append(badge, title);
    if (tracedBatch) {
      const batch = document.createElement('span');
      batch.className = 'sm-impact-header__batch';
      batch.textContent = `Batch ${tracedBatch}`;
      name.appendChild(batch);
    }
    const back = document.createElement('button');
    back.type = 'button';
    back.className = 'sm-trace-clear';
    back.textContent = '← Back to browse';
    back.addEventListener('click', smClearTrace);
    top.append(name, back);
    div.appendChild(top);

    // The figures a recall is judged on, up front rather than only on the Recall tab.
    const sales = (recall && recall.sales) || [];
    const finals = (recall && recall.finalItems) || [];
    const findingCount = smCountFindingsForTrace(groups);
    const figures = [];
    if (recall && groups.length) figures.push({ label: groups.length === 1 ? 'Batch' : 'Batches', value: String(groups.length) });
    if (finals.length || sales.length) {
      figures.push({ label: 'Sold', value: sales.length ? smRecallQuantitySummary(sales, 'recall_quantity') : 'None' });
      figures.push({ label: 'Customers', value: String(smRecallUniqueCustomerCount(sales)) });
    }
    if (finals.length) figures.push({ label: 'On hand', value: smRecallQuantitySummary(finals, 'quantity') });
    if (recall && findingCount) figures.push({ label: findingCount === 1 ? 'Finding' : 'Findings', value: String(findingCount), warn: true });
    if (figures.length) {
      const list = document.createElement('dl');
      list.className = 'sm-impact-figures';
      figures.forEach(figure => {
        const cell = document.createElement('div');
        cell.className = 'sm-impact-figure' + (figure.warn ? ' sm-impact-figure--warn' : '');
        const dt = document.createElement('dt');
        dt.textContent = figure.label;
        const dd = document.createElement('dd');
        dd.textContent = figure.value;
        cell.append(dt, dd);
        list.appendChild(cell);
      });
      div.appendChild(list);
    }
    return div;
  }

  function smCountFindingsForTrace(groups) {
    const ids = new Set();
    groups.forEach(g => [...g.raws, ...g.wips, ...g.finals].forEach(it => ids.add(it.id)));
    return [...ids].filter(id => smIsCheckNeeded(id)).length;
  }

  /* ── Timeline view ──────────────────────────────────────── */
  function smRenderTimeline(groups, sharedSourceIds) {
    const container = document.createElement('div');
    container.className = 'sm-timeline';

    if (!groups.length) {
      container.innerHTML = '<div class="sm-timeline-empty">No execution history found for this item.</div>';
      return container;
    }

    groups.forEach((group, idx) => {
      const isLast = idx === groups.length - 1;
      const entry = document.createElement('div');
      entry.className = 'sm-timeline-entry' + (isLast ? ' sm-timeline-entry--last' : '');

      const detailId = `sm-tl-detail-${idx}`;

      // Step rows: step name + completion date + "traced here" indicator (no inline IN/OUT tag lists)
      const stepsHtml = group.steps.map(step => {
        // "traced here" = the step where the traced item was consumed (froms) or produced (tos)
        const isTracedHere = tracedItemId && (
          step.froms.some(i => i.id === tracedItemId) || step.tos.some(i => i.id === tracedItemId)
        );
        const stepData = step.tos.length && step.tos[0].step_data ? step.tos[0].step_data : null;
        const stepDate = stepData ? stepData.completed_at : null;
        return `
          <div class="sm-timeline-step-row">
            <span class="sm-timeline-label">Step</span>
            ${step.stepName ? `<span class="sm-timeline-step-name">${smEsc(step.stepName)}</span>` : ''}
            ${stepDate ? `<span class="sm-timeline-step-date">${smFmtDate(stepDate)}</span>` : ''}
            ${stepData && stepData.entered_later ? `<span class="sm-entered-later" title="Entered ${smEsc(smFmtDate(stepData.entered_at))}">Entered later</span>` : ''}
            ${isTracedHere ? '<span class="sm-tl-traced-here">traced here</span>' : ''}
          </div>`;
      }).join('');

      // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
      entry.innerHTML = `
        <div class="sm-timeline-dot-col" aria-hidden="true">
          <div class="sm-timeline-dot"></div>
          ${!isLast ? '<div class="sm-timeline-line"></div>' : ''}
        </div>
        <div class="sm-timeline-content">
          <div class="sm-timeline-meta">
            <span class="sm-timeline-label">Process</span>
            <span class="sm-timeline-process">${smEsc(group.processName)}</span>
          </div>
          ${stepsHtml ? `<div class="sm-timeline-steps-list">${stepsHtml}</div>` : ''}
          ${group.operator ? `<div class="sm-timeline-operator">
            <span class="sm-timeline-label">Completed by</span>
            <span>${smEsc(group.operator)}</span>
          </div>` : ''}
          <button class="sm-timeline-expand-btn" aria-expanded="false" aria-controls="${detailId}">Details ›</button>
          <div class="sm-timeline-detail" id="${detailId}" hidden></div>
        </div>
      `;

      // Build detail organised by step (preserves click handlers via real DOM nodes)
      const detailDiv = entry.querySelector(`#${detailId}`);
      const hasStepData = group.steps.some(s => s.froms.length || s.tos.length);

      if (hasStepData) {
        group.steps.forEach(step => {
          if (!step.froms.length && !step.tos.length) return;

          const section = document.createElement('div');
          section.className = 'sm-tl-step-section';

          if (step.stepName) {
            const hdr = document.createElement('div');
            hdr.className = 'sm-tl-step-header';
            hdr.textContent = step.stepName;
            section.appendChild(hdr);
          }

          // step_data for the consuming step lives on the produced (tos) items
          const consumingStepData = step.tos.length ? step.tos[0].step_data : null;

          const addSubSection = (items, labelText, tagClass, getCardOptions) => {
            if (!items.length) return;
            const lbl = document.createElement('div');
            lbl.className = `sm-tl-io-label ${tagClass}`;
            lbl.textContent = labelText;
            section.appendChild(lbl);
            const grid = document.createElement('div');
            grid.className = 'sm-tl-detail-grid';
            items.forEach(item => {
              const cardOptions = getCardOptions ? getCardOptions(item) : {};
              grid.appendChild(smBuildItemCard(item, smTypeClass(item.inventory_type), sharedSourceIds.has(item.id), group, cardOptions));
            });
            section.appendChild(grid);
          };

          // Consumed: look up qty in the consuming step's actual_inputs by inventory_item_id
          addSubSection(step.froms, 'Consumed', 'sm-tl-io-label--in', item => {
            if (!consumingStepData || !consumingStepData.actual_inputs) return null;
            const inp = consumingStepData.actual_inputs.find(i => i.inventory_item_id === item.id);
            return { historicalQty: inp ? `${smFmtQty(inp.quantity)}${inp.unit ? ' ' + inp.unit : ''}`.trim() : null };
          });

          // Produced: the quantity the trace API matched to this item by output id
          const producedLabels = smProducedLabels(step.tos);
          addSubSection(step.tos, 'Produced', 'sm-tl-io-label--out', item => ({
            ...smRecordedOutputOptions(item), displayName: producedLabels.get(item.id),
          }));

          detailDiv.appendChild(section);
        });
      } else {
        // Fallback: flat list when no step data available
        const grid = document.createElement('div');
        grid.className = 'sm-tl-detail-grid';
        [...group.raws, ...group.wips, ...group.finals].forEach(item => {
          grid.appendChild(smBuildItemCard(item, smTypeClass(item.inventory_type), sharedSourceIds.has(item.id), group));
        });
        detailDiv.appendChild(grid);
      }

      entry.querySelector('.sm-timeline-expand-btn').addEventListener('click', function () {
        const detail = document.getElementById(detailId);
        const isOpen = !detail.hidden;
        detail.hidden = isOpen;
        this.setAttribute('aria-expanded', String(!isOpen));
        this.textContent = isOpen ? 'Details ›' : 'Hide ‹';
      });

      container.appendChild(entry);
    });

    return container;
  }

  /* ── Map view (vertical CSS tree) ──────────────────────── */
  /* Map view: a left-to-right lineage graph. Columns are ranks (the longest path from a
     source lot), so every lot sits to the right of everything it was made from, with the
     customers each finished lot was sold to as the last column. */
  function smRenderLineage(allItems, connections, tracedItem) {
    const wrap = document.createElement('div');
    wrap.className = 'sm-lineage';
    const canvas = document.createElement('div');
    canvas.className = 'sm-lineage__canvas';
    wrap.appendChild(canvas);

    const items = allItems.filter(item => item && item.node_type !== 'sale');
    const sales = allItems.filter(item => item && item.node_type === 'sale');
    const itemById = new Map(items.map(item => [item.id, item]));
    const seenEdges = new Set();
    const edges = [];
    function addEdge(from, to) {
      const key = from + '>' + to;
      if (from === to || seenEdges.has(key)) return;
      seenEdges.add(key);
      edges.push({ from, to });
    }
    connections.forEach(conn => {
      if (conn.edge_type !== 'sale' && itemById.has(conn.from_id) && itemById.has(conn.to_id)) addEdge(conn.from_id, conn.to_id);
    });

    // Longest-path ranks. Bounded passes, so a malformed (cyclic) trace still terminates.
    const rank = new Map(items.map(item => [item.id, 0]));
    for (let pass = 0; pass < items.length; pass++) {
      let moved = false;
      edges.forEach(edge => {
        if (rank.get(edge.to) < rank.get(edge.from) + 1) { rank.set(edge.to, rank.get(edge.from) + 1); moved = true; }
      });
      if (!moved) break;
    }
    const lastRank = items.reduce((max, item) => Math.max(max, rank.get(item.id)), 0);

    // One node per customer, however many invoices they hold.
    const salesById = new Map(sales.map(sale => [sale.id, sale]));
    const customers = new Map();
    function customerKey(sale) {
      const name = (sale.customer_name || sale.store_name || '').trim();
      return 'customer:' + (sale.customer_id || (name ? name.toLowerCase() : 'unknown'));
    }
    connections.forEach(conn => {
      if (conn.edge_type !== 'sale' || !itemById.has(conn.from_id)) return;
      const sale = salesById.get(conn.to_id);
      if (!sale) return;
      const key = customerKey(sale);
      if (!customers.has(key)) {
        customers.set(key, {
          id: key,
          name: (sale.customer_name || sale.store_name || '').trim() || 'Customer not recorded',
          lines: [],
          invoices: new Set(),
          hasContact: false,
        });
      }
      const customer = customers.get(key);
      customer.lines.push({ unit: sale.unit, quantity: conn.quantity != null ? conn.quantity : sale.quantity });
      customer.invoices.add(sale.invoice_number || sale.xero_invoice_id || sale.id);
      customer.hasContact = customer.hasContact || !!(sale.customer_phone || sale.customer_email);
      addEdge(conn.from_id, key);
    });

    const incoming = new Map();
    const outgoing = new Map();
    edges.forEach(edge => {
      if (!incoming.has(edge.to)) incoming.set(edge.to, []);
      if (!outgoing.has(edge.from)) outgoing.set(edge.from, []);
      incoming.get(edge.to).push(edge.from);
      outgoing.get(edge.from).push(edge.to);
    });

    // Order each column by where its inputs sit in the column before, to keep edges from crossing.
    const position = new Map();
    function ordered(nodes) {
      const scored = nodes.map(node => {
        const from = (incoming.get(node.id) || []).map(id => position.get(id)).filter(value => value != null);
        // A source lot has no inputs; put the ones used latest lowest, so their long edges run under the graph.
        const uses = (outgoing.get(node.id) || []).map(id => rank.has(id) ? rank.get(id) : lastRank + 1);
        return {
          node,
          score: from.length ? from.reduce((sum, value) => sum + value, 0) / from.length : Infinity,
          firstUse: uses.length ? Math.min(...uses) : lastRank + 2,
        };
      });
      scored.sort((x, y) => (x.score === y.score ? 0 : x.score - y.score) || (x.firstUse - y.firstUse) ||
        String(x.node.name || '').localeCompare(String(y.node.name || '')));
      scored.forEach((entry, index) => position.set(entry.node.id, index));
      return scored.map(entry => entry.node);
    }

    const columns = [];
    for (let r = 0; r <= lastRank; r++) {
      const nodes = ordered(items.filter(item => rank.get(item.id) === r));
      if (!nodes.length) continue;
      const stepNames = new Set(nodes.map(item => item.source_step_name || ''));
      let title;
      if (nodes.every(item => item.inventory_type === 'raw_material')) title = nodes.length === 1 ? 'Source lot' : 'Source lots';
      else if (stepNames.size === 1 && !stepNames.has('')) title = [...stepNames][0];
      else if (nodes.every(item => item.inventory_type === 'final_product')) title = 'Finished';
      else title = 'In production';
      columns.push({ title, nodes, kind: 'item' });
    }
    if (customers.size) {
      columns.push({ title: customers.size === 1 ? 'Customer' : 'Customers', nodes: ordered([...customers.values()]), kind: 'customer' });
    }

    const nodeEls = new Map();
    const strip = document.createElement('div');
    strip.className = 'sm-lineage__columns';
    columns.forEach(column => {
      const col = document.createElement('section');
      col.className = 'sm-lineage__column';
      const heading = document.createElement('h3');
      heading.className = 'sm-lineage__title';
      heading.textContent = column.title;
      const count = document.createElement('span');
      count.textContent = String(column.nodes.length);
      heading.appendChild(count);
      col.appendChild(heading);
      column.nodes.forEach(node => {
        const el = column.kind === 'customer' ? smBuildLineageCustomer(node) : smBuildLineageNode(node, tracedItem);
        el.dataset.lineageId = node.id;
        nodeEls.set(node.id, el);
        col.appendChild(el);
      });
      strip.appendChild(col);
    });

    const SVG_NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', 'sm-lineage__edges');
    svg.setAttribute('aria-hidden', 'true');
    const paths = edges.filter(edge => nodeEls.has(edge.from) && nodeEls.has(edge.to)).map(edge => {
      const path = document.createElementNS(SVG_NS, 'path');
      path.setAttribute('class', 'sm-lineage__edge');
      svg.appendChild(path);
      return { edge, path };
    });
    canvas.append(svg, strip);
    // Columns share the card's width until they would get too narrow to read; then the map scrolls sideways.
    const narrow = window.matchMedia && window.matchMedia('(max-width: 767px)').matches;
    canvas.style.minWidth = (columns.length * (narrow ? 188 : 168) + (columns.length - 1) * (narrow ? 40 : 48)) + 'px';

    function draw() {
      if (!canvas.isConnected) return;
      const box = canvas.getBoundingClientRect();
      svg.setAttribute('width', String(canvas.scrollWidth));
      svg.setAttribute('height', String(canvas.scrollHeight));
      paths.forEach(({ edge, path }) => {
        const from = nodeEls.get(edge.from).getBoundingClientRect();
        const to = nodeEls.get(edge.to).getBoundingClientRect();
        const x1 = from.right - box.left, y1 = from.top + from.height / 2 - box.top;
        const x2 = to.left - box.left, y2 = to.top + to.height / 2 - box.top;
        const bend = Math.max(24, (x2 - x1) / 2);
        path.setAttribute('d', `M${x1},${y1} C${x1 + bend},${y1} ${x2 - bend},${y2} ${x2},${y2}`);
      });
    }
    if (window.ResizeObserver) new ResizeObserver(draw).observe(canvas);
    requestAnimationFrame(draw);

    // Pointing at a lot lights up everything upstream and downstream of it.
    function related(id) {
      const set = new Set([id]);
      [incoming, outgoing].forEach(direction => {
        const pending = [id];
        while (pending.length) {
          (direction.get(pending.pop()) || []).forEach(next => {
            if (!set.has(next)) { set.add(next); pending.push(next); }
          });
        }
      });
      return set;
    }
    function focus(id) {
      const keep = id ? related(id) : null;
      wrap.classList.toggle('sm-lineage--focused', !!keep);
      nodeEls.forEach((el, nodeId) => el.classList.toggle('is-related', !!keep && keep.has(nodeId)));
      paths.forEach(({ edge, path }) => path.classList.toggle('is-related', !!keep && keep.has(edge.from) && keep.has(edge.to)));
    }
    nodeEls.forEach((el, id) => {
      el.addEventListener('mouseenter', () => focus(id));
      el.addEventListener('mouseleave', () => focus(null));
      el.addEventListener('focus', () => focus(id));
      el.addEventListener('blur', () => focus(null));
    });
    return wrap;
  }

  function smLineageLine(className, text) {
    const span = document.createElement('span');
    span.className = className;
    span.textContent = text;
    return span;
  }

  function smBuildLineageNode(item, tracedItem) {
    const type = smTypeClass(item.inventory_type);
    const isTraced = !!tracedItem && item.id === tracedItem.id;
    const check = smIsCheckNeeded(item.id);
    const node = document.createElement('button');
    node.type = 'button';
    node.className = `sm-lineage__node sm-lineage__node--${type}` + (isTraced ? ' sm-lineage__node--traced' : '') + (check ? ' sm-lineage__node--check' : '');
    const kind = smLineageLine('sm-lineage__kind', smTypeLabelShort(item.inventory_type));
    kind.prepend(smLineageLine('sm-lineage__dot', ''));
    if (isTraced) kind.appendChild(smLineageLine('sm-lineage__tag', 'Traced'));
    node.appendChild(kind);
    node.appendChild(smLineageLine('sm-lineage__name', item.name || 'Unknown item'));
    const batch = item.batch_id || item.supplier_batch_number;
    const meta = [batch ? 'Batch ' + batch : '', item.quantity != null ? smFmtQty(item.quantity) + (item.unit ? ' ' + item.unit : '') : '']
      .filter(Boolean).join(' · ');
    if (meta) node.appendChild(smLineageLine('sm-lineage__meta', meta));
    if (item.inventory_type === 'raw_material' && item.supplier) node.appendChild(smLineageLine('sm-lineage__meta', item.supplier));
    if (check) node.appendChild(smLineageLine('sm-lineage__flag', smGetCheckReason(item.id) || 'Check needed'));
    node.addEventListener('click', () => smOpenStoryPanel(item.id, item.name || 'Item', 'inventory_item'));
    return node;
  }

  function smBuildLineageCustomer(customer) {
    const node = document.createElement('div');
    node.className = 'sm-lineage__node sm-lineage__node--customer';
    node.tabIndex = 0;
    const kind = smLineageLine('sm-lineage__kind', 'Customer');
    kind.prepend(smLineageLine('sm-lineage__dot', ''));
    node.appendChild(kind);
    node.appendChild(smLineageLine('sm-lineage__name', customer.name));
    const invoices = customer.invoices.size;
    node.appendChild(smLineageLine('sm-lineage__meta',
      smRecallQuantitySummary(customer.lines, 'quantity') + ' · ' + invoices + (invoices === 1 ? ' invoice' : ' invoices')));
    if (!customer.hasContact) node.appendChild(smLineageLine('sm-lineage__flag', 'No contact details'));
    return node;
  }

  /* ── Build execution groups ─────────────────────────────── */
  function smBuildExecutionGroups(allItems, connections) {
    const itemMap = new Map(allItems.map(it => [it.id, it]));
    // Preserve all_items order so we can sort steps chronologically
    const itemOrder = new Map(allItems.map((it, i) => [it.id, i]));

    const execMap = new Map();
    connections.forEach(conn => {
      const eid = conn.execution_id;
      if (!execMap.has(eid)) execMap.set(eid, { connections: [], itemIds: new Set() });
      const g = execMap.get(eid);
      g.connections.push(conn);
      if (conn.from_id) g.itemIds.add(conn.from_id);
      if (conn.to_id) g.itemIds.add(conn.to_id);
    });

    const groups = [];
    execMap.forEach((g, eid) => {
      const exec = allExecutions.find(e => e.id === eid) || null;
      const process = exec ? allProcesses.find(p => p.id === exec.process_id) : null;
      const items = [...g.itemIds].map(id => itemMap.get(id)).filter(Boolean);

      // Steps are derived from items: each non-raw item carries source_execution_id + source_step_name
      // Group produced items by the step that created them within this execution
      const stepMap = new Map();
      items.forEach(item => {
        if (item.source_execution_id !== eid) return;
        const key = item.source_step_name || '';
        if (!stepMap.has(key)) stepMap.set(key, { stepName: item.source_step_name || '', toIds: new Set(), fromIds: new Set() });
        stepMap.get(key).toIds.add(item.id);
      });

      // Sort steps by earliest produced item position in all_items (creation order)
      const steps = [...stepMap.values()]
        .map(s => ({
          stepName: s.stepName,
          tos:   [...s.toIds].map(id => itemMap.get(id)).filter(Boolean),
          froms: [], // derived below from step order — avoids synthetic connection noise
        }))
        .sort((a, b) => {
          const aMin = Math.min(...a.tos.map(i => itemOrder.get(i.id) ?? Infinity));
          const bMin = Math.min(...b.tos.map(i => itemOrder.get(i.id) ?? Infinity));
          return aMin - bMin;
        });

      // Derive froms from step order: step[0] consumes external inputs; step[N] consumes step[N-1]'s outputs.
      // This removes synthetic raw→item edges that would otherwise appear as spurious inputs to every step.
      const producedInExec = new Set(steps.flatMap(s => s.tos.map(i => i.id)));
      steps.forEach((step, i) => {
        step.froms = i === 0
          ? items.filter(it => !producedInExec.has(it.id))   // items not produced by any step here
          : [...steps[i - 1].tos];                            // previous step's outputs
      });

      groups.push({
        executionId: eid,
        exec,
        processId: exec ? exec.process_id : null,
        processName: process ? process.name : (exec ? (exec.process_name || 'Unknown Process') : 'Unknown Process'),
        executionDate: exec ? (exec.created_at || exec.started_at || null) : null,
        operator: exec ? (exec.completed_by || exec.created_by || null) : null,
        raws:   items.filter(it => it.inventory_type === 'raw_material'),
        wips:   items.filter(it => it.inventory_type === 'work_in_progress'),
        finals: items.filter(it => it.inventory_type === 'final_product'),
        connections: g.connections,
        steps,
      });
    });

    groups.sort((a, b) => {
      if (!a.executionDate) return 1;
      if (!b.executionDate) return -1;
      return new Date(a.executionDate) - new Date(b.executionDate);
    });

    return groups;
  }

  /* ── Recorded output quantity (by output id, never by name) ─ */
  // The trace API matches each produced item to the step's recorded output row by the
  // output id (step_data.recorded_output). Looking it up by name here showed another
  // output's quantity when two outputs shared a name, and nothing after a rename.
  // A record with no output id (older records, Library stock) is shown as not linked,
  // never guessed by name (wb NAMEID-SOURCEMAP-HISTORY).
  function smRecordedOutputOptions(item) {
    const rec = item && item.step_data ? item.step_data.recorded_output : null;
    if (!rec) return { historicalQty: null };
    if (!rec.matched) return { historicalQty: null, recordedUnmatched: true };
    return { historicalQty: `${smFmtQty(rec.quantity)}${rec.unit ? ' ' + rec.unit : ''}`.trim() };
  }

  // Display labels for one step's produced items: the name, with "(1 of 2)" when two
  // items share it, so a person can tell them apart. Keyed by item id; display only.
  function smProducedLabels(items) {
    const totals = new Map();
    items.forEach(item => totals.set(item.name || '', (totals.get(item.name || '') || 0) + 1));
    const seen = new Map();
    const labels = new Map();
    items.forEach(item => {
      const name = item.name || '';
      const total = totals.get(name);
      if (total < 2) return;
      seen.set(name, (seen.get(name) || 0) + 1);
      labels.set(item.id, `${name || 'Unnamed'} (${seen.get(name)} of ${total})`);
    });
    return labels;
  }

  /* ── Item card (used in timeline detail) ────────────────── */
  function smBuildItemCard(item, type, isShared, execGroup, options) {
    const { historicalQty = null, recordedUnmatched = false, displayName = null } = options || {};
    const card = document.createElement('div');
    card.className = `sm-item-card sm-item-card--${type}${smIsCheckNeeded(item.id) ? ' sm-item-card--check' : ''}`;
    card.dataset.itemId = item.id;

    const currentQty = item.quantity != null ? `${smFmtQty(item.quantity)}${item.unit ? ' ' + item.unit : ''}` : null;
    // Unmatched: say it's current stock, so it can't be read as a recorded quantity.
    const displayQty = historicalQty !== null ? historicalQty
      : (recordedUnmatched && currentQty ? `${currentQty} in stock` : currentQty);
    const qty = displayQty;
    // batch_id (production batch, from the step's "Batch number" compliance/traceability
    // prompt) takes precedence over supplier_batch_number (raw-material supplier lot code)
    // when both happen to be set on historical/imported data.
    const displayBatch = item.batch_id || item.supplier_batch_number;
    const batch = displayBatch ? `Batch ${displayBatch}` : null;
    const summary = [batch, displayQty].filter(Boolean).join(' · ');

    const pills = [];
    if (isShared) pills.push('<span class="sm-shared-pill">shared source</span>');
    if (smIsCheckNeeded(item.id)) pills.push('<span class="sm-check-pill">⚠ check needed</span>');

    const checkReason = smGetCheckReason(item.id);
    const today = new Date();
    const expiry = item.expiry_date ? new Date(item.expiry_date) : null;
    const isExpired = expiry && expiry < today;

    // Rich detail rows — all human language labels
    const rows = [];
    if (item.inventory_type) rows.push(['Type', smTypeLabel(item.inventory_type), false]);
    if (item.supplier) rows.push(['Supplier', item.supplier, false]);
    if (displayBatch) rows.push(['Batch number', displayBatch, false]);
    if (historicalQty !== null) {
      rows.push(['Recorded qty', historicalQty, false]);
      if (currentQty && currentQty !== historicalQty) rows.push(['Current stock', currentQty, false]);
    } else if (recordedUnmatched) {
      rows.push(['Recorded qty', 'Not linked to a step output', false]);
      if (currentQty) rows.push(['Current stock', currentQty, false]);
    } else if (currentQty) {
      rows.push(['Quantity', currentQty, false]);
    }
    if (item.purchase_date) rows.push(['Purchase date', smFmtDate(item.purchase_date), false]);
    if (item.expiry_date) rows.push(['Expiry date', smFmtDate(item.expiry_date), isExpired]);
    if (item.ready_date) rows.push(['Ready date', smFmtDate(item.ready_date), false]);
    if (item.notes) rows.push(['Notes', item.notes, false]);
    if (item.process_name) rows.push(['Produced in', item.process_name, false]);
    if (item.created_at) rows.push(['Date added', smFmtDate(item.created_at), false]);

    // Execution-level context if available
    if (execGroup) {
      if (execGroup.operator) rows.push(['Completed by', execGroup.operator, false]);
      if (execGroup.executionDate) rows.push(['Execution date', smFmtDate(execGroup.executionDate), false]);
    }

    // Check reason
    if (checkReason) rows.push(['Check reason', checkReason, true]);

    // Any other org-defined execution prompt answers for the step that produced this item
    // (e.g. a custom compliance field) — everything except the reserved Batch number /
    // Evidence prompts, which get their own dedicated treatment above / elsewhere.
    const customPrompts = item.custom_prompts || (item.extra_data && item.extra_data.custom_prompts) || {};
    Object.keys(customPrompts).forEach((label) => {
      const value = customPrompts[label];
      if (value === null || value === undefined || value === '') return;
      rows.push([label, Array.isArray(value) ? value.join(', ') : value, false]);
    });

    const detailGridHtml = rows.map(([label, value, isWarn]) =>
      `<dt class="sm-detail-label">${smEsc(label)}</dt>
       <dd class="sm-detail-value${isWarn ? ' sm-detail-value--warn' : ''}">${smEsc(String(value || '—'))}</dd>`
    ).join('');

    // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
    card.innerHTML = `
      <div class="sm-item-card__header">
        <span class="sm-item-card__name">${smEsc(displayName || item.name || item.expired_raw_material_name || 'Unnamed')}</span>
        <span class="sm-type-badge sm-type-badge--${type}">${smTypeLabelShort(item.inventory_type)}</span>
      </div>
      ${summary ? `<div class="sm-item-card__summary">${smEsc(summary)}</div>` : ''}
      ${pills.length ? `<div class="sm-item-card__pills">${pills.join('')}</div>` : ''}
      <button class="sm-item-card__toggle" tabindex="-1" aria-hidden="true">
        <i class="sm-item-card__toggle-icon">›</i> Details
      </button>
      <div class="sm-item-card__detail">
        <dl class="sm-detail-grid">${detailGridHtml}</dl>
      </div>
    `;

    card.addEventListener('click', (e) => {
      if (e.target.closest('.sm-story-btn')) return;
      card.classList.toggle('sm-item-card--expanded');
    });

    if (item.id) {
      const storyBtn = document.createElement('button');
      storyBtn.type = 'button';
      storyBtn.className = 'sm-story-btn';
      storyBtn.textContent = 'Audit history';
      storyBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        smOpenStoryPanel(item.id, item.name || 'Item', 'inventory_item');
      });
      card.appendChild(storyBtn);
    }

    return card;
  }

  /* ── Entity story panel (slide-in drawer) ───────────────── */
  let _smStoryEvents = [];
  let _smStoryAsc = true;

  function smEnsureStoryPanel() {
    let panel = document.getElementById('sm-story-panel');
    if (panel) return panel;
    panel = document.createElement('div');
    panel.id = 'sm-story-panel';
    panel.className = 'sm-story-panel';
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-modal', 'false');
    panel.setAttribute('aria-label', 'Audit history');
    // nosemgrep: innerhtml-template-literal -- audited: static markup only, no dynamic interpolation
    panel.innerHTML = `
      <div class="sm-story-panel__header">
        <span class="sm-story-panel__title" id="sm-story-panel-title"></span>
        <button class="sm-story-panel__sort" id="sm-story-panel-sort" type="button">↑ Oldest first</button>
        <button class="sm-story-panel__close" id="sm-story-panel-close" aria-label="Close">×</button>
      </div>
      <div class="sm-story-panel__body" id="sm-story-panel-body">
        <div class="sm-loading">Loading…</div>
      </div>
    `;
    document.body.appendChild(panel);
    document.getElementById('sm-story-panel-close').addEventListener('click', smCloseStoryPanel);
    document.getElementById('sm-story-panel-sort').addEventListener('click', function () {
      _smStoryAsc = !_smStoryAsc;
      this.textContent = _smStoryAsc ? '↑ Oldest first' : '↓ Newest first';
      _smRenderStoryBody();
    });
    panel.addEventListener('click', (e) => e.stopPropagation());
    return panel;
  }

  function _smStoryDiffBlock(diffRows) {
    if (!diffRows || !diffRows.length) return null;
    const ul = document.createElement('ul');
    ul.className = 'sm-story-diff';
    diffRows.forEach((r) => {
      const li = document.createElement('li');
      li.className = 'sm-story-diff__row';
      let html = `<span class="sm-story-diff__label">${smEsc(r.label)}</span>`;
      if (r.before != null) {
        html += `<span class="sm-story-diff__before">${smEsc(r.before)}</span>`;
      }
      if (r.before != null && r.after != null) {
        html += `<span class="sm-story-diff__arrow">→</span>`;
      }
      if (r.after != null) {
        html += `<span class="sm-story-diff__after">${smEsc(r.after)}</span>`;
      }
      li.innerHTML = html;
      ul.appendChild(li);
    });
    return ul;
  }

  function _smRenderStoryBody() {
    const body = document.getElementById('sm-story-panel-body');
    if (!body) return;
    const events = _smStoryAsc ? _smStoryEvents : _smStoryEvents.slice().reverse();
    const ol = document.createElement('ol');
    ol.className = 'sm-story-timeline';
    events.forEach((ev) => {
      const li = document.createElement('li');
      li.className = 'sm-story-timeline__item';

      const dot = document.createElement('span');
      dot.className = 'sm-story-timeline__dot';

      const content = document.createElement('div');
      content.className = 'sm-story-timeline__content';

      const text = document.createElement('span');
      text.className = 'sm-story-timeline__text';
      text.textContent = ev.summary || ev.event_type;
      content.appendChild(text);

      const diffEl = _smStoryDiffBlock(ev.diff_rows);
      if (diffEl) content.appendChild(diffEl);

      if (ev.actor) {
        const actor = document.createElement('span');
        actor.className = 'sm-story-timeline__actor';
        actor.textContent = ev.actor;
        content.appendChild(actor);
      }

      const time = document.createElement('span');
      time.className = 'sm-story-timeline__time';
      time.textContent = ev.at ? new Date(ev.at).toLocaleString(undefined, { day: 'numeric', month: 'short', year: 'numeric', hour: 'numeric', minute: '2-digit' }) : '';

      li.appendChild(dot);
      li.appendChild(content);
      li.appendChild(time);
      ol.appendChild(li);
    });
    body.innerHTML = '';
    body.appendChild(ol);
  }

  function smOpenStoryPanel(itemId, itemName, entityType) {
    entityType = entityType || 'inventory_item';
    const panel = smEnsureStoryPanel();
    const title = document.getElementById('sm-story-panel-title');
    const body = document.getElementById('sm-story-panel-body');
    const sortBtn = document.getElementById('sm-story-panel-sort');
    if (title) title.textContent = itemName;
    if (body) body.innerHTML = '<div class="sm-loading">Loading…</div>';
    _smStoryEvents = [];
    _smStoryAsc = true;
    if (sortBtn) sortBtn.textContent = '↑ Oldest first';
    panel.classList.add('sm-story-panel--open');
    document.body.classList.add('sm-story-panel-active');

    fetch(`/api/core/entities/${encodeURIComponent(entityType)}/${encodeURIComponent(itemId)}/story`, { credentials: 'same-origin' })
      .then((r) => r.json())
      .then((data) => {
        if (!body) return;
        _smStoryEvents = data.events || [];
        if (!_smStoryEvents.length) {
          body.innerHTML = '<p class="sm-story-panel__empty">No history recorded yet.</p>';
          return;
        }
        _smRenderStoryBody();
      })
      .catch(() => {
        if (body) body.innerHTML = '<p class="sm-story-panel__empty">Could not load history.</p>';
      });
  }

  function smCloseStoryPanel() {
    const panel = document.getElementById('sm-story-panel');
    if (panel) panel.classList.remove('sm-story-panel--open');
    document.body.classList.remove('sm-story-panel-active');
  }

  /* ── Wastage view ───────────────────────────────────────── */
  async function smShowWastageView() {
    const inline = document.getElementById('sm-wastage-inline');
    if (inline) inline.innerHTML = '<div class="sm-loading">Loading…</div>';
    try {
      const data = await CoreAPI.getWastageRecords();
      smRenderWastage(data.wastage_records || data.wastage || []);
    } catch (err) {
      console.error('[sourcemap] wastage load failed', err);
    }
  }

  function smRenderWastage(records) {
    const area = document.getElementById('sm-wastage-inline');
    if (!area) return;
    area.innerHTML = '';

    if (!records.length) {
      area.innerHTML = smEmptyState('No wastage records found.');
      return;
    }

    // Group by calendar day (records arrive newest-first from API)
    const byDay = [];
    const dayMap = {};
    records.forEach(r => {
      const day = r.recorded_at ? smFmtDate(r.recorded_at) : 'Unknown date';
      if (!dayMap[day]) { dayMap[day] = []; byDay.push({ day, entries: dayMap[day] }); }
      dayMap[day].push(r);
    });

    const wrap = document.createElement('div');
    wrap.className = 'sm-wastage-log';

    const hdr = document.createElement('div');
    hdr.className = 'sm-wastage-log__header';
    hdr.textContent = `Wastage log — ${records.length} record${records.length !== 1 ? 's' : ''}`;
    wrap.appendChild(hdr);

    byDay.forEach(({ day, entries }) => {
      const dayEl = document.createElement('div');
      dayEl.className = 'sm-wastage-day';
      // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
      dayEl.innerHTML = `<div class="sm-wastage-day__label">${smEsc(day)}</div>`;

      entries.forEach(r => {
        const itemName = r.item_name || r.inventory_item_name || r.name || 'Unknown item';
        const qty = r.quantity_wasted != null ? `${smFmtQty(r.quantity_wasted)} ${r.unit || ''}`.trim() : '—';
        const who = r.recorded_by || 'Unknown operator';
        const time = smFmtTime(r.recorded_at);

        const entry = document.createElement('div');
        entry.className = 'sm-wastage-entry';
        const reasonText = r.reason || null;
        // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
        entry.innerHTML = `
          <div class="sm-wastage-entry__main">
            <span class="sm-wastage-entry__name">${smEsc(itemName)}</span>
            <span class="sm-wastage-entry__qty">−${smEsc(qty)}</span>
          </div>
          ${reasonText ? `<div class="sm-wastage-entry__reason">${smEsc(reasonText)}</div>` : ''}
          <div class="sm-wastage-entry__meta">
            <span class="sm-wastage-entry__who">
              <svg xmlns="http://www.w3.org/2000/svg" width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>
              ${smEsc(who)}
            </span>
            <span class="sm-wastage-entry__time">${smEsc(time)}</span>
            ${r.inventory_item_id ? `<button class="sm-wastage-entry__trace" data-id="${smEsc(r.inventory_item_id)}" title="Trace this item">Trace ↗</button>` : ''}
          </div>
        `;

        if (r.inventory_item_id) {
          entry.querySelector('.sm-wastage-entry__trace').addEventListener('click', e => {
            e.stopPropagation();
            smTraceItem(r.inventory_item_id, itemName);
          });
        }

        dayEl.appendChild(entry);
      });

      wrap.appendChild(dayEl);
    });

    area.appendChild(wrap);
  }

  /* ── System findings ────────────────────────────────────── */
  async function smLoadFindings() {
    try {
      const [expiredRes, untrackedRes, expiryRes, readyRes] = await Promise.all([
        CoreAPI.getExpiredMaterials().catch(() => ({})),
        CoreAPI.getUntrackedItems().catch(() => ({})),
        fetch('/api/core/inventory/output-expiry', { headers: smCsrfHeader() }).then(r => r.json()).catch(() => ({})),
        CoreAPI.getOutputReadyDate().catch(() => ({})),
      ]);

      findingsData.expired = [...(expiredRes.expired_raw_materials || []), ...(expiredRes.impacted_items || [])];
      findingsData.untracked = untrackedRes.untracked_items || [];
      findingsData.expiry = expiryRes.output_expiry_items || [];
      findingsData.ready = readyRes.output_ready_date_items || readyRes.ready_date_items || [];

      // The browse-grid "check needed" badge (smIsCheckNeeded / smCheckReason) reads
      // checkNeededData; this is now the only place the expired/untracked sets are
      // fetched, so keep it in sync and repaint the grid so the badges appear.
      checkNeededData = {
        expired_raw_materials: expiredRes.expired_raw_materials || [],
        impacted_items: expiredRes.impacted_items || [],
        connections: expiredRes.connections || [],
        untracked_items: untrackedRes.untracked_items || [],
      };
      if (!tracedItemId && !showWastage) {
        const grid = document.querySelector('.sm-browse-grid');
        if (grid) smRefreshBrowseCards(grid);
      }
    } catch (err) {
      console.error('[sourcemap] findings load failed', err);
    }

    smUpdateFindingsBadges();
    smRenderFindings();
  }

  function smUpdateFindingsBadges() {
    const counts = {
      all: findingsData.expired.length + findingsData.untracked.length + findingsData.expiry.length + findingsData.ready.length,
      expired: findingsData.expired.length,
      untracked: findingsData.untracked.length,
      expiry: findingsData.expiry.length,
      ready: findingsData.ready.length,
    };

    Object.entries(counts).forEach(([key, count]) => {
      const badge = document.getElementById(`sm-findings-badge-${key}`);
      if (!badge) return;
      badge.textContent = count;
      badge.classList.toggle('sm-findings-badge--alert', count > 0);
    });
  }

  function smSwitchFindingsTab(tab) {
    currentFindingsTab = tab;
    document.querySelectorAll('.sm-findings-tab').forEach(btn => {
      btn.classList.toggle('sm-findings-tab--active', btn.dataset.tab === tab);
      btn.setAttribute('aria-selected', btn.dataset.tab === tab ? 'true' : 'false');
    });
    smRenderFindings();
  }

  function smRenderFindings() {
    const list = document.getElementById('sm-findings-list');
    if (!list) return;

    let items = currentFindingsTab === 'all'
      ? [
          ...findingsData.expired.map(it => ({ ...it, _category: 'expired' })),
          ...findingsData.untracked.map(it => ({ ...it, _category: 'untracked' })),
          ...findingsData.expiry.map(it => ({ ...it, _category: 'expiry' })),
          ...findingsData.ready.map(it => ({ ...it, _category: 'ready' })),
        ]
      : (findingsData[currentFindingsTab] || []).map(it => ({ ...it, _category: currentFindingsTab }));

    if (!items.length) {
      list.innerHTML = '<div class="sm-findings-empty">No findings in this category.</div>';
      return;
    }

    list.innerHTML = '';
    items.forEach(item => {
      const name = item.name || item.expired_raw_material_name || item.inventory_item_name || 'Unknown item';
      const itemId = item.id || item.inventory_item_id;
      const reason = smFindingReason(item);

      const card = document.createElement('div');
      card.className = 'sm-finding-card';
      // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
      card.innerHTML = `
        <div class="sm-finding-card__body">
          <div class="sm-finding-card__name">${smEsc(name)}</div>
          ${reason ? `<div class="sm-finding-card__reason">${smEsc(reason)}</div>` : ''}
        </div>
        <button class="sm-finding-trace-btn" aria-label="Trace ${smEsc(name)}">Trace ↗</button>
      `;

      card.querySelector('.sm-finding-trace-btn').addEventListener('click', () => {
        if (!itemId) return;
        const entry = allInventory.find(i => i.id === itemId) || allOutOfStockRawMaterials.find(i => i.id === itemId);
        smTraceItem(itemId, name, entry ? entry.supplier_batch_number : '', false);
        const input = document.getElementById('sm-search-input');
        if (input) input.value = name;
        smShowSearchClear();
      });

      list.appendChild(card);
    });
  }

  function smFindingReason(item) {
    if (item._category === 'expired') {
      if (item.expired_raw_material_name) return `Made with expired: ${item.expired_raw_material_name}`;
      if (item.expiry_date) return `Expired ${smFmtDate(item.expiry_date)}`;
      return 'Expired raw material';
    }
    if (item._category === 'untracked') return item.check_reason || 'Untracked — reconciliation required';
    if (item._category === 'expiry') return item.message || 'Custom output expiry reached';
    if (item._category === 'ready') return item.message || 'Output not yet ready';
    return item.reason || '';
  }

  /* ── Table view ─────────────────────────────────────────── */
  function smBuildSalesTerminal(sales) {
    const section = document.createElement('section');
    section.className = 'sm-sales-terminal';
    const heading = document.createElement('div');
    heading.className = 'sm-sales-terminal__heading';
    heading.textContent = 'Sales';
    section.appendChild(heading);
    sales.forEach(sale => {
      const row = document.createElement('div');
      row.className = 'sm-sales-terminal__row';
      const title = document.createElement('strong');
      title.textContent = sale.name || 'Sale';
      const meta = document.createElement('span');
      const invoice = sale.invoice_number || sale.xero_invoice_id || 'Xero invoice';
      const customer = sale.customer_name ? ' · ' + sale.customer_name : '';
      const saleDate = sale.sale_date ? ' · ' + smFmtDate(sale.sale_date) : '';
      // Plan 1.1: a pre-sale (filled from a batch made after the invoice) is normal; say so.
      const flags = [sale.presold ? 'pre-sold' : '', sale.match_status === 'pending_review' ? 'awaiting review' : '']
        .filter(Boolean).join(', ');
      meta.textContent = invoice + customer + saleDate + (flags ? ' · ' + flags : '');
      row.append(title, meta);
      section.appendChild(row);
    });
    return section;
  }

  /* Recall is deliberately tabular: one row per production execution, grouped by
     workflow, so an auditor can follow the selected lot through its actual hand-offs
     and then see every linked customer sale without reading a graph. */
  function smBuildRecallScope(root, items, productionEdges, sales, saleEdges, startIds = []) {
    const itemById = new Map(items.filter(item => item.node_type !== 'sale').map(item => [item.id, item]));
    const outgoing = new Map();
    productionEdges.forEach(edge => {
      if (!outgoing.has(edge.from_id)) outgoing.set(edge.from_id, []);
      outgoing.get(edge.from_id).push(edge.to_id);
    });
    const reachable = new Set([root.id, ...startIds]);
    const pending = [...reachable];
    while (pending.length) {
      (outgoing.get(pending.pop()) || []).forEach(id => {
        if (!reachable.has(id)) { reachable.add(id); pending.push(id); }
      });
    }
    const finalItems = [...reachable]
      .map(id => itemById.get(id))
      .filter(item => item && item.inventory_type === 'final_product');
    if (root.inventory_type === 'final_product' && !finalItems.some(item => item.id === root.id)) finalItems.push(root);
    const finalIds = new Set(finalItems.map(item => item.id));
    const salesById = new Map(sales.map(sale => [sale.id, sale]));
    const allocated = new Map();
    saleEdges.forEach(edge => {
      if (!finalIds.has(edge.from_id)) return;
      const sale = salesById.get(edge.to_id);
      if (!sale) return;
      const qty = Number(edge.quantity || 0);
      const source = itemById.get(edge.from_id);
      const producedAt = (source && source.step_data && source.step_data.completed_at) || (source && source.created_at);
      const preSold = !!(sale.sale_date && producedAt && sale.sale_date.slice(0, 10) < producedAt.slice(0, 10));
      const row = allocated.get(sale.id) || { ...sale, recall_quantity: 0, pre_sold: false, trace_item_ids: [] };
      row.recall_quantity += Number.isFinite(qty) ? qty : 0;
      row.pre_sold = row.pre_sold || preSold;
      if (!row.trace_item_ids.includes(edge.from_id)) row.trace_item_ids.push(edge.from_id);
      allocated.set(sale.id, row);
    });
    return { finalItems, sales: [...allocated.values()] };
  }

  function smRecallQuantitySummary(items, quantityKey) {
    const byUnit = new Map();
    items.forEach(item => {
      const qty = Number(item[quantityKey] || 0);
      if (!Number.isFinite(qty) || qty <= 0) return;
      const unit = item.unit || 'units';
      byUnit.set(unit, (byUnit.get(unit) || 0) + qty);
    });
    return [...byUnit.entries()].map(([unit, qty]) => `${smFmtQty(qty)} ${unit}`).join(', ') || `0 ${items[0]?.unit || 'units'}`;
  }

  function smRecallUniqueCustomerCount(sales) {
    return new Set(sales.map(sale => {
      const name = (sale.customer_name || sale.store_name || '').trim().toLowerCase();
      return sale.customer_id || (name ? 'name:' + name : null);
    }).filter(Boolean)).size;
  }

  function smRecallCustomerCountText(sales) {
    const count = smRecallUniqueCustomerCount(sales);
    const unknownLines = sales.filter(sale => !sale.customer_id && !(sale.customer_name || sale.store_name || '').trim()).length;
    const parts = [`${count} ${count === 1 ? 'customer' : 'customers'}`];
    if (unknownLines) parts.push(`${unknownLines} sale${unknownLines === 1 ? '' : 's'} without customer details`);
    return parts.join(' · ');
  }

  function smRecallExportBaseName(root) {
    const batch = root.batch_id || root.supplier_batch_number || root.id || 'batch';
    return `recall-${String(batch).replace(/[^a-z0-9_-]+/gi, '-')}`;
  }

  function smRecallPromptData(root) {
    const extra = root.extra_data || {};
    return Object.assign({}, extra, extra.execution_prompts || {}, extra.custom_prompts || {}, root.custom_prompts || {});
  }

  function smRecallMeasurement(root, pattern) {
    const entry = Object.entries(smRecallPromptData(root)).find(([label, value]) => pattern.test(label) && value != null && value !== '');
    return entry ? String(entry[1]).trim().replace(/\s*%$/, '') : null;
  }

  function smCsvCell(value) {
    let text = String(value == null ? '' : value);
    if (/^[=+\-@\t\r]/.test(text)) text = "'" + text;
    return '"' + text.replace(/"/g, '""') + '"';
  }

  function smExportRecallCsv(root, sales, groups, finalItems) {
    const abv = smRecallMeasurement(root, /\babv\b/i);
    const bottled = smRecallMeasurement(root, /(?:bottl(?:ed|ing)?[_ ]date|date[_ ]bottl(?:ed|ing)?)/i);
    const rows = [
      ['Product', root.name || ''],
      ['Batch ID', root.batch_id || root.supplier_batch_number || ''],
      ['ABV', abv ? `${abv}%` : 'Not recorded'],
      ['Bottling date', bottled ? smFmtDate(bottled) : 'Not recorded'],
      ['Sold', smRecallQuantitySummary(sales, 'recall_quantity')],
      ['Customers', smRecallCustomerCountText(sales)],
      ['On hand', smRecallQuantitySummary(finalItems, 'quantity')],
      [],
      ['Customer', 'Quantity allocated', 'Unit', 'Invoices', 'Sale dates', 'Primary contact', 'Phone', 'Email', 'Address', 'Pre-sold'],
    ];
    smAggregateRecallCustomers(sales).forEach(customer => rows.push([
      customer.name, customer.quantity, customer.unit, [...customer.invoices].join(', '), [...customer.dates].join(', '),
      customer.primary, customer.phone, customer.email, customer.address, customer.preSold ? 'Yes' : 'No',
    ]));
    rows.push([], ['Production workflow', 'Execution date', 'Step', 'Output batches', 'Completed at']);
    groups.forEach(group => group.steps.forEach(step => {
      const outputs = [...new Set(step.tos.map(item => item.batch_id || item.supplier_batch_number).filter(Boolean))];
      const when = step.tos.find(item => item.step_data && item.step_data.completed_at);
      rows.push([group.processName, group.executionDate ? smFmtDate(group.executionDate) : '', step.stepName, outputs.join(', '), when ? smFmtDate(when.step_data.completed_at) : '']);
    }));
    const blob = new Blob(['\ufeff' + rows.map(row => row.map(smCsvCell).join(',')).join('\r\n')], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = smRecallExportBaseName(root) + '.csv';
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function smRenderRecall(wrap, root, groups, recall, originInvoice = '') {
    const sales = recall.sales;
    wrap.innerHTML = '';
    // Import and correlation fields are useful to the importer, but do not
    // identify a physical lot to a customer or auditor. Keep them out of the
    // recall view rather than exposing internal implementation identifiers.
    const internalMetadataKeys = new Set([
      'inventory_audit_history', 'execution_trace', 'variable_inputs', 'variable_output',
      'import_ref', 'producing_process_id', 'trade_id',
      'supplier_batch_number_disambiguated',
    ]);
    const abv = smRecallMeasurement(root, /\babv\b/i);
    const bottlingDate = smRecallMeasurement(root, /(?:bottl(?:ed|ing)?[_ ]date|date[_ ]bottl(?:ed|ing)?)/i);
    const metadata = [
      ['ABV', abv ? `${abv}%` : 'Not recorded'],
      ['Bottling date', bottlingDate ? smFmtDate(bottlingDate) : 'Not recorded'],
      ['Supplier batch', root.supplier_batch_number],
      ['Internal batch', root.batch_id || (root.extra_data || {}).batch_number],
      ['Purchase date', root.purchase_date ? smFmtDate(root.purchase_date) : null],
      ['Expiry', root.expiry_date ? smFmtDate(root.expiry_date) : null],
    ];
    Object.entries(root.extra_data || {}).forEach(([key, value]) => {
      if (internalMetadataKeys.has(key)) return;
      if (value != null && typeof value !== 'object') metadata.push([key.replace(/_/g, ' '), String(value)]);
    });
    const meta = document.createElement('section');
    meta.className = 'sm-recall-meta';
    const banner = document.createElement('div');
    banner.className = 'sm-recall-header';
    const title = document.createElement('div');
    const product = document.createElement('h2');
    product.className = 'sm-recall-header__product';
    product.textContent = root.name || 'Recall report';
    const batch = document.createElement('p');
    batch.className = 'sm-recall-header__batch';
    batch.textContent = `Batch ${root.batch_id || root.supplier_batch_number || 'not recorded'}`;
    if (originInvoice) batch.textContent = `Started from invoice ${originInvoice} · ${batch.textContent}`;
    title.append(product, batch);
    const actions = document.createElement('div');
    actions.className = 'sm-recall-export-actions';
    const csvButton = document.createElement('button');
    csvButton.type = 'button'; csvButton.className = 'sm-act-filter-btn'; csvButton.textContent = 'Export CSV';
    csvButton.addEventListener('click', () => smExportRecallCsv(root, sales, groups, recall.finalItems));
    const pdfButton = document.createElement('button');
    pdfButton.type = 'button'; pdfButton.className = 'sm-act-filter-btn'; pdfButton.textContent = 'Print / Save PDF';
    pdfButton.addEventListener('click', () => window.print());
    actions.append(csvButton, pdfButton);
    banner.append(title, actions);
    wrap.appendChild(banner);

    const stats = document.createElement('p');
    stats.className = 'sm-recall-summary';
    const onHand = smRecallQuantitySummary(recall.finalItems, 'quantity');
    const sold = smRecallQuantitySummary(sales, 'recall_quantity');
    stats.textContent = `${sold} sold · ${smRecallCustomerCountText(sales)} · ${onHand} on hand`;
    wrap.appendChild(stats);

    const metaHeading = document.createElement('h2');
    metaHeading.textContent = 'Recall details';
    meta.appendChild(metaHeading);
    const metaList = document.createElement('dl');
    const recordedMetadata = metadata.filter(([, value]) => value);
    if (!recordedMetadata.length) {
      const empty = document.createElement('div');
      const emptyValue = document.createElement('dd');
      emptyValue.textContent = 'No additional lot metadata recorded.';
      empty.appendChild(emptyValue);
      metaList.appendChild(empty);
    } else {
      recordedMetadata.forEach(([label, value]) => {
        const entry = document.createElement('div');
        const term = document.createElement('dt');
        term.textContent = label;
        const detail = document.createElement('dd');
        detail.textContent = value;
        entry.append(term, detail);
        metaList.appendChild(entry);
      });
    }
    meta.appendChild(metaList);
    wrap.appendChild(meta);

    const byWorkflow = new Map();
    groups.forEach(group => {
      const name = group.processName || 'Unknown workflow';
      if (!byWorkflow.has(name)) byWorkflow.set(name, []);
      byWorkflow.get(name).push(group);
    });
    byWorkflow.forEach((workflowGroups, workflow) => {
      // Columns follow the workflow's own step order, so the terminal step is on the far
      // right. Step numbers come from the execution; a step with none keeps its arrival order.
      const stepNumberOf = (group, name) => {
        const recorded = ((group.exec && group.exec.execution_steps) || []).find(step => step.step_name === name);
        return recorded && recorded.step_number != null ? Number(recorded.step_number) : null;
      };
      const firstNumber = new Map();
      workflowGroups.forEach(group => group.steps.forEach(step => {
        const number = stepNumberOf(group, step.stepName);
        if (number != null) firstNumber.set(step.stepName, Math.min(firstNumber.get(step.stepName) ?? Infinity, number));
      }));
      const stepNames = [...new Set(workflowGroups.flatMap(group => group.steps.map(step => step.stepName).filter(Boolean)))]
        .sort((a, b) => (firstNumber.get(a) ?? Infinity) - (firstNumber.get(b) ?? Infinity));
      const terminalStep = stepNames[stepNames.length - 1];
      const batchCodeOf = item => item.batch_id || item.supplier_batch_number;
      const section = document.createElement('section');
      section.className = 'sm-recall-workflow';
      const heading = document.createElement('h2');
      heading.textContent = workflow;
      section.appendChild(heading);
      const table = document.createElement('table');
      table.className = 'sm-table sm-recall-table';
      const head = table.createTHead().insertRow();
      ['Batch code', ...stepNames].forEach(label => {
        const cell = document.createElement('th');
        cell.textContent = label;
        head.appendChild(cell);
      });
      const body = table.createTBody();
      workflowGroups.forEach(group => {
        const row = body.insertRow();
        // The batch code identifies the finished lot, so read it from the terminal step first.
        const terminal = group.steps.find(candidate => candidate.stepName === terminalStep);
        const codes = [...new Set((terminal ? terminal.tos : group.steps.flatMap(step => step.tos)).map(batchCodeOf).filter(Boolean))];
        row.insertCell().textContent = codes.join(', ') || '—';
        stepNames.forEach(name => {
          const step = group.steps.find(candidate => candidate.stepName === name);
          const cell = row.insertCell();
          if (!step) {
            cell.textContent = '—';
            return;
          }
          const outputs = [...new Set(step.tos.map(item => item.name).filter(Boolean))].join(', ');
          const output = document.createElement('span');
          output.textContent = outputs || 'Recorded';
          cell.appendChild(output);
          const when = step.tos[0]?.step_data?.completed_at;
          if (when) {
            const timestamp = document.createElement('small');
            timestamp.textContent = smFmtDate(when);
            cell.appendChild(timestamp);
          }
        });
      });
      section.appendChild(table);
      wrap.appendChild(section);
    });

    wrap.appendChild(smBuildRecallSales(sales));
  }

  /* Linked sales: the standard invoice-line table, or (recall mode) each unique
     customer once with the contact details recorded on their profile. */
  function smBuildRecallSales(sales) {
    const section = document.createElement('section');
    section.className = 'sm-recall-workflow sm-recall-sales';
    const header = document.createElement('div');
    header.className = 'sm-recall-sales__header';
    const heading = document.createElement('h2');
    heading.textContent = 'Linked sales';
    header.appendChild(heading);
    section.appendChild(header);
    if (!sales.length) {
      const empty = document.createElement('p');
      empty.textContent = 'No linked sales recorded.';
      section.appendChild(empty);
      return section;
    }

    const label = document.createElement('label');
    label.className = 'sm-switch';
    const toggle = document.createElement('input');
    toggle.type = 'checkbox';
    toggle.className = 'sm-switch__input';
    toggle.setAttribute('role', 'switch');
    toggle.checked = recallMode;
    const labelText = document.createElement('span');
    labelText.textContent = 'Recall mode';
    label.append(toggle, labelText);
    header.appendChild(label);

    const content = document.createElement('div');
    section.appendChild(content);
    const render = () => {
      content.replaceChildren(recallMode ? smBuildRecallCustomers(sales) : smBuildLinkedSalesTable(sales));
    };
    toggle.addEventListener('change', () => {
      recallMode = toggle.checked;
      render();
    });
    render();
    return section;
  }

  function smBuildLinkedSalesTable(sales) {
    const salesTable = document.createElement('table');
    salesTable.className = 'sm-table';
    const head = salesTable.createTHead().insertRow();
    ['Invoice', 'Store / customer', 'Date', 'Quantity allocated', 'Product', 'Status'].forEach(label => {
      const cell = document.createElement('th');
      cell.textContent = label;
      head.appendChild(cell);
    });
    const body = salesTable.createTBody();
    sales.forEach(sale => {
      const row = body.insertRow();
      const invoiceCell = row.insertCell();
      const invoice = sale.invoice_number || sale.xero_invoice_id || '—';
      invoiceCell.textContent = invoice;
      if (sale.trace_item_ids && sale.trace_item_ids.length) {
        const traceButton = document.createElement('button');
        traceButton.type = 'button';
        traceButton.className = 'sm-link-button';
        traceButton.textContent = 'Trace invoice';
        traceButton.setAttribute('aria-label', `Trace backward from invoice ${invoice}`);
        traceButton.addEventListener('click', () => smTraceRecallInvoice(sale));
        invoiceCell.appendChild(document.createTextNode(' '));
        invoiceCell.appendChild(traceButton);
      }
      [
        sale.customer_name || sale.store_name || '—',
        sale.sale_date ? smFmtDate(sale.sale_date) : '—',
        `${smFmtQty(sale.recall_quantity)} ${sale.unit || 'units'}`,
        sale.name || '—',
        sale.pre_sold ? 'Pre-sold' : '',
      ].forEach(value => {
        const cell = row.insertCell();
        cell.textContent = value;
      });
    });
    return salesTable;
  }

  async function smTraceRecallInvoice(sale) {
    if (sale.xero_invoice_id) return smTraceRecallInvoiceId(sale.xero_invoice_id);
    return smTraceRecallItems(sale.trace_item_ids || [], sale.invoice_number || 'not recorded');
  }

  async function smTraceRecallInvoiceId(invoiceId) {
    smShowAreaLoading();
    try {
      const response = await fetch(`/api/crm/invoices/${encodeURIComponent(invoiceId)}/trace-items`, { headers: smCsrfHeader() });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const invoice = await response.json();
      await smTraceRecallItems(invoice.inventory_item_ids || [], invoice.invoice_number || invoiceId);
    } catch (error) {
      console.error('[sourcemap] invoice lookup failed', error);
      const area = document.getElementById('sm-trace-area');
      if (area) area.innerHTML = smEmptyState('Invoice trace failed. Please try again.');
    }
  }

  async function smTraceRecallItems(sourceIds, invoice) {
    const itemIds = [...new Set(sourceIds)];
    if (!itemIds.length) {
      const area = document.getElementById('sm-trace-area');
      if (area) area.innerHTML = smEmptyState('No allocated stock is recorded for this invoice yet.');
      return;
    }
    smShowAreaLoading();
    smSetControlsVisible(true);
    try {
      const responses = await Promise.all(itemIds.map(async itemId => {
        const response = await fetch(`/api/core/inventory/trace-graph/${itemId}`, { headers: smCsrfHeader() });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      }));
      const itemMap = new Map();
      const edgeMap = new Map();
      responses.forEach(result => {
        (result.all_items || []).forEach(item => itemMap.set(item.id, item));
        (result.connections || []).forEach(edge => edgeMap.set([edge.from_id, edge.to_id, edge.execution_id, edge.edge_type].join('|'), edge));
      });
      const root = itemMap.get(itemIds[0]);
      if (!root) throw new Error('Invoice source item was not returned by the trace');
      tracedItemId = root.id;
      tracedItemName = root.name || '';
      tracedItemBatch = root.batch_id || root.supplier_batch_number || '';
      currentView = 'recall';
      document.querySelectorAll('.sm-view-btn').forEach(button => {
        button.classList.toggle('sm-view-btn--active', button.dataset.view === 'recall');
        button.setAttribute('aria-selected', button.dataset.view === 'recall' ? 'true' : 'false');
      });
      const result = {
        all_items: [...itemMap.values()],
        connections: [...edgeMap.values()],
        traced_item: root,
        recall_start_item_ids: itemIds,
        recall_origin_invoice: invoice,
      };
      lastTraceResult = result;
      smRenderTrace(result);
    } catch (error) {
      console.error('[sourcemap] invoice recall trace failed', error);
      const area = document.getElementById('sm-trace-area');
      if (area) area.innerHTML = smEmptyState('Invoice trace failed. Please try again.');
    }
  }

  /* One entry per customer, however many invoice lines they bought. Sales with no
     customer on record are kept together as one entry rather than dropped. */
  function smAggregateRecallCustomers(sales) {
    const byKey = new Map();
    sales.forEach(sale => {
      const name = (sale.customer_name || sale.store_name || '').trim();
      const key = sale.customer_id || (name ? 'name:' + name.toLowerCase() : 'unknown');
      if (!byKey.has(key)) {
        byKey.set(key, { name: name || 'Customer not recorded', primary: '', phone: '', email: '', address: '', quantities: new Map(), invoices: new Set(), dates: new Set(), preSold: false });
      }
      const customer = byKey.get(key);
      const unit = sale.unit || 'units';
      customer.quantities.set(unit, (customer.quantities.get(unit) || 0) + Number(sale.recall_quantity || 0));
      customer.primary = customer.primary || sale.customer_primary_contact || '';
      customer.phone = customer.phone || sale.customer_phone || '';
      customer.email = customer.email || sale.customer_email || '';
      customer.address = customer.address || sale.customer_address || '';
      customer.invoices.add(sale.invoice_number || sale.xero_invoice_id || 'Invoice not recorded');
      if (sale.sale_date) customer.dates.add(smFmtDate(sale.sale_date));
      customer.preSold = customer.preSold || sale.pre_sold;
    });
    return [...byKey.values()].map(customer => {
      const amounts = [...customer.quantities.entries()];
      customer.unit = amounts.length === 1 ? amounts[0][0] : 'mixed units';
      customer.quantity = amounts.map(([unit, qty]) => `${smFmtQty(qty)} ${unit}`).join(', ') || '0 units';
      return customer;
    }).sort((a, b) => a.name.localeCompare(b.name));
  }

  function smBuildRecallCustomers(sales) {
    const customers = smAggregateRecallCustomers(sales);
    const wrap = document.createElement('div');
    const note = document.createElement('p');
    note.className = 'sm-recall-sales__note';
    note.textContent = customers.length + ' unique customer' + (customers.length === 1 ? '' : 's') +
      ' across ' + sales.length + ' allocated invoice line' + (sales.length === 1 ? '' : 's') + '.';
    wrap.appendChild(note);
    const table = document.createElement('table');
    table.className = 'sm-table';
    const head = table.createTHead().insertRow();
    ['Customer', 'Quantity', 'Invoices', 'Sale dates', 'Primary contact', 'Phone', 'Email', 'Address', 'Contact warning', 'Sale timing'].forEach(label => {
      const cell = document.createElement('th');
      cell.textContent = label;
      head.appendChild(cell);
    });
    const body = table.createTBody();
    customers.forEach(customer => {
      const row = body.insertRow();
      const missing = [!customer.primary && 'Primary contact missing', !customer.phone && 'Phone missing', !customer.email && 'Email missing'].filter(Boolean).join('; ');
      if (missing) row.classList.add('sm-recall-customer--missing-contact');
      if (customer.preSold) row.classList.add('sm-recall-customer--pre-sold');
      [customer.name, customer.quantity, [...customer.invoices].join(', '), [...customer.dates].join(', '), customer.primary, customer.phone, customer.email, customer.address, missing, customer.preSold ? 'Includes pre-sold sale' : ''].forEach(value => {
        row.insertCell().textContent = value || '—';
      });
    });
    wrap.appendChild(table);
    return wrap;
  }

  /* Compact tree table: each material appears once, nested under its producing step. */
  function smUpdateTraceTable(items, connections, tracedRootId) {
    const wrap = document.getElementById('sm-table-wrap');
    const tbody = document.getElementById('sm-table-body');
    if (!wrap || !tbody || !items || !items.length) {
      if (wrap) wrap.style.display = 'none';
      return;
    }
    wrap.style.display = 'block';
    tbody.innerHTML = '';

    const itemMap = new Map(items.map(item => [item.id, item]));
    const inventoryItems = items.filter(item => item.node_type !== 'sale');
    const outgoing = new Map();
    const incomingInventory = new Set();
    connections.forEach(connection => {
      if (!itemMap.has(connection.from_id) || !itemMap.has(connection.to_id)) return;
      if (!outgoing.has(connection.from_id)) outgoing.set(connection.from_id, []);
      outgoing.get(connection.from_id).push(connection);
      if (itemMap.get(connection.to_id).node_type !== 'sale') incomingInventory.add(connection.to_id);
    });

    const appendCell = (row, value, className) => {
      const cell = document.createElement('td');
      if (className) cell.className = className;
      cell.textContent = value || '—';
      row.appendChild(cell);
      return cell;
    };
    const appendMaterial = (item, depth) => {
      const row = document.createElement('tr');
      row.className = 'sm-trace-row sm-trace-row--material';
      const trace = document.createElement('td');
      trace.className = 'sm-trace-row__item';
      trace.style.setProperty('--sm-trace-depth', String(depth));
      const badge = document.createElement('span');
      badge.className = 'sm-type-badge sm-type-badge--' + smTypeClass(item.inventory_type);
      badge.textContent = smTypeLabelShort(item.inventory_type);
      const name = document.createElement('span');
      name.textContent = item.name || 'Unnamed material';
      trace.append(badge, name);
      row.appendChild(trace);
      appendCell(row, item.source_step_name ? 'Produced at ' + item.source_step_name : 'Source material', 'sm-trace-row__detail');
      appendCell(row, item.batch_id || item.supplier_batch_number || '—');
      appendCell(row, item.quantity != null ? (smFmtQty(item.quantity) + ' ' + (item.unit || '')).trim() : '—');
      appendCell(row, item.supplier || '—');
      tbody.appendChild(row);
    };
    const appendStep = (child, depth) => {
      const row = document.createElement('tr');
      row.className = 'sm-trace-row sm-trace-row--step';
      const trace = document.createElement('td');
      trace.className = 'sm-trace-row__step';
      trace.style.setProperty('--sm-trace-depth', String(depth));
      trace.textContent = '↳ ' + (child.source_step_name || 'Production step');
      row.appendChild(trace);
      appendCell(row, child.process_name || 'Production');
      appendCell(row, '—');
      appendCell(row, '—');
      appendCell(row, '—');
      tbody.appendChild(row);
    };
    const appendSale = (sale, allocation, depth) => {
      const row = document.createElement('tr');
      row.className = 'sm-trace-row sm-trace-row--sale';
      const trace = document.createElement('td');
      trace.className = 'sm-trace-row__sale';
      trace.style.setProperty('--sm-trace-depth', String(depth));
      trace.textContent = '↳ Sale · ' + (sale.name || 'Xero sale');
      row.appendChild(trace);
      appendCell(row, sale.invoice_number || sale.xero_invoice_id || 'Xero invoice');
      appendCell(row, sale.sale_date ? smFmtDate(sale.sale_date) : '—');
      const quantity = allocation.quantity != null ? allocation.quantity : sale.quantity;
      appendCell(row, quantity != null ? (smFmtQty(quantity) + ' ' + (sale.unit || '')).trim() : '—');
      appendCell(row, sale.customer_name || '—');
      tbody.appendChild(row);
    };

    const visited = new Set();
    const visit = (itemId, depth) => {
      if (visited.has(itemId)) return;
      const item = itemMap.get(itemId);
      if (!item || item.node_type === 'sale') return;
      visited.add(itemId);
      appendMaterial(item, depth);
      (outgoing.get(itemId) || []).forEach(connection => {
        const child = itemMap.get(connection.to_id);
        if (!child) return;
        if (child.node_type === 'sale') {
          appendSale(child, connection, depth + 1);
        } else if (!visited.has(child.id)) {
          appendStep(child, depth + 1);
          visit(child.id, depth + 2);
        }
      });
    };

    const roots = inventoryItems
      .filter(item => !incomingInventory.has(item.id))
      .sort((a, b) => {
        if (a.id === tracedRootId) return -1;
        if (b.id === tracedRootId) return 1;
        return String(a.name || '').localeCompare(String(b.name || ''));
      });
    roots.forEach(item => visit(item.id, 0));
    inventoryItems.filter(item => !visited.has(item.id)).forEach(item => visit(item.id, 0));
  }

  function smClearTable() {
    const tbody = document.getElementById('sm-table-body');
    if (tbody) tbody.innerHTML = '';
    const wrap = document.getElementById('sm-table-wrap');
    const empty = document.getElementById('sm-table-empty');
    if (wrap) wrap.style.display = 'none';
    if (empty) empty.style.display = 'block';
  }

  /* ── Search (filters browse grid, no dropdown) ──────────── */
  function smUpdateSearchPool() {
    const inventoryIds = new Set((allInventory || []).map(it => String(it.id)));
    const inStock = (allInventory || []).map(it => ({
      ...it,
      _oos: !Number.isFinite(Number(it.quantity)) || Number(it.quantity) <= 0,
    }));
    const oos = (allOutOfStockRawMaterials || [])
      .filter(it => !inventoryIds.has(String(it.id)))
      .map(it => ({ ...it, _oos: true }));
    allInventoryForSearch = [...inStock, ...oos];
  }

  function smInitSearch() {
    const input = document.getElementById('sm-search-input');
    const clearBtn = document.getElementById('sm-search-clear');
    if (!input) return;

    input.addEventListener('input', () => {
      filterQuery = input.value.trim();
      if (filterQuery) smShowSearchClear(); else smHideSearchClear();

      // Only filter browse grid; in trace mode the input is for reference only
      if (!tracedItemId && !showWastage) {
        clearTimeout(filterTimeout);
        filterTimeout = setTimeout(() => {
          const grid = document.querySelector('.sm-browse-grid');
          if (grid) smRefreshBrowseCards(grid);
        }, 180);
      }
    });

    input.addEventListener('keydown', e => {
      if (e.key === 'Escape') { input.value = ''; filterQuery = ''; smHideSearchClear(); }
    });

    if (clearBtn) {
      clearBtn.addEventListener('click', () => {
        input.value = '';
        filterQuery = '';
        smHideSearchClear();
        if (tracedItemId || showWastage) {
          smClearTrace();
        } else {
          const grid = document.querySelector('.sm-browse-grid');
          if (grid) smRefreshBrowseCards(grid);
        }
      });
    }
  }

  function smShowSearchClear() {
    const btn = document.getElementById('sm-search-clear');
    if (btn) btn.style.display = 'block';
  }

  function smHideSearchClear() {
    const btn = document.getElementById('sm-search-clear');
    if (btn) btn.style.display = 'none';
  }

  /* ── Batch entry modal ──────────────────────────────────── */
  function smShowBatchModal(name, entries) {
    const overlay = document.getElementById('sm-modal-overlay');
    const title = document.getElementById('sm-modal-title');
    const body = document.getElementById('sm-modal-body');
    if (!overlay || !title || !body) return;

    title.textContent = name;
    body.innerHTML = '';

    const inStock = entries.filter(e => !e._oos);
    const oos = entries.filter(e => e._oos);

    function renderGroup(label, items) {
      if (!items.length) return;
      const groupLabel = document.createElement('p');
      groupLabel.className = 'sm-modal-group-label';
      groupLabel.textContent = label;
      body.appendChild(groupLabel);

      items.forEach(entry => {
        const parts = [];
        if (entry.supplier_batch_number) parts.push(`Batch: ${entry.supplier_batch_number}`);
        if (entry.quantity != null) parts.push(`${smFmtQty(entry.quantity)} ${entry.unit || ''}`.trim());
        if (entry.supplier) parts.push(entry.supplier);
        if (entry.expiry_date) parts.push(`Expires: ${smFmtDate(entry.expiry_date)}`);

        const card = document.createElement('div');
        card.className = 'sm-batch-entry';
        // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
        card.innerHTML = `
          <div>
            <div class="sm-batch-entry__name">${smEsc(entry.name || name)}</div>
            <div class="sm-batch-entry__meta">${smEsc(parts.join(' · '))}</div>
          </div>
          <button class="sm-batch-trace-btn">Trace →</button>
        `;
        card.querySelector('.sm-batch-trace-btn').addEventListener('click', () => {
          smCloseBatchModal();
          const direction = entry.inventory_type === 'raw_material' ? false : true;
          smTraceItem(entry.id, entry.name || name, entry.supplier_batch_number, direction);
          const searchInput = document.getElementById('sm-search-input');
          if (searchInput) searchInput.value = entry.name || name;
          smShowSearchClear();
        });
        body.appendChild(card);
      });
    }

    renderGroup('In stock', inStock);
    renderGroup('Archived / used batches', oos);
    if (!inStock.length && !oos.length) {
      body.innerHTML = '<p style="padding:12px;color:var(--text-secondary)">No entries found.</p>';
    }

    overlay.classList.add('sm-modal-overlay--open');
  }

  function smCloseBatchModal() {
    const overlay = document.getElementById('sm-modal-overlay');
    if (overlay) overlay.classList.remove('sm-modal-overlay--open');
  }

  function smBindModal() {
    const overlay = document.getElementById('sm-modal-overlay');
    const closeBtn = document.getElementById('sm-modal-close');
    if (overlay) overlay.addEventListener('click', e => { if (e.target === overlay) smCloseBatchModal(); });
    if (closeBtn) closeBtn.addEventListener('click', smCloseBatchModal);
  }

  function smBuildActivityGroups(execs) {
    return execs
      .map(exec => {
        const process = allProcesses.find(p => p.id === exec.process_id);
        const execItems = allInventoryForSearch.filter(it => it.source_execution_id === exec.id);

        const stepMap = new Map();
        execItems.forEach(item => {
          const key = item.source_step_name || '';
          if (!stepMap.has(key)) stepMap.set(key, { stepName: key, tos: [], froms: [] });
          stepMap.get(key).tos.push(item);
        });

        return {
          executionId: exec.id,
          exec,
          processName: process ? process.name : (exec.process_name || 'Unknown Process'),
          executionDate: exec.created_at || exec.started_at || null,
          operator: exec.completed_by || exec.created_by || null,
          steps: [...stepMap.values()],
        };
      })
      .filter(g => g.steps.length > 0)
      .sort((a, b) => {
        if (!a.executionDate) return 1;
        if (!b.executionDate) return -1;
        return new Date(a.executionDate) - new Date(b.executionDate);
      });
  }

  function smRenderActivityLog(execs, context) {
    const area = document.getElementById('sm-trace-area');
    if (!area) return;
    area.innerHTML = '';

    const groups = smBuildActivityGroups(execs);
    const stepTotal = groups.reduce((t, g) => t + g.steps.length, 0);

    const header = document.createElement('div');
    header.className = 'sm-impact-header';
    // nosemgrep: innerhtml-template-literal -- audited: all dynamic values here go through smEsc()
    header.innerHTML = `
      <div class="sm-impact-header__left">
        <div class="sm-impact-header__name">
          <span class="sm-type-badge sm-type-badge--wip">${smEsc(context.type === 'operator' ? 'Operator' : 'Activity')}</span>
          <span class="sm-impact-header__item-name">${smEsc(context.label)}</span>
        </div>
        <div class="sm-impact-header__stats">
          <span class="sm-impact-stat">${execs.length} execution${execs.length !== 1 ? 's' : ''}</span>
          ${stepTotal ? `<span class="sm-impact-stat">${stepTotal} step${stepTotal !== 1 ? 's' : ''}</span>` : ''}
        </div>
      </div>
      <button class="sm-trace-clear" data-action="smClearTrace">← Back to browse</button>
    `;
    area.appendChild(header);

    if (!groups.length) {
      // nosemgrep: insertadjacenthtml -- audited: smEmptyState() only ever receives a static string literal here
      area.insertAdjacentHTML('beforeend', smEmptyState('No production activity found.'));
      return;
    }

    area.appendChild(smBuildInlineActivityTimeline(execs));
  }

  /* ── Controls binding ───────────────────────────────────── */
  function smBindControls() {
    // View toggle: timeline | map | table | recall
    document.querySelectorAll('.sm-view-btn').forEach(btn => {
      btn.addEventListener('click', () => {
        const view = btn.dataset.view;
        currentView = view;

        document.querySelectorAll('.sm-view-btn').forEach(b => {
          b.classList.toggle('sm-view-btn--active', b.dataset.view === view);
          b.setAttribute('aria-selected', b.dataset.view === view ? 'true' : 'false');
        });

        const flowArea = document.getElementById('sm-trace-area');
        const tableWrap = document.getElementById('sm-table-wrap');
        const recallWrap = document.getElementById('sm-recall-wrap');

        if (view === 'table') {
          if (flowArea) flowArea.style.display = 'none';
          if (recallWrap) recallWrap.style.display = 'none';
          if (lastTraceResult && (lastTraceResult.all_items || []).length) {
            const root = lastTraceResult.traced_item || lastTraceResult.raw_material;
            smUpdateTraceTable(lastTraceResult.all_items || [], lastTraceResult.connections || [], root ? root.id : tracedItemId);
          } else {
            if (tableWrap) tableWrap.style.display = 'none';
          }
        } else {
          if (flowArea) flowArea.style.display = '';
          if (tableWrap) tableWrap.style.display = 'none';
          if (recallWrap) recallWrap.style.display = 'none';

          if (lastTraceResult) smRenderTrace(lastTraceResult);
          else smRenderBrowseGrid();
        }
      });
    });

    // Temporal replay controls
    const temporalApply = document.getElementById('sm-temporal-apply');
    const temporalClear = document.getElementById('sm-temporal-clear');
    const temporalDateInput = document.getElementById('sm-temporal-date');
    function applyTemporalDate() {
      const v = temporalDateInput ? temporalDateInput.value : '';
      if (!v) return;
      temporalAsOf = v + 'T23:59:59Z';
      if (temporalClear) temporalClear.style.display = '';
      if (tracedItemId) smRunTemporalTrace(tracedItemId, tracedItemName);
    }
    if (temporalApply) temporalApply.addEventListener('click', applyTemporalDate);
    if (temporalDateInput) {
      temporalDateInput.addEventListener('keydown', e => { if (e.key === 'Enter') applyTemporalDate(); });
    }
    if (temporalClear) {
      temporalClear.addEventListener('click', () => {
        temporalAsOf = '';
        if (temporalDateInput) temporalDateInput.value = '';
        temporalClear.style.display = 'none';
        if (tracedItemId) smTraceItem(tracedItemId, tracedItemName, tracedItemBatch, false);
      });
    }

    // Wastage toggle (persistent bar, independent of trace state)
    const wastageToggle = document.getElementById('sm-wastage-toggle');
    const wastageTrack = document.getElementById('sm-wastage-track');
    const wastageInline = document.getElementById('sm-wastage-inline');
    if (wastageToggle && wastageInline) {
      wastageToggle.addEventListener('click', () => {
        showWastage = !showWastage;
        wastageToggle.setAttribute('aria-expanded', String(showWastage));
        wastageToggle.setAttribute('aria-checked', String(showWastage));
        if (wastageTrack) wastageTrack.classList.toggle('spa-advanced-toggle__track--on', showWastage);
        wastageInline.style.display = showWastage ? '' : 'none';
        if (showWastage) smShowWastageView();
        else wastageInline.innerHTML = '';
      });
    }

    // Findings tabs
    document.querySelectorAll('.sm-findings-tab').forEach(tab => {
      tab.addEventListener('click', () => smSwitchFindingsTab(tab.dataset.tab));
    });

    // Findings collapse
    const findingsCollapse = document.getElementById('sm-findings-collapse');
    const findingsBody = document.getElementById('sm-findings-body');
    if (findingsCollapse && findingsBody) {
      findingsCollapse.addEventListener('click', () => {
        const isExpanded = findingsCollapse.getAttribute('aria-expanded') === 'true';
        findingsCollapse.setAttribute('aria-expanded', String(!isExpanded));
        findingsBody.hidden = isExpanded;
        const section = document.getElementById('sm-findings-section');
        if (section) section.classList.toggle('sm-findings--collapsed', isExpanded);
      });
    }
  }


  /* ── UI helpers ─────────────────────────────────────────── */
  function smShowAreaLoading() {
    const area = document.getElementById('sm-trace-area');
    if (area) area.innerHTML = '<div class="sm-loading">Loading…</div>';
  }

  function smSetWastageChip(active) {
    const wastageToggle = document.getElementById('sm-wastage-toggle');
    const wastageTrack = document.getElementById('sm-wastage-track');
    const wastageInline = document.getElementById('sm-wastage-inline');
    if (wastageToggle) {
      wastageToggle.setAttribute('aria-expanded', String(active));
      wastageToggle.setAttribute('aria-checked', String(active));
    }
    if (wastageTrack) wastageTrack.classList.toggle('spa-advanced-toggle__track--on', active);
    if (wastageInline) {
      wastageInline.style.display = active ? '' : 'none';
      if (!active) wastageInline.innerHTML = '';
    }
  }

  function smEmptyState(msg) {
    return `
      <div class="sm-empty-state">
        <svg xmlns="http://www.w3.org/2000/svg" width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><path d="M12 8v4"/><path d="M12 16h.01"/></svg>
        <p>${smEsc(msg)}</p>
      </div>
    `;
  }

  /* ── Check-needed helpers ───────────────────────────────── */
  function smIsCheckNeeded(itemId) {
    if (!checkNeededData) return false;
    return (checkNeededData.expired_raw_materials || []).some(r => r.id === itemId)
      || (checkNeededData.impacted_items || []).some(i => i.id === itemId)
      || (checkNeededData.untracked_items || []).some(i => i.id === itemId);
  }

  function smGetCheckReason(itemId) {
    if (!checkNeededData) return null;
    const expired = (checkNeededData.expired_raw_materials || []).find(r => r.id === itemId);
    if (expired) return (expired.name || 'Item') + ' expired';
    const impacted = (checkNeededData.impacted_items || []).find(i => i.id === itemId);
    if (impacted && impacted.expired_raw_material_name) return `Made with expired: ${impacted.expired_raw_material_name}`;
    const untracked = (checkNeededData.untracked_items || []).find(i => i.id === itemId);
    if (untracked) return untracked.check_reason || 'Untracked — reconciliation required';
    return null;
  }

  /* ── Pure utilities ─────────────────────────────────────── */
  function smEsc(str) {
    return String(str || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function smFmtDate(str) {
    if (!str) return '—';
    try { return new Date(str).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }); }
    catch { return String(str); }
  }

  function smFmtDateTime(str) {
    if (!str) return '—';
    try {
      const d = new Date(str);
      return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })
        + ' at ' + d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
    } catch { return String(str); }
  }

  function smFmtTime(str) {
    if (!str) return '—';
    try { return new Date(str).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' }); }
    catch { return String(str); }
  }

  function smFmtQty(val) {
    if (val == null) return '0';
    const n = parseFloat(val);
    return isNaN(n) ? String(val) : parseFloat(n.toFixed(4)).toString();
  }

  function smTypeClass(type) {
    if (type === 'raw_material') return 'raw';
    if (type === 'work_in_progress') return 'wip';
    if (type === 'final_product') return 'final';
    return 'raw';
  }

  function smTypeLabel(type) {
    if (type === 'raw_material') return 'Raw Material';
    if (type === 'work_in_progress') return 'Work in Progress';
    if (type === 'final_product') return 'Final Product';
    return type || '—';
  }

  function smTypeLabelShort(type) {
    if (type === 'raw_material') return 'Raw';
    if (type === 'work_in_progress') return 'WIP';
    if (type === 'final_product') return 'Final';
    return 'Item';
  }

  function smCsrfHeader() {
    const token = document.querySelector('meta[name="csrf-token"]');
    return token ? { 'X-CSRFToken': token.content } : {};
  }

  /* ── Public API ─────────────────────────────────────────── */
  window.smClearTrace = smClearTrace;
  window.smCloseBatchModal = smCloseBatchModal;

  /* ── Init ────────────────────────────────────────────────── */
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', smBoot);
  } else {
    smBoot();
  }
})();
