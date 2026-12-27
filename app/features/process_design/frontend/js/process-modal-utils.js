(function() {
  'use strict';

  function summaryInputDisplayName(row) {
    if (!row) return '';
    return String(row.name || row.input_name || row.material_name || row.item_name || '').trim();
  }

  function summaryOutputDisplayName(row) {
    if (!row) return '';
    return String(row.name || row.output_name || '').trim();
  }

  function isCustomExecutionPrompt(prompt) {
    if (!prompt || !(prompt.label || '').trim()) return false;
    const label = (prompt.label || '').trim().toLowerCase();
    if (label === 'batch number' || label === 'evidence') return false;
    if (prompt.type === 'evidence') return false;
    return true;
  }

  function countLabeledExecutionPrompts(prompts) {
    if (!Array.isArray(prompts)) return 0;
    return prompts.filter(function(prompt) {
      return prompt && (prompt.label || '').trim();
    }).length;
  }

  function normalisePromptOptions(options) {
    const raw = Array.isArray(options) ? options : String(options || '').split(/\r?\n/);
    const seen = new Set();
    return raw.reduce(function(result, option) {
      const value = String(option == null ? '' : option).trim();
      if (value && !seen.has(value)) {
        seen.add(value);
        result.push(value);
      }
      return result;
    }, []);
  }

  /**
   * Set a select to a saved value exactly. A value the list doesn't offer (a unit typed in another
   * editor, or no unit at all) is added to it, so opening and saving a step never swaps it for the
   * first choice in the list.
   */
  function selectSavedValue(select, value) {
    if (!select) return;
    const wanted = value == null ? '' : String(value);
    if (!Array.from(select.options).some(function(option) { return option.value === wanted; })) {
      const option = document.createElement('option');
      option.value = wanted;
      option.textContent = wanted || 'No unit';
      select.appendChild(option);
    }
    select.value = wanted;
  }

  /** The saved row a form row was filled from (see readSavedRow), kept on its element. */
  function keepSavedRow(element, saved) {
    if (saved) element.dataset.savedRow = JSON.stringify(saved);
  }

  function readSavedRow(element) {
    const raw = element.dataset.savedRow;
    return raw ? JSON.parse(raw) : undefined;
  }

  /** A row saved with no unit may go back without one, as long as it is still the same item. */
  function savedWithoutUnit(saved, name) {
    return !!saved && !saved.unit && summaryInputDisplayName(saved) === String(name || '').trim();
  }

  function base64ToBlob(base64, mime) {
    const binary = atob(base64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    return new Blob([bytes], { type: mime || 'application/octet-stream' });
  }

  function escapeHtmlForText(text) {
    if (text == null) return '';
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
  }

  let rowsAdded = 0;
  /** An id for a row being added. Saved rows go back within one millisecond, so the time alone isn't unique. */
  function newRowId(kind) {
    return `guided-${kind}-${Date.now()}-${++rowsAdded}`;
  }

  window.ProcessModalUtils = Object.freeze({
    newRowId,
    summaryInputDisplayName,
    summaryOutputDisplayName,
    isCustomExecutionPrompt,
    countLabeledExecutionPrompts,
    normalisePromptOptions,
    selectSavedValue,
    keepSavedRow,
    readSavedRow,
    savedWithoutUnit,
    base64ToBlob,
    escapeHtmlForText
  });
})();
