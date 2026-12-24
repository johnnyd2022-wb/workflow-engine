/**
 * Process flow wizard (full-page): marks the page as the wizard while one of its stages is on
 * screen, on a full load and after an in-app (boosted) visit alike. Must run before the other
 * wizard scripts.
 *
 * The server puts the wizard's attributes on <body>, which a boosted visit doesn't replace. So
 * they are set here from the stage's own markup, and removed when the stage is swapped out.
 * The scripts run again on every visit; anything one of them leaves on `window` or `document`
 * is undone through ProcessFlowPage.onLeave(), so nothing doubles up.
 */
(function() {
  'use strict';

  // base_spa.html carries a boosted visit's scripts inside [data-page-assets]. If the visitor has
  // already moved on, that block is off the page and these scripts have nothing to start.
  const script = document.currentScript;
  const root = document.getElementById('workflow-editor');
  if (!root || !script.isConnected) return;
  const body = document.body;

  const swappedIn = !!script.closest('[data-page-assets]');
  body.setAttribute('data-page', 'process-flow-wizard');
  body.setAttribute('data-flow-wizard-page', root.dataset.stage);

  const undo = [];
  function onLeave(fn) { undo.push(fn); }

  const previousLoadProcessData = window.loadProcessData;
  window.loadProcessData = function() {
    var id = new URLSearchParams(window.location.search).get('id');
    window.location.href = id ? '/core/flows?id=' + encodeURIComponent(id) : '/core';
  };
  onLeave(function() { window.loadProcessData = previousLoadProcessData; });

  body.addEventListener('htmx:beforeSwap', function leave(evt) {
    const detail = evt.detail;
    if (!detail || !detail.target || detail.target.id !== 'page-content' || detail.shouldSwap === false) return;
    body.removeEventListener('htmx:beforeSwap', leave);
    body.removeAttribute('data-page');
    body.removeAttribute('data-flow-wizard-page');
    undo.forEach(function(fn) { fn(); });
  });

  window.ProcessFlowPage = Object.freeze({ swappedIn, onLeave });
})();
