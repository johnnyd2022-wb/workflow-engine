(function() {
  'use strict';

  function createOutputActions({
    unitGroups,
    buildOutputModeSegmentRow,
    collapseAllOutputs,
    syncOutputExpiryModeSegments,
    syncOutputReadyDateModeSegments,
    toggleOutputExpand
  }) {
  // Add guided output
  function addGuidedOutput() {
    // Collapse all existing outputs before adding a new one
    collapseAllOutputs();

    const outputId = window.ProcessModalUtils.newRowId('output');
    const outputContainer = document.createElement('div');
    outputContainer.id = outputId;
    outputContainer.dataset.expanded = 'true'; // New output starts expanded
    outputContainer.style.cssText = 'background: var(--bg-card, #ffffff); border: 1px solid var(--border-default, #e5e7eb); border-radius: var(--radius-md); margin-bottom: 12px; overflow: hidden;';

    // Create header with expand/collapse
    const header = document.createElement('div');
    header.style.cssText = 'display: flex; justify-content: space-between; align-items: center; padding: 12px; cursor: pointer; background: var(--bg-secondary, #f9fafb);';
    header.onclick = () => toggleOutputExpand(outputId);

    const headerLeft = document.createElement('div');
    headerLeft.style.cssText = 'display: flex; align-items: center; gap: 8px;';

    const expandIcon = document.createElement('svg');
    expandIcon.className = 'guided-output-expand-icon';
    expandIcon.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
    expandIcon.setAttribute('width', '16');
    expandIcon.setAttribute('height', '16');
    expandIcon.setAttribute('viewBox', '0 0 24 24');
    expandIcon.setAttribute('fill', 'none');
    expandIcon.setAttribute('stroke', 'currentColor');
    expandIcon.setAttribute('stroke-width', '2');
    expandIcon.setAttribute('stroke-linecap', 'round');
    expandIcon.setAttribute('stroke-linejoin', 'round');
    expandIcon.style.cssText = 'transition: transform 0.2s; transform: rotate(180deg);';
    expandIcon.innerHTML = '<polyline points="6 9 12 15 18 9"></polyline>';
    headerLeft.appendChild(expandIcon);

    const titleSpan = document.createElement('span');
    titleSpan.className = 'guided-output-title';
    titleSpan.style.cssText = 'font-size: 14px; font-weight: 500; color: var(--text-primary);';
    titleSpan.textContent = 'Output';
    headerLeft.appendChild(titleSpan);

    // Add name display that will show when collapsed (replaces title when name is entered)
    const nameDisplay = document.createElement('span');
    nameDisplay.className = 'guided-output-name-display';
    nameDisplay.style.cssText = 'font-size: 14px; font-weight: 500; color: var(--text-primary); display: none;';
    nameDisplay.textContent = '';
    headerLeft.appendChild(nameDisplay);

    // Add expand/collapse hint text
    const expandHint = document.createElement('span');
    expandHint.className = 'guided-output-expand-hint';
    expandHint.style.cssText = 'font-size: 11px; color: var(--text-tertiary, #9ca3af); margin-left: 8px; font-style: italic;';
    expandHint.textContent = '(click to collapse)';
    headerLeft.appendChild(expandHint);

    // Function to update name display
    const updateNameDisplay = () => {
      const nameInput = outputContainer.querySelector('.guided-output-name');
      const name = nameInput ? nameInput.value.trim() : '';

      if (name) {
        nameDisplay.textContent = name;
        nameDisplay.style.display = 'inline';
        titleSpan.style.display = 'none';
      } else {
        nameDisplay.style.display = 'none';
        titleSpan.style.display = 'inline';
      }
    };

    header.appendChild(headerLeft);

    const removeButton = document.createElement('button');
    removeButton.type = 'button';
    removeButton.onclick = (e) => {
      e.stopPropagation();
      window.removeGuidedOutput(outputId);
    };
    removeButton.style.cssText = 'padding: 4px 8px; border: none; background: transparent; color: var(--error, #ef4444); cursor: pointer; font-size: 12px;';
    removeButton.textContent = 'Remove';
    header.appendChild(removeButton);

    outputContainer.appendChild(header);

    // Create content area
    const contentArea = document.createElement('div');
    contentArea.className = 'guided-output-content';
    contentArea.style.cssText = 'padding: 12px; display: block;';

    // Name field
    const nameField = document.createElement('div');
    nameField.style.marginBottom = '12px';
    const nameLabel = document.createElement('label');
    nameLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 4px;';
    nameLabel.textContent = 'Name';
    nameField.appendChild(nameLabel);
    const nameInput = document.createElement('input');
    nameInput.type = 'text';
    nameInput.className = 'guided-output-name';
    nameInput.placeholder = 'e.g., Mixed Base, Final Product';
    nameInput.style.cssText = 'width: 100%; padding: 8px 12px; border-radius: var(--radius-md); border: 1px solid var(--border-default); font-size: 13px;';
    nameInput.addEventListener('input', updateNameDisplay);
    nameInput.addEventListener('blur', updateNameDisplay);
    nameField.appendChild(nameInput);
    contentArea.appendChild(nameField);

    // Quantity field
    const quantityField = document.createElement('div');
    quantityField.style.marginBottom = '12px';
    const quantityLabel = document.createElement('label');
    quantityLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 4px;';
    quantityLabel.textContent = 'Quantity';
    quantityField.appendChild(quantityLabel);
    const quantityInput = document.createElement('input');
    quantityInput.type = 'number';
    quantityInput.className = 'guided-output-quantity';
    quantityInput.placeholder = '0';
    quantityInput.step = '0.01';
    quantityInput.style.cssText = 'width: 100%; padding: 8px 12px; border-radius: var(--radius-md); border: 1px solid var(--border-default); font-size: 13px;';
    quantityField.appendChild(quantityInput);
    contentArea.appendChild(quantityField);

    // Unit dropdown
    const unitField = document.createElement('div');
    unitField.style.marginBottom = '12px';
    const unitLabel = document.createElement('label');
    unitLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 4px;';
    unitLabel.textContent = 'Unit';
    unitField.appendChild(unitLabel);
    const unitSelect = document.createElement('select');
    unitSelect.className = 'guided-output-unit form-select';
    unitSelect.style.cssText = 'width: 100%; padding: 8px 12px; border-radius: var(--radius-md); border: 1px solid var(--border-default); background: var(--bg-card); font-size: 13px;';
    [...unitGroups.weight, ...unitGroups.volume, ...unitGroups.count].forEach(unit => {
      const option = document.createElement('option');
      option.value = unit;
      option.textContent = unit;
      unitSelect.appendChild(option);
    });
    unitField.appendChild(unitSelect);
    contentArea.appendChild(unitField);

    // Output inventory type (Intermediate / Final). Stored on output JSON so "previous output" inputs can infer the type even when inventory is missing.
    // Defaults to Intermediate to match most workflows.
    outputContainer.dataset.outputInventoryType = outputContainer.dataset.outputInventoryType || 'work_in_progress';
    const outTypePane = document.createElement('div');
    outTypePane.style.cssText = 'position: relative; margin-top: 12px; margin-bottom: 0; padding: 16px; background: var(--bg-secondary, #f9fafb); border-radius: var(--radius-lg); border: 1px solid var(--border-light, #e5e7eb);';
    const outTypeLabel = document.createElement('label');
    outTypeLabel.style.cssText = 'display: block; font-size: 14px; font-weight: 500; color: var(--text-primary); margin-bottom: 6px;';
    outTypeLabel.textContent = 'Output type';
    outTypePane.appendChild(outTypeLabel);
    const outTypeDesc = document.createElement('p');
    outTypeDesc.style.cssText = 'font-size: 12px; color: var(--text-secondary); margin: 0 0 10px 0; line-height: 1.45;';
    outTypeDesc.textContent = 'Intermediate outputs can be used in later steps. Final outputs are finished goods.';
    outTypePane.appendChild(outTypeDesc);
    const outTypeSeg = document.createElement('div');
    outTypeSeg.className = 'flow-mode-segmented';
    outTypeSeg.setAttribute('role', 'group');
    outTypeSeg.setAttribute('aria-label', 'Output type');
    function applyOutputTypeUI() {
      const current = String(outputContainer.dataset.outputInventoryType || 'work_in_progress');
      outTypeSeg.querySelectorAll('.flow-mode-segment[data-output-type]').forEach(function(btn) {
        const on = btn.getAttribute('data-output-type') === current;
        btn.classList.toggle('flow-mode-segment--active', !!on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
    }
    [
      { key: 'work_in_progress', label: 'Intermediate' },
      { key: 'final_product', label: 'Final product' }
    ].forEach(function(opt) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'flow-mode-segment';
      btn.setAttribute('data-output-type', opt.key);
      btn.setAttribute('aria-pressed', 'false');
      btn.textContent = opt.label;
      btn.addEventListener('click', function() {
        outputContainer.dataset.outputInventoryType = opt.key;
        applyOutputTypeUI();
      });
      outTypeSeg.appendChild(btn);
    });
    outTypePane.appendChild(outTypeSeg);
    contentArea.appendChild(outTypePane);
    applyOutputTypeUI();

    // Custom output expiry — sub-pane inside this output (same visual style as Batch number / Evidence on step 4)
    const expiryPane = document.createElement('div');
    expiryPane.className = 'guided-output-expiry-pane';
    expiryPane.style.cssText = 'position: relative; margin-top: 12px; margin-bottom: 0; padding: 16px; background: var(--bg-secondary, #f9fafb); border-radius: var(--radius-lg); border: 1px solid var(--border-light, #e5e7eb);';
    const expiryLabel = document.createElement('label');
    expiryLabel.style.cssText = 'display: block; font-size: 14px; font-weight: 500; color: var(--text-primary); margin-bottom: 6px;';
    expiryLabel.textContent = 'Custom output expiry';
    expiryPane.appendChild(expiryLabel);
    const expiryDesc = document.createElement('p');
    expiryDesc.style.cssText = 'font-size: 12px; color: var(--text-secondary); margin: 0 0 10px 0; line-height: 1.45;';
    expiryDesc.textContent = 'Choose a fixed expiry period (e.g. 30 days) or have the operator set expiry when the step runs (duration or specific date/time).';
    expiryPane.appendChild(expiryDesc);
    const EXPIRY_MODES = window.EXPIRY_MODES || { NONE: 'none', FIXED: 'fixed_duration', EXECUTION: 'set_at_execution' };
    const expirySegRow = buildOutputModeSegmentRow('expiry', {
      ariaLabel: 'Custom output expiry mode',
      options: [
        { value: EXPIRY_MODES.NONE, label: 'None' },
        { value: EXPIRY_MODES.FIXED, label: 'Fixed period' },
        { value: EXPIRY_MODES.EXECUTION, label: 'Operator defined' }
      ]
    });
    expiryPane.appendChild(expirySegRow);
    const expiryModeSelect = document.createElement('select');
    expiryModeSelect.className = 'guided-output-expiry-mode flow-mode-select-native';
    expiryModeSelect.setAttribute('aria-hidden', 'true');
    expiryModeSelect.setAttribute('tabindex', '-1');
    const noExpiryOpt = document.createElement('option');
    noExpiryOpt.value = EXPIRY_MODES.NONE;
    noExpiryOpt.textContent = 'No custom expiry — output has no use-by rule';
    expiryModeSelect.appendChild(noExpiryOpt);
    const fixedExpiryOpt = document.createElement('option');
    fixedExpiryOpt.value = EXPIRY_MODES.FIXED;
    fixedExpiryOpt.textContent = 'Fixed expiry period — output must be consumed within X time';
    expiryModeSelect.appendChild(fixedExpiryOpt);
    const execExpiryOpt = document.createElement('option');
    execExpiryOpt.value = EXPIRY_MODES.EXECUTION;
    execExpiryOpt.textContent = 'Operator defined';
    expiryModeSelect.appendChild(execExpiryOpt);
    expiryPane.appendChild(expiryModeSelect);
    const expiryFieldsWrap = document.createElement('div');
    expiryFieldsWrap.className = 'guided-output-expiry-fields';
    expiryFieldsWrap.style.cssText = 'margin-top: 12px; padding: 12px; background: var(--bg-card, #fff); border-radius: var(--radius-md); border: 1px solid var(--border-default); display: none;';
    const timeUnits = [
      { value: 'hours', label: 'Hours' },
      { value: 'days', label: 'Days' },
      { value: 'weeks', label: 'Weeks' },
      { value: 'months', label: 'Months' }
    ];
    const fixedWrap = document.createElement('div');
    fixedWrap.className = 'guided-output-expiry-fixed-fields';
    fixedWrap.style.cssText = 'display: none; margin-bottom: 12px;';
    const expiryDurationLabel = document.createElement('label');
    expiryDurationLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 6px;';
    expiryDurationLabel.textContent = 'Expiry period';
    fixedWrap.appendChild(expiryDurationLabel);
    const expiryDurationRow = document.createElement('div');
    expiryDurationRow.className = 'guided-duration-row';
    const expiryValueInput = document.createElement('input');
    expiryValueInput.type = 'number';
    expiryValueInput.className = 'guided-output-expiry-value guided-duration-value-input';
    expiryValueInput.min = '1';
    expiryValueInput.placeholder = '30';
    expiryValueInput.setAttribute('inputmode', 'numeric');
    expiryValueInput.style.cssText = 'border-radius: var(--radius-md); border: 1px solid var(--border-default); font-size: 13px;';
    expiryDurationRow.appendChild(expiryValueInput);
    const expiryUnitSelect = document.createElement('select');
    expiryUnitSelect.className = 'guided-output-expiry-unit form-select guided-duration-unit-select';
    expiryUnitSelect.style.cssText = 'border-radius: var(--radius-md); border: 1px solid var(--border-default); background: var(--bg-card); font-size: 13px;';
    timeUnits.forEach(u => {
      const opt = document.createElement('option');
      opt.value = u.value;
      opt.textContent = u.label;
      expiryUnitSelect.appendChild(opt);
    });
    expiryUnitSelect.value = 'days';
    expiryDurationRow.appendChild(expiryUnitSelect);
    fixedWrap.appendChild(expiryDurationRow);
    expiryFieldsWrap.appendChild(fixedWrap);
    const execHint = document.createElement('p');
    execHint.className = 'guided-output-expiry-exec-hint';
    execHint.style.cssText = 'display: none; margin: 0 0 12px 0; font-size: 12px; color: var(--text-secondary); line-height: 1.4;';
    execHint.textContent = 'Operator will set expiry when this step runs (duration or specific date/time).';
    expiryFieldsWrap.appendChild(execHint);

    // Warning threshold (fixed_duration only — for set_at_execution we collect warning during execution)
    const warningWrap = document.createElement('div');
    warningWrap.className = 'guided-output-expiry-warning-wrap';
    warningWrap.style.cssText = 'display: none;';

    const warningLabel = document.createElement('label');
    warningLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 6px;';
    warningLabel.textContent = 'Warn before expiry';
    warningWrap.appendChild(warningLabel);

    const warningRow = document.createElement('div');
    warningRow.className = 'guided-duration-row';
    const warningValueInput = document.createElement('input');
    warningValueInput.type = 'number';
    warningValueInput.className = 'guided-output-expiry-warning-value guided-duration-value-input';
    warningValueInput.min = '0';
    warningValueInput.placeholder = '7';
    warningValueInput.setAttribute('inputmode', 'numeric');
    warningValueInput.title = 'Start showing amber warning when this amount of time remains until expiry (e.g. 7 days, 2 days, 12 hours). Must be the same or less than the expiry period.';
    warningValueInput.style.cssText = 'border-radius: var(--radius-md); border: 1px solid var(--border-default); font-size: 13px;';
    warningRow.appendChild(warningValueInput);
    const warningUnitSelect = document.createElement('select');
    warningUnitSelect.className = 'guided-output-expiry-warning-unit form-select guided-duration-unit-select';
    warningUnitSelect.style.cssText = 'border-radius: var(--radius-md); border: 1px solid var(--border-default); background: var(--bg-card); font-size: 13px;';
    timeUnits.forEach(u => {
      const opt = document.createElement('option');
      opt.value = u.value;
      opt.textContent = u.label;
      warningUnitSelect.appendChild(opt);
    });
    warningUnitSelect.value = 'days';
    warningRow.appendChild(warningUnitSelect);
    warningWrap.appendChild(warningRow);
    expiryFieldsWrap.appendChild(warningWrap);
    const expiryWarningError = document.createElement('div');
    expiryWarningError.className = 'guided-output-expiry-warning-error';
    expiryWarningError.style.cssText = 'display: none; margin-top: 8px; font-size: 12px; color: var(--danger, #dc2626); line-height: 1.4;';
    expiryWarningError.setAttribute('role', 'alert');
    expiryWarningError.setAttribute('aria-live', 'polite');
    warningWrap.appendChild(expiryWarningError);
    const validator = window.CustomExpiryValidation;
    function syncExpiryWarningValidation() {
      const mode = expiryModeSelect.value;
      const fixedMode = (window.EXPIRY_MODES && window.EXPIRY_MODES.FIXED) || 'fixed_duration';
      if (mode !== fixedMode) {
        expiryWarningError.style.display = 'none';
        expiryWarningError.textContent = '';
        warningValueInput.style.borderColor = '';
        warningUnitSelect.style.borderColor = '';
        return;
      }
      const expVal = parseInt(expiryValueInput.value, 10);
      const expUnit = (expiryUnitSelect.value || 'days').trim();
      const warnVal = parseInt(warningValueInput.value, 10);
      const warnUnit = (warningUnitSelect.value || 'days').trim();
      const expHours = validator && typeof validator.durationToHours === 'function'
        ? validator.durationToHours(isNaN(expVal) ? null : expVal, expUnit)
        : null;
      const result = validator && typeof validator.validateWarnNotLongerThanExpiry === 'function'
        ? validator.validateWarnNotLongerThanExpiry({
            warnValue: isNaN(warnVal) ? null : warnVal,
            warnUnit: warnUnit,
            expiryHours: expHours,
            expiryLabel: (expVal != null ? expVal : '') + ' ' + expUnit,
          })
        : { valid: true };
      if (!result.valid) {
        expiryWarningError.textContent = result.message || 'Warning period must not exceed expiry period.';
        expiryWarningError.style.display = 'block';
        warningValueInput.style.borderColor = 'var(--danger, #dc2626)';
        warningUnitSelect.style.borderColor = 'var(--danger, #dc2626)';
      } else {
        expiryWarningError.style.display = 'none';
        expiryWarningError.textContent = '';
        warningValueInput.style.borderColor = '';
        warningUnitSelect.style.borderColor = '';
      }
    }
    [expiryValueInput, expiryUnitSelect, warningValueInput, warningUnitSelect].forEach(el => {
      el.addEventListener('input', syncExpiryWarningValidation);
      el.addEventListener('change', syncExpiryWarningValidation);
    });
    expiryModeSelect.addEventListener('change', function () {
      const mode = expiryModeSelect.value;
      const EXP = window.EXPIRY_MODES || { NONE: 'none', FIXED: 'fixed_duration', EXECUTION: 'set_at_execution' };
      expiryFieldsWrap.style.display = mode !== (EXP.NONE || 'none') ? 'block' : 'none';
      fixedWrap.style.display = mode === (EXP.FIXED || 'fixed_duration') ? 'block' : 'none';
      execHint.style.display = mode === (EXP.EXECUTION || 'set_at_execution') ? 'block' : 'none';
      warningWrap.style.display = mode === (EXP.FIXED || 'fixed_duration') ? 'block' : 'none';
      syncExpiryWarningValidation();
      syncOutputExpiryModeSegments(outputContainer);
    });
    expiryPane.appendChild(expiryFieldsWrap);

    // Ready date — sub-pane (same pattern as custom expiry: none | fixed_duration | set_at_execution)
    const READY_DATE_MODES = window.READY_DATE_MODES || { NONE: 'none', FIXED: 'fixed_duration', EXECUTION: 'set_at_execution' };
    const readyDatePane = document.createElement('div');
    readyDatePane.className = 'guided-output-ready-date-pane';
    readyDatePane.style.cssText = 'position: relative; margin-top: 12px; margin-bottom: 0; padding: 16px; background: var(--bg-secondary, #f9fafb); border-radius: var(--radius-lg); border: 1px solid var(--border-light, #e5e7eb);';
    const readyDateLabel = document.createElement('label');
    readyDateLabel.style.cssText = 'display: block; font-size: 14px; font-weight: 500; color: var(--text-primary); margin-bottom: 6px;';
    readyDateLabel.textContent = 'Ready date';
    readyDatePane.appendChild(readyDateLabel);
    const readyDateDesc = document.createElement('p');
    readyDateDesc.style.cssText = 'font-size: 12px; color: var(--text-secondary); margin: 0 0 10px 0; line-height: 1.45;';
    readyDateDesc.textContent = 'When can this output be used? No restriction, a fixed period after completion, or set by the operator at execution.';
    readyDatePane.appendChild(readyDateDesc);
    const readyDateSegRow = buildOutputModeSegmentRow('ready_date', {
      ariaLabel: 'Ready date mode',
      options: [
        { value: READY_DATE_MODES.NONE, label: 'None' },
        { value: READY_DATE_MODES.FIXED, label: 'Fixed period' },
        { value: READY_DATE_MODES.EXECUTION, label: 'Operator defined' }
      ]
    });
    readyDatePane.appendChild(readyDateSegRow);
    const readyDateModeSelect = document.createElement('select');
    readyDateModeSelect.className = 'guided-output-ready-date-mode flow-mode-select-native';
    readyDateModeSelect.setAttribute('aria-hidden', 'true');
    readyDateModeSelect.setAttribute('tabindex', '-1');
    const noReadyOpt = document.createElement('option');
    noReadyOpt.value = READY_DATE_MODES.NONE;
    noReadyOpt.textContent = 'No ready date needed — product is available for use immediately';
    readyDateModeSelect.appendChild(noReadyOpt);
    const fixedReadyOpt = document.createElement('option');
    fixedReadyOpt.value = READY_DATE_MODES.FIXED;
    fixedReadyOpt.textContent = 'Fixed ready date — cannot be consumed for a fixed period';
    readyDateModeSelect.appendChild(fixedReadyOpt);
    const execReadyOpt = document.createElement('option');
    execReadyOpt.value = READY_DATE_MODES.EXECUTION;
    execReadyOpt.textContent = 'Operator defined';
    readyDateModeSelect.appendChild(execReadyOpt);
    readyDatePane.appendChild(readyDateModeSelect);
    const readyDateFieldsWrap = document.createElement('div');
    readyDateFieldsWrap.className = 'guided-output-ready-date-fields';
    readyDateFieldsWrap.style.cssText = 'margin-top: 12px; padding: 12px; background: var(--bg-card, #fff); border-radius: var(--radius-md); border: 1px solid var(--border-default); display: none;';
    const readyDateTimeUnits = [
      { value: 'days', label: 'Days' },
      { value: 'weeks', label: 'Weeks' },
      { value: 'months', label: 'Months' },
      { value: 'years', label: 'Years' }
    ];
    const readyDateFixedWrap = document.createElement('div');
    readyDateFixedWrap.className = 'guided-output-ready-date-fixed-fields';
    readyDateFixedWrap.style.cssText = 'display: none; margin-bottom: 12px;';
    const readyDateDurationLabel = document.createElement('label');
    readyDateDurationLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 6px;';
    readyDateDurationLabel.textContent = 'Ready after (period from step completion)';
    readyDateFixedWrap.appendChild(readyDateDurationLabel);
    const readyDateDurationRow = document.createElement('div');
    readyDateDurationRow.className = 'guided-duration-row';
    const readyDateValueInput = document.createElement('input');
    readyDateValueInput.type = 'number';
    readyDateValueInput.className = 'guided-output-ready-date-value guided-duration-value-input';
    readyDateValueInput.min = '1';
    readyDateValueInput.placeholder = '7';
    readyDateValueInput.setAttribute('inputmode', 'numeric');
    readyDateValueInput.style.cssText = 'border-radius: var(--radius-md); border: 1px solid var(--border-default); font-size: 13px;';
    readyDateDurationRow.appendChild(readyDateValueInput);
    const readyDateUnitSelect = document.createElement('select');
    readyDateUnitSelect.className = 'guided-output-ready-date-unit form-select guided-duration-unit-select';
    readyDateUnitSelect.style.cssText = 'border-radius: var(--radius-md); border: 1px solid var(--border-default); background: var(--bg-card); font-size: 13px;';
    readyDateTimeUnits.forEach(u => {
      const opt = document.createElement('option');
      opt.value = u.value;
      opt.textContent = u.label;
      readyDateUnitSelect.appendChild(opt);
    });
    readyDateUnitSelect.value = 'days';
    readyDateDurationRow.appendChild(readyDateUnitSelect);
    readyDateFixedWrap.appendChild(readyDateDurationRow);
    readyDateFieldsWrap.appendChild(readyDateFixedWrap);
    const readyDateExecHint = document.createElement('p');
    readyDateExecHint.className = 'guided-output-ready-date-exec-hint';
    readyDateExecHint.style.cssText = 'display: none; margin: 0 0 12px 0; font-size: 12px; color: var(--text-secondary); line-height: 1.4;';
    readyDateExecHint.textContent = 'Operator will set ready date when this step runs (duration or specific date/time).';
    readyDateFieldsWrap.appendChild(readyDateExecHint);
    const readyDateWarnWrap = document.createElement('div');
    readyDateWarnWrap.className = 'guided-output-ready-date-warning-wrap';
    readyDateWarnWrap.style.cssText = 'display: none;';
    const readyDateWarnLabel = document.createElement('label');
    readyDateWarnLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 6px;';
    readyDateWarnLabel.textContent = 'Warn before ready';
    readyDateWarnLabel.title = 'Alert the user ahead of time that their output will be ready in X period (e.g. 1 day, 1 week). Must be the same or less than the ready period.';
    readyDateWarnWrap.appendChild(readyDateWarnLabel);
    const readyDateWarnRow = document.createElement('div');
    readyDateWarnRow.className = 'guided-duration-row';
    const readyDateWarnValueInput = document.createElement('input');
    readyDateWarnValueInput.type = 'number';
    readyDateWarnValueInput.className = 'guided-output-ready-date-warning-value guided-duration-value-input';
    readyDateWarnValueInput.min = '0';
    readyDateWarnValueInput.placeholder = '1';
    readyDateWarnValueInput.setAttribute('inputmode', 'numeric');
    readyDateWarnValueInput.style.cssText = 'border-radius: var(--radius-md); border: 1px solid var(--border-default); font-size: 13px;';
    readyDateWarnRow.appendChild(readyDateWarnValueInput);
    const readyDateWarnUnitSelect = document.createElement('select');
    readyDateWarnUnitSelect.className = 'guided-output-ready-date-warning-unit form-select guided-duration-unit-select';
    readyDateWarnUnitSelect.style.cssText = 'border-radius: var(--radius-md); border: 1px solid var(--border-default); background: var(--bg-card); font-size: 13px;';
    readyDateTimeUnits.forEach(u => {
      const opt = document.createElement('option');
      opt.value = u.value;
      opt.textContent = u.label;
      readyDateWarnUnitSelect.appendChild(opt);
    });
    readyDateWarnUnitSelect.value = 'days';
    readyDateWarnRow.appendChild(readyDateWarnUnitSelect);
    readyDateWarnWrap.appendChild(readyDateWarnRow);
    readyDateFieldsWrap.appendChild(readyDateWarnWrap);
    const readyDateWarnError = document.createElement('div');
    readyDateWarnError.className = 'guided-output-ready-date-warning-error';
    readyDateWarnError.style.cssText = 'display: none; margin-top: 8px; font-size: 12px; color: var(--danger, #dc2626); line-height: 1.4;';
    readyDateWarnError.setAttribute('role', 'alert');
    readyDateWarnError.setAttribute('aria-live', 'polite');
    readyDateWarnWrap.appendChild(readyDateWarnError);
    const readyDateValidator = window.ReadyDateValidation;
    function syncReadyDateWarnValidation() {
      const mode = readyDateModeSelect.value;
      const fixedMode = READY_DATE_MODES.FIXED || 'fixed_duration';
      if (mode !== fixedMode) {
        readyDateWarnError.style.display = 'none';
        readyDateWarnError.textContent = '';
        readyDateWarnValueInput.style.borderColor = '';
        readyDateWarnUnitSelect.style.borderColor = '';
        return;
      }
      const readyVal = parseInt(readyDateValueInput.value, 10);
      const readyUnit = (readyDateUnitSelect.value || 'days').trim();
      const warnVal = parseInt(readyDateWarnValueInput.value, 10);
      const warnUnit = (readyDateWarnUnitSelect.value || 'days').trim();
      const readyHours = readyDateValidator && typeof readyDateValidator.durationToHours === 'function'
        ? readyDateValidator.durationToHours(isNaN(readyVal) ? null : readyVal, readyUnit)
        : null;
      const result = readyDateValidator && typeof readyDateValidator.validateWarnNotLongerThanReadyPeriod === 'function'
        ? readyDateValidator.validateWarnNotLongerThanReadyPeriod({
            warnValue: isNaN(warnVal) ? null : warnVal,
            warnUnit: warnUnit,
            readyHours: readyHours,
            readyLabel: (readyVal != null ? readyVal : '') + ' ' + readyUnit,
          })
        : { valid: true };
      if (!result.valid) {
        readyDateWarnError.textContent = result.message || 'Warn period must not be longer than the ready period.';
        readyDateWarnError.style.display = 'block';
        readyDateWarnValueInput.style.borderColor = 'var(--danger, #dc2626)';
        readyDateWarnUnitSelect.style.borderColor = 'var(--danger, #dc2626)';
      } else {
        readyDateWarnError.style.display = 'none';
        readyDateWarnError.textContent = '';
        readyDateWarnValueInput.style.borderColor = '';
        readyDateWarnUnitSelect.style.borderColor = '';
      }
    }
    [readyDateValueInput, readyDateUnitSelect, readyDateWarnValueInput, readyDateWarnUnitSelect].forEach(el => {
      el.addEventListener('input', syncReadyDateWarnValidation);
      el.addEventListener('change', syncReadyDateWarnValidation);
    });
    readyDateModeSelect.addEventListener('change', function () {
      const mode = readyDateModeSelect.value;
      readyDateFieldsWrap.style.display = mode !== (READY_DATE_MODES.NONE || 'none') ? 'block' : 'none';
      readyDateFixedWrap.style.display = mode === (READY_DATE_MODES.FIXED || 'fixed_duration') ? 'block' : 'none';
      readyDateExecHint.style.display = mode === (READY_DATE_MODES.EXECUTION || 'set_at_execution') ? 'block' : 'none';
      readyDateWarnWrap.style.display = mode === (READY_DATE_MODES.FIXED || 'fixed_duration') ? 'block' : 'none';
      syncReadyDateWarnValidation();
      syncOutputReadyDateModeSegments(outputContainer);
    });
    readyDatePane.appendChild(readyDateFieldsWrap);
    expiryModeSelect.dispatchEvent(new Event('change', { bubbles: true }));
    readyDateModeSelect.dispatchEvent(new Event('change', { bubbles: true }));

    const complianceWrap = document.createElement('div');
    complianceWrap.className = 'guided-output-compliance-wrap';
    complianceWrap.setAttribute('x-data', '{ advancedOpen: false }');

    const complianceToggle = document.createElement('button');
    complianceToggle.type = 'button';
    complianceToggle.className = 'spa-advanced-toggle';
    complianceToggle.setAttribute('x-on:click', 'advancedOpen = !advancedOpen');
    const compLabel = document.createElement('span');
    compLabel.className = 'spa-advanced-toggle__label spa-form-section-title';
    compLabel.textContent = 'Compliance & Traceability';
    const compTrack = document.createElement('span');
    compTrack.className = 'spa-advanced-toggle__track';
    compTrack.setAttribute(':class', "{ 'spa-advanced-toggle__track--on': advancedOpen }");
    const compThumb = document.createElement('span');
    compThumb.className = 'spa-advanced-toggle__thumb';
    compTrack.appendChild(compThumb);
    complianceToggle.appendChild(compLabel);
    complianceToggle.appendChild(compTrack);
    complianceWrap.appendChild(complianceToggle);

    const complianceInner = document.createElement('div');
    complianceInner.className = 'spa-advanced-fields spa-form-section guided-output-compliance-fields';
    complianceInner.setAttribute('x-show', 'advancedOpen');
    complianceInner.setAttribute('x-cloak', '');
    complianceInner.style.marginTop = '10px';
    complianceInner.appendChild(expiryPane);
    complianceInner.appendChild(readyDatePane);
    complianceWrap.appendChild(complianceInner);

    contentArea.appendChild(complianceWrap);

    setTimeout(function() {
      if (window.Alpine && typeof Alpine.initTree === 'function') {
        Alpine.initTree(complianceWrap);
      }
    }, 0);

    // Inline warning: when both expiry and ready date are fixed duration, expiry must be >= ready (show before Next)
    const expiryReadyErrorEl = document.createElement('div');
    expiryReadyErrorEl.className = 'guided-output-expiry-ready-validation-error';
    expiryReadyErrorEl.style.cssText = 'display: none; margin-top: 12px; padding: 10px 12px; background: hsl(0, 93%, 94%); border: 1px solid var(--error, #ef4444); border-radius: var(--radius-md); color: #b91c1c; font-size: 13px; font-weight: 500; line-height: 1.4;';
    expiryReadyErrorEl.setAttribute('role', 'alert');
    expiryReadyErrorEl.setAttribute('aria-live', 'polite');
    contentArea.appendChild(expiryReadyErrorEl);

    function syncExpiryReadyValidation() {
      expiryReadyErrorEl.style.display = 'none';
      expiryReadyErrorEl.textContent = '';
      expiryPane.style.borderColor = '';
      expiryPane.style.boxShadow = '';
      readyDatePane.style.borderColor = '';
      readyDatePane.style.boxShadow = '';
      const expiryMode = expiryModeSelect.value;
      const readyMode = readyDateModeSelect.value;
      const fixedExpiry = (window.EXPIRY_MODES && window.EXPIRY_MODES.FIXED) || 'fixed_duration';
      const fixedReady = (window.READY_DATE_MODES && window.READY_DATE_MODES.FIXED) || 'fixed_duration';
      if (expiryMode !== fixedExpiry || readyMode !== fixedReady) return;
      const nameEl = outputContainer.querySelector('.guided-output-name');
      const outName = (nameEl && nameEl.value && nameEl.value.trim()) ? nameEl.value.trim() : 'this output';
      const expiryVal = parseInt(expiryValueInput.value, 10);
      const expiryUnit = (expiryUnitSelect.value || 'days').trim();
      const readyVal = parseInt(readyDateValueInput.value, 10);
      const readyUnit = (readyDateUnitSelect.value || 'days').trim();
      if ((!expiryVal || isNaN(expiryVal)) && (!readyVal || isNaN(readyVal))) return;
      const payload = [{
        name: outName,
        extra_data: {
          custom_expiry: { enabled: true, mode: 'fixed_duration', duration_value: expiryVal || 0, duration_unit: expiryUnit },
          ready_date: { enabled: true, mode: 'fixed_duration', duration_value: readyVal || 0, duration_unit: readyUnit }
        }
      }];
      if (window.ExpiryReadyDateValidation && typeof window.ExpiryReadyDateValidation.validateExpiryAfterReadyDuration === 'function') {
        const res = window.ExpiryReadyDateValidation.validateExpiryAfterReadyDuration(payload);
        if (!res.valid) {
          expiryReadyErrorEl.textContent = res.message || 'Expiry must be on or after the ready date.';
          expiryReadyErrorEl.style.display = 'block';
          expiryPane.style.borderColor = 'var(--error, #ef4444)';
          expiryPane.style.boxShadow = '0 0 0 1px var(--error, #ef4444)';
          readyDatePane.style.borderColor = 'var(--error, #ef4444)';
          readyDatePane.style.boxShadow = '0 0 0 1px var(--error, #ef4444)';
        }
      }
    }
    [expiryModeSelect, readyDateModeSelect, expiryValueInput, expiryUnitSelect, readyDateValueInput, readyDateUnitSelect].forEach(function (el) {
      if (el) {
        el.addEventListener('input', syncExpiryReadyValidation);
        el.addEventListener('change', syncExpiryReadyValidation);
      }
    });

    outputContainer.appendChild(contentArea);
    document.getElementById('guided-outputs-list').appendChild(outputContainer);

    // Update button text after adding output
    updateOutputButtonText();
  }

  function updateOutputsStickySummaryBar() {
    const countEl = document.getElementById('guided-outputs-sticky-count');
    const clearBtn = document.getElementById('guided-outputs-sticky-clear');
    if (!countEl) return;
    const n = document.querySelectorAll('#guided-outputs-list > div').length;
    countEl.textContent = n === 1 ? '1 output' : n + ' outputs';
    if (clearBtn) {
      clearBtn.disabled = n === 0;
      clearBtn.setAttribute('aria-disabled', n === 0 ? 'true' : 'false');
    }
  }

  function clearAllGuidedOutputs() {
    const list = document.getElementById('guided-outputs-list');
    if (!list) return;
    list.innerHTML = '';
    updateOutputButtonText();
    if (typeof window.addGuidedOutput === 'function') {
      window.addGuidedOutput();
    }
  }

  // Update output button text based on number of outputs
  function updateOutputButtonText() {
    const outputCount = document.querySelectorAll('#guided-outputs-list > div').length;
    const outputBtn = document.getElementById('add-output-btn');

    if (outputBtn) {
      outputBtn.textContent = outputCount > 0
        ? '+ Add another output'
        : '+ Add output';
    }
    updateOutputsStickySummaryBar();
  }

  // Remove guided output
  function removeGuidedOutput(outputId) {
    const outputElement = document.getElementById(outputId);
    if (outputElement) {
      outputElement.remove();

      // Update button text after removing output
      updateOutputButtonText();
    }
  }

    return { addGuidedOutput, clearAllGuidedOutputs, removeGuidedOutput, updateOutputButtonText };
  }

  window.ProcessModalOutputs = Object.freeze({ create: createOutputActions });
})();
