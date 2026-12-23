// Shared by the opt-in Playwright audit and the local Page Health extension.
// Each rule requires every selector group (comma = alternatives) and API path.
// Keep stable route templates here. Never publish DOM values or raw URLs.
globalThis.observeBizeReadiness = function (notify, timeout = 15000) {
  const rules = [
    ["/", ["#hero-buttons button, #hero-buttons a"], []],
    ["/compliant", [".module-grid a"], []],
    ["/compliant/nz-alcohol", ["[data-compliant-summary]"], ["/api/compliant/overview"]],
    ["/compliant/nz-alcohol/configuration", ["[data-cs-stack] [data-abv-candidates]"], ["/api/compliant/overview", "/api/compliant/nz-alcohol/abv-rules"]],
    ["/compliant/nz-alcohol/customs", ["[data-excise-periods] [data-period]", "[data-excise-draft] .customs-entry-head", "[data-customs-position] .customs-position__facts"], ["/api/compliant/nz-alcohol/excise/periods", "/api/compliant/nz-alcohol/excise/position", "/api/compliant/nz-alcohol/excise"]],
    ["/compliant/nz-alcohol/customs/records", ["[data-records-checks]"], ["/api/compliant/overview", "/api/compliant/records"]],
    ["/compliant/nz-alcohol/customs/records/<control_id>", ["[data-records-check] .customs-card"], ["/api/compliant/overview", "/api/compliant/records"]],
    ["/compliant/nz-alcohol/customs/settings", ["[data-excise-products]", "[data-excise-rates]", "[data-lodging-eligibility]"], ["/api/compliant/nz-alcohol/excise/categories", "/api/compliant/nz-alcohol/excise/rates", "/api/compliant/nz-alcohol/excise/periods", "/api/compliant/nz-alcohol/excise/products", "/api/compliant/nz-alcohol/excise/position"]],
    ["/compliant/nz-alcohol/customs/stock", ["[data-stocktake-facts] .customs-fact"], ["/api/core/stocktakes", "/api/core/stock-position", "/api/core/inventory", "/api/core/stock-locations"]],
    ["/compliant/nz-alcohol/customs/transfers", ["[data-tr-body]", "[data-tr-places]"], ["/api/compliant/nz-alcohol/cca-transfers", "/api/compliant/nz-alcohol/cca-destinations"]],
    ["/compliant/nz-alcohol/food-registrations", ["[data-food-registration-list]"], ["/api/compliant/food-registrations"]],
    ["/compliant/nz-alcohol/food-safety", ["[data-np3-health-cards] [data-np3-filter]", "[data-verification-sub]"], ["/api/compliant/np3-audit", "/api/compliant/verification"]],
    ["/compliant/nz-alcohol/food-safety/checks", ["[data-np3-categories] #np3-category-panel"], ["/api/compliant/np3-audit"]],
    ["/compliant/nz-alcohol/licensing", ["[data-lic-facts] .lic-fact"], ["/api/compliant/licensing"]],
    ["/compliant/nz-alcohol/np3-audit/check/<control_id>", ["[data-np3-check-workspace] .np3-card"], ["/api/compliant/np3-audit/checks/*"]],
    ["/compliant/nz-alcohol/premises", ["[data-licences]"], ["/api/compliant/nz-alcohol/premises"]],
    ["/compliant/nz-alcohol/wine", ["[data-plan-body]"], ["/api/compliant/wine"]],
    ["/compliant/tools", [".ct-grid .ct-card"], []],
    ["/core", ["#core2-overview-active-batches", "#core2-overview-attention"], []],
    ["/core/ai-assistants", ["[data-ai-roles-list]"], ["/api/core/mcp/grants", "/api/core/mcp/settings"]],
    ["/core/cases", ["[data-oc-list], [data-oc-empty]"], ["/api/core/cases"]],
    ["/core/cases/<case_id>", ["[data-oc-title]", "[data-oc-status-badge]"], ["/api/core/cases/*"]],
    ["/core/cases/new", ["#oc-new-next-action", "[data-oc-new-form] select:has(option[value]:not([value=\"\"]))"], ["/org/users"]],
    ["/core/contracts", ["[data-contracts-root] [data-toggle-form], [data-contracts-root] .contract-card"], []],
    ["/core/contracts/<order_id>", [".contract-workspace [data-ready], .contract-workspace .contract-card"], []],
    ["/core/contracts/<order_id>/portal-sharing", ["[data-sharing-api]"], []],
    ["/core/contracts/materials", ["#materials-held-title"], []],
    ["/core/costing/costs", ["[data-costs-list] > *,[data-costs-empty]", "[data-stock-now] .co-stock__total", "[data-prices-list] > *,[data-prices-empty]"], ["/api/core/costing/readiness", "/api/core/costing/materials", "/api/core/costing/stock-value"]],
    ["/core/costing/margins", ["[data-margins-list], [data-margins-empty]"], ["/api/core/costing/margins"]],
    ["/core/costing/purchases", ["[data-purchases-noxero], [data-purchases-list]"], []],
    ["/core/costing/rules", ["[data-rules-list], [data-rules-empty]"], ["/api/core/costing/rules"]],
    ["/core/dashboard", ["[data-kpi-open-action-items]", "[data-action-list] > *"], ["/api/core/dashboard/summary"]],
    ["/core/executions/<execution_id>/steps/<step_id>/record", ["#execution-record"], []],
    ["/core/executions/live", ["#core2-active-pipeline-grid > *"], ["/api/core/processes", "/api/core/executions"]],
    ["/core/flows", ["#process-name"], []],
    ["/core/flows/batches/start", ["#execute-inputs-container > *", "#execute-outputs-container > *"], ["/api/core/processes/*", "/api/core/inventory"]],
    ["/core/flows/create/evidence-and-prompts", ["#guided-step-docs-list"], ["/api/core/processes/*"]],
    ["/core/flows/create/inputs", ["#guided-inventory-cards-container"], ["/api/core/processes/*", "/api/core/inventory"]],
    ["/core/flows/create/next-steps", ["#next-steps-steps-container"], ["/api/core/processes/*"]],
    ["/core/flows/create/outputs", ["#guided-outputs-list > *"], ["/api/core/processes/*"]],
    ["/core/flows/create/process-overview", ["#guided-process-workflow-name"], []],
    ["/core/flows/create/start", [".chooser-cards a"], []],
    ["/core/flows/create/step-name", ["#guided-step-name"], ["/api/core/processes/*"]],
    ["/core/flows/create/summary", ["#flow-compliance-panel .flow-step-summary-page"], ["/api/core/processes/*"]],
    ["/core/flows/create/template-catalog", ["[data-pt-card-grid] > *"], ["/api/core/process-templates/starter-packs", "/api/core/process-templates"]],
    ["/core/getting-started", ["[data-gs-guide] > *"], ["/api/core/getting-started"]],
    ["/core/go-live", ["[data-gl-workflow-summary]"], ["/api/core/sites/choices", "/api/core/go-live"]],
    ["/core/integrations", ["[data-integration] .ig-state"], ["/api/crm/xero/status"]],
    ["/core/inventory/add", [".workspace-action-grid a"], []],
    ["/core/inventory/add/barcode", ["#barcode-manual-input"], ["/api/core/sites/choices"]],
    ["/core/inventory/add/csv", ["#csv-drop-zone"], ["/api/core/sites/choices"]],
    ["/core/inventory/add/manual", ["#add-inventory-name", "#add-inventory-quantity"], ["/api/core/sites/choices"]],
    ["/core/inventory/dispose", ["#dispose-inventory-cards-container"], ["/api/core/inventory"]],
    ["/core/inventory/dispose/confirm", ["#dispose-confirm-title"], []],
    ["/core/inventory/live", ["#core2-inv-items-grid"], ["/api/core/inventory"]],
    ["/core/inventory/view", ["[data-inventory-view-ready] #inv-view-tbody tr,[data-inventory-view-ready] #inv-view-empty"], ["/api/core/sites/choices", "/api/core/inventory"]],
    ["/core/notifications", ["[data-nt-list] > *"], ["/api/core/attention"]],
    ["/core/people", ["[data-people-rows] > *"], ["/org/users", "/org/roles"]],
    ["/core/planner", ["[data-planning-root][data-loaded=true] [data-cover-caption]"], ["/api/core/planner/demands", "/api/core/planner/cover"]],
    ["/core/planner/board", ["[data-board-days] > *", "[data-capacity-results]"], ["/api/core/planner/demands", "/api/core/planner/batches", "/api/core/planner/material-assessments", "/api/core/planner/capacity"]],
    ["/core/processes", ["#processes-list-stack > *, #processes-list-empty"], ["/api/core/processes"]],
    ["/core/record", ["[data-rs-workflows], [data-rs-workflows-empty], [data-rs-batches] > *"], ["/api/core/record-options"]],
    ["/core/settings", ["#settings-first-name"], ["/auth/settings", "/auth/session-timeout", "/api/core/passkeys"]],
    ["/core/site-transfers", ["[data-transfers-state],[data-transfers-list]"], ["/api/core/site-transfers", "/api/core/site-transfers/options"]],
    ["/core/sites", ["[data-sites-intro-text],[data-sites-list]"], ["/api/core/sites"]],
    ["/core/sourcemap", ["#sm-trace-area .sm-browse"], ["/api/core/inventory", "/api/core/processes", "/api/core/executions", "/api/core/entities/activity"]],
    ["/core/stocktake", ["[data-st-position],[data-st-position-hint]"], ["/api/core/stocktakes", "/api/core/stock-position"]],
    ["/core/suppliers", ["[data-suppliers-figures] > *"], ["/api/core/suppliers", "/api/core/inventory"]],
    ["/core/tasks/configuration", ["#ts-due-value"], ["/api/core/tasks/configuration"]],
    ["/crm", [".sales-board .crm-kpi-value", ".sales-board .crm-widget-card__body"], ["/api/crm/overview", "/api/crm/analytics/monthly-sales"]],
    ["/crm/analytics", [".sales-analytics__empty,.sales-analytics__num"], ["/api/crm/analytics/monthly-sales", "/api/crm/analytics/customer-breakdown", "/api/crm/analytics/churn-risk", "/api/crm/analytics/customer-contact", "/api/crm/analytics/product-sales-by-store"]],
    ["/crm/configuration", ["#xero .ss-state"], ["/api/crm/xero/status", "/api/crm/product-mappings", "/api/crm/final-products", "/api/crm/line-item-descriptions", "/api/crm/traceability-config", "/api/crm/contact-sync-settings"]],
    ["/crm/customers", [".customers-records tbody tr,.customers-empty"], ["/api/crm/customers"]],
    ["/crm/customers/<contact_id>", [".cd-header h1", ".cd-fact__value"], ["/api/crm/customers/*"]],
    ["/crm/excise", [".ex-empty,.ex-report:not(.ex-report--busy) .ex-figure__value"], ["/api/crm/excise/months"]],
    ["/crm/invoices", ["[data-invoices-empty],[data-invoices-list] > li"], ["/api/crm/invoices/search"]],
    ["/crm/matching", [".mt-empty,.mt-feed"], ["/api/crm/matching"]],
    ["/crm/tasks", [".tasks-summary"], ["/api/crm/tasks/lanes", "/api/crm/tasks"]],
    ["/hub", ["[data-hub-feed] > *"], ["/api/hub/feed"]],
    ["/hub/events", ["[data-hub-main] > *"], ["/api/hub/events"]],
    ["/hub/groups", ["[data-hub-main] > *"], ["/api/hub/groups"]],
    ["/hub/members", ["[data-hub-main] .hub-tiles,[data-hub-main] .hub-empty"], ["/api/hub/members"]],
    ["/hub/messages", ["[data-hub-main] > *"], ["/api/hub/conversations"]],
    ["/hub/notifications", ["[data-hub-main] > *"], ["/api/hub/notifications"]],
    ["/hub/offers", ["[data-hub-main] .hub-empty,[data-hub-main] .hub-tiles"], ["/api/hub/offers"]],
    ["/hub/offers/new", ["[data-hub-main] form"], ["/api/hub/offer-products"]],
    ["/hub/profile", ["[data-hub-main] .hub-grid"], ["/api/hub/business", "/api/hub/business/members"]],
    ["/hub/stories", ["[data-hub-main] > *"], ["/api/hub/stories"]],
    ["/invite/<token>", ["#invite-first-name"], []],
    ["/landing-diagram", ["#mobile-diagram-story li,svg"], []],
    ["/portal/invite", [".portal-shell form input[type=password]"], []],
    ["/portal/login", [".portal-shell form input,.portal-shell h1 + p"], []],
    ["/pricing", ["#plan-1"], []],
    ["/privacy", ["[data-legal-draft]"], []],
    ["/auth/google/challenge", ["#code, [data-passkey]"], []],
    ["/crm/xero/select-tenant", [".xero-tenant-option", "form button[type=submit]"], []],
    ["/oauth/authorize", ["button[name=decision][value=approve]"], []],
    ["/portal", [".portal-shell h2"], []],
    ["/portal/orders/<order_id>", [".portal-shell h1", ".portal-shell h2"], []],
    ["/core/site-transfers/<transfer_id>/docket", ["h1", "dl dd"], []],
    ["/terms", ["[data-legal-draft]"], []],
  ];

  function matches(template, path) {
    const parts = path.split('/');
    const expected = template.split('/');
    return parts.length === expected.length && expected.every((p, i) =>
      p === parts[i] || ((p === '*' || p.startsWith('<')) && parts[i].length > 0));
  }

  function visible(node) {
    return node.getClientRects().length > 0 && getComputedStyle(node).visibility === 'visible' &&
      !node.closest('[hidden], [inert], [aria-hidden="true"]');
  }

  function usable(node) {
    // A result inside a region still marked busy (Hub's main, for example) is not final yet.
    if (!visible(node) || node.matches(':disabled, [aria-disabled="true"], [data-loading]') ||
      node.closest('[aria-busy="true"]')) return false;
    if (node.matches('input, textarea, select, svg')) return true;
    const text = node.textContent.trim();
    return text && !/^(?:loading\b|please wait\b|—$|…$|could not load\b|failed to load\b)/i.test(text);
  }

  let cancel = () => {};
  function start(since, announced = false) {
    cancel();
    const path = location.pathname.replace(/\/$/, '') || '/';
    // Literal routes such as cases/new take precedence over cases/<case_id>.
    const rule = rules.find(([p]) => p === path) || rules.find(([p]) => matches(p, path));
    if (!rule) {
      notify({ttu_status: 'unsupported', ttu_ms: null});
      return;
    }
    const [, targets, requests] = rule;
    const missing = new Set(requests);
    let done = false, frame = 0, dataEnd = 0, timer;
    const mutations = new MutationObserver(schedule);
    const resources = new PerformanceObserver(list => {
      for (const entry of list.getEntries()) {
        if (entry.startTime < since || !['fetch', 'xmlhttprequest'].includes(entry.initiatorType)) continue;
        const url = new URL(entry.name);
        if (url.origin !== location.origin) continue;
        const key = requests.find(pattern => matches(pattern, url.pathname));
        if (!key) continue;
        if (entry.responseStatus >= 400) return finish('error');
        if (!(entry.responseStatus >= 200 && entry.responseStatus < 300 || entry.responseStatus === 304)) continue;
        missing.delete(key);
        dataEnd = Math.max(dataEnd, entry.responseEnd - since);
      }
      schedule();
    });

    cancel = () => {
      done = true;
      clearTimeout(timer);
      cancelAnimationFrame(frame);
      resources.disconnect();
      mutations.disconnect();
      document.removeEventListener('DOMContentLoaded', schedule);
    };
    function finish(status) {
      if (done) return;
      cancel();
      const elapsed = performance.now() - since;
      if (status === 'ready') performance.mark('bize:usable');
      notify({
        ttu_status: status,
        ttu_ms: status === 'ready' ? Math.round(elapsed) : null,
        ttu_data_ms: dataEnd ? Math.round(dataEnd) : null,
        ttu_missing: missing.size,
      });
    }
    function ready() {
      if (done || missing.size || document.readyState === 'loading') return false;
      return targets.every(selector => Array.from(document.querySelectorAll(selector)).some(usable));
    }
    function schedule() {
      if (done || frame || missing.size || document.readyState === 'loading') return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        if (!ready()) return;
        // One intervening frame gives the browser a paint opportunity. Check again
        // so a transient result replaced by a spinner cannot finish the measurement.
        frame = requestAnimationFrame(() => {
          frame = 0;
          if (ready()) finish('ready');
        });
      });
    }
    if (!announced) notify({ttu_status: 'loading', ttu_ms: null});
    timer = setTimeout(() => finish('timeout'), Math.max(0, timeout - (performance.now() - since)));
    if (requests.length) resources.observe({type: 'resource', buffered: true});
    mutations.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
    document.addEventListener('DOMContentLoaded', schedule);
    schedule();
  }

  start(0);
  // A boosted navigation reuses this document. Never reuse the last page's TTU.
  let boost, boostTimer;
  function clearBoost() {
    clearTimeout(boostTimer);
    boost = null;
  }
  document.addEventListener('htmx:beforeRequest', event => {
    if (!event.detail?.boosted && !event.detail?.requestConfig?.boosted) return;
    cancel();
    clearBoost();
    boostTimer = setTimeout(() => {
      clearBoost();
      notify({ttu_status: 'timeout', ttu_ms: null});
    }, timeout);
    boost = {xhr: event.detail.xhr, time: performance.now()};
    notify({ttu_status: 'loading', ttu_ms: null});
  });
  document.addEventListener('htmx:afterSwap', event => {
    if (!boost || event.detail?.xhr !== boost.xhr) return;
    start(boost.time, true);
    clearBoost();
  });
  document.addEventListener('htmx:afterRequest', event => {
    if (boost && event.detail?.xhr === boost.xhr && event.detail.failed) {
      clearBoost();
      notify({ttu_status: 'error', ttu_ms: null});
    }
  });
  document.addEventListener('htmx:historyRestore', () => {
    cancel();
    clearBoost();
    notify({ttu_status: 'restored', ttu_ms: null});
  });
  addEventListener('pagehide', () => { cancel(); clearBoost(); });
  addEventListener('pageshow', event => {
    if (event.persisted) notify({ttu_status: 'restored', ttu_ms: null});
  });
};
