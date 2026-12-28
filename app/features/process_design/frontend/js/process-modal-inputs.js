(function() {
  'use strict';

  const { keepSavedRow, readSavedRow, selectSavedValue } = window.ProcessModalUtils;

  function createInputActions({
    buildNewMaterialExecutionTypeField,
    collapseAllInputs,
    createInventorySearchableDropdown,
    escapeHtmlForText,
    getAllGuidedInputElements,
    getCreatedSteps,
    getEditingStepId,
    getGuidedInputListElement,
    areStepsLoaded,
    inventoryCardMetadataHtml,
    inventoryCardSummary,
    inventoryExecutionHelperText,
    loadInventoryItems,
    selectedInventoryItems,
    syncGuidedNewInputExecutionSegments,
    toggleInputExpand,
    unitGroups
  }) {
  function previousOutputLabel(item) {
    return item.displayName || ('Step ' + (item.step_number || '') + ': ' + item.name);
  }

  // Earlier steps' outputs that no row uses yet. Matched by the output's id; the label only decides
  // when the row or the output has no id, as in recipes saved before outputs had one.
  function untakenPreviousOutputs(outputs) {
    const rows = getAllGuidedInputElements().filter(function(row) { return row.dataset.inputType === 'previous_output'; });
    return outputs.filter(function(output) {
      return !rows.some(function(row) {
        if (row.dataset.sourceOutputId && output.source_output_id) return row.dataset.sourceOutputId === output.source_output_id;
        return row.dataset.previousOutputDisplayName === previousOutputLabel(output);
      });
    });
  }

  // Point the row at another output. Its own amount and unit stay as typed.
  function relinkRow(row, output) {
    row.dataset.sourceOutputId = output.source_output_id;
    row.dataset.previousOutputDisplayName = previousOutputLabel(output);
    if (output.inventory_type) row.dataset.expectedInventoryType = output.inventory_type;
    else delete row.dataset.expectedInventoryType;
    row.querySelector('.guided-input-name').value = output.name;
    row.querySelector('.guided-input-name-display').textContent = output.name;
    if (row.dataset.expanded !== 'true') toggleInputExpand(row.id);
    window.renderPreviousOutputsList();
  }

  function linkProblemNotice(row, problem, message, outputs) {
    const notice = document.createElement('div');
    notice.className = 'guided-input-link-problem' + (problem.blocks ? ' guided-input-link-problem--blocks' : '');
    const text = document.createElement('p');
    text.textContent = message;
    notice.appendChild(text);
    if (outputs.length) {
      const label = document.createElement('label');
      label.textContent = 'Use instead';
      const select = document.createElement('select');
      select.className = 'form-select';
      select.appendChild(new Option('Choose an output', ''));
      outputs.forEach(function(output) { select.appendChild(new Option(previousOutputLabel(output), output.source_output_id)); });
      select.onchange = function() {
        const output = outputs.find(function(item) { return item.source_output_id === select.value; });
        if (output) relinkRow(row, output);
      };
      label.appendChild(select);
      notice.appendChild(label);
    }
    return notice;
  }

  // Say on each row that uses an earlier step's output when that link no longer holds.
  function showLinkProblems(outputs) {
    getAllGuidedInputElements().forEach(function(row) {
      row.querySelectorAll('.guided-input-link-problem').forEach(function(notice) { notice.remove(); });
      delete row.dataset.linkProblem;
      if (row.dataset.inputType !== 'previous_output' || !areStepsLoaded()) return;
      const name = row.querySelector('.guided-input-name');
      const problem = window.ProcessModalPreviousOutputs.linkProblem(
        { source_output_id: row.dataset.sourceOutputId, name: name && name.value.trim(), saved: readSavedRow(row) },
        getCreatedSteps(),
        getEditingStepId()
      );
      if (!problem) return;
      const linkable = outputs.filter(function(output) { return output.source_output_id; });
      const fixes = [problem.fix, linkable.length && 'pick what to use instead', 'remove this input'].filter(Boolean);
      const fix = fixes.join(', ').replace(/, (?=[^,]*$)/, ' or ') + '.';
      const message = problem.message || problem.why + ' ' + (problem.blocks ? fix[0].toUpperCase() + fix.slice(1) : 'If not, ' + fix);
      if (problem.blocks) row.dataset.linkProblem = message;
      row.querySelector('.guided-input-content').before(linkProblemNotice(row, problem, message, linkable));
    });
  }

  // Add guided input (startCollapsed: when true, input row starts collapsed; preSelectedItem: when set, item is pre-selected; loadInputData: when set, populate and return container without appending)
  async function addGuidedInput(type, startCollapsed, preSelectedItem, loadInputData) {
    // Collapse all existing inputs before adding a new one
    collapseAllInputs();

    const inputId = window.ProcessModalUtils.newRowId('input');
    const inputContainer = document.createElement('div');
    inputContainer.id = inputId;
    inputContainer.dataset.inputType = type; // inventory | new | previous_output — for DB and collectCurrentInputs
    inputContainer.dataset.expanded = startCollapsed ? 'false' : 'true';
    inputContainer.style.cssText = 'background: var(--bg-card, #ffffff); border: 1px solid var(--border-default, #e5e7eb); border-radius: var(--radius-md); margin-bottom: 12px; overflow: hidden;';

    // Create header with expand/collapse
    const header = document.createElement('div');
    header.style.cssText = 'display: flex; justify-content: space-between; align-items: center; padding: 12px; cursor: pointer; background: var(--bg-secondary, #f9fafb);';
    header.onclick = () => toggleInputExpand(inputId);

    const headerLeft = document.createElement('div');
    headerLeft.style.cssText = 'display: flex; align-items: center; gap: 8px;';

    const expandIcon = document.createElement('svg');
    expandIcon.className = 'guided-input-expand-icon';
    expandIcon.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
    expandIcon.setAttribute('width', '16');
    expandIcon.setAttribute('height', '16');
    expandIcon.setAttribute('viewBox', '0 0 24 24');
    expandIcon.setAttribute('fill', 'none');
    expandIcon.setAttribute('stroke', 'currentColor');
    expandIcon.setAttribute('stroke-width', '2');
    expandIcon.setAttribute('stroke-linecap', 'round');
    expandIcon.setAttribute('stroke-linejoin', 'round');
    expandIcon.style.cssText = 'transition: transform 0.2s; transform: ' + (startCollapsed ? 'rotate(0deg)' : 'rotate(180deg)') + ';';
    expandIcon.innerHTML = '<polyline points="6 9 12 15 18 9"></polyline>';
    headerLeft.appendChild(expandIcon);

    const titleSpan = document.createElement('span');
    titleSpan.className = 'guided-input-title';
    titleSpan.style.cssText = 'font-size: 14px; font-weight: 500; color: var(--text-primary);';
    if (type === 'inventory') {
      titleSpan.textContent = 'Inventory Input';
    } else if (type === 'previous_output') {
      titleSpan.textContent = 'Previous Output Input';
    } else {
      titleSpan.textContent = 'New Input';
    }
    headerLeft.appendChild(titleSpan);

    // Add name display that will show when collapsed (replaces title when name is entered)
    const nameDisplay = document.createElement('span');
    nameDisplay.className = 'guided-input-name-display';
    nameDisplay.style.cssText = 'font-size: 14px; font-weight: 500; color: var(--text-primary); display: none;';
    nameDisplay.textContent = '';
    headerLeft.appendChild(nameDisplay);

    // Add expand/collapse hint text
    const expandHint = document.createElement('span');
    expandHint.className = 'guided-input-expand-hint';
    expandHint.style.cssText = 'font-size: 11px; color: var(--text-tertiary, #9ca3af); margin-left: 8px; font-style: italic;';
    expandHint.textContent = startCollapsed ? '(click to expand)' : '(click to collapse)';
    headerLeft.appendChild(expandHint);

    // Function to update name display
    const updateNameDisplay = () => {
      let name = '';
      if (type === 'inventory' || type === 'previous_output') {
        const nameInput = inputContainer.querySelector('.guided-input-name.searchable-dropdown-input');
        if (nameInput) {
          name = nameInput.value.trim();
        }
      } else {
        const nameInput = inputContainer.querySelector('.guided-input-name:not(.searchable-dropdown-input)');
        if (nameInput) {
          name = nameInput.value.trim();
        }
      }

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
      window.removeGuidedInput(inputId);
    };
    removeButton.style.cssText = 'padding: 4px 8px; border: none; background: transparent; color: var(--error, #ef4444); cursor: pointer; font-size: 12px;';
    removeButton.textContent = 'Remove';
    header.appendChild(removeButton);

    inputContainer.appendChild(header);

    // Create content area
    const contentArea = document.createElement('div');
    contentArea.className = 'guided-input-content';
    contentArea.style.cssText = 'padding: 12px; display: ' + (startCollapsed ? 'none' : 'block') + ';';

    if (type === 'inventory' || type === 'previous_output') {
      // Pre-selected previous step output (from "Outputs from previous steps" tab): show quantity, unit only; no execution type
      if (type === 'previous_output' && preSelectedItem && preSelectedItem.name) {
        inputContainer.dataset.previousOutputDisplayName = previousOutputLabel(preSelectedItem);
        if (preSelectedItem.source_output_id) inputContainer.dataset.sourceOutputId = preSelectedItem.source_output_id;
        if (preSelectedItem.expected_inventory_type) {
          inputContainer.dataset.expectedInventoryType = preSelectedItem.expected_inventory_type;
        }
        keepSavedRow(inputContainer, preSelectedItem.saved);
        nameDisplay.textContent = preSelectedItem.name;
        nameDisplay.style.display = 'inline';
        titleSpan.style.display = 'none';
        const hiddenName = document.createElement('input');
        hiddenName.type = 'hidden';
        hiddenName.className = 'guided-input-name searchable-dropdown-input';
        hiddenName.value = preSelectedItem.name;
        contentArea.appendChild(hiddenName);
        const quantityField = document.createElement('div');
        quantityField.style.marginBottom = '12px';
        const quantityLabel = document.createElement('label');
        quantityLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 4px;';
        quantityLabel.innerHTML = 'Quantity <span style="color: var(--error, #ef4444);">*</span>';
        quantityField.appendChild(quantityLabel);
        const quantityInput = document.createElement('input');
        quantityInput.type = 'number';
        quantityInput.className = 'guided-input-quantity';
        quantityInput.placeholder = 'e.g. 1';
        quantityInput.step = '0.01';
        quantityInput.min = '0.01';
        quantityInput.required = true;
        quantityInput.setAttribute('data-inventory-required', 'true');
        quantityInput.style.cssText = 'width: 100%; padding: 8px 12px; border-radius: var(--radius-md); border: 1px solid var(--border-default); font-size: 13px;';
        if (preSelectedItem.quantity != null && preSelectedItem.quantity !== '') quantityInput.value = preSelectedItem.quantity;
        quantityField.appendChild(quantityInput);
        contentArea.appendChild(quantityField);
        const unitField = document.createElement('div');
        unitField.style.marginBottom = '12px';
        const unitLabel = document.createElement('label');
        unitLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 4px;';
        unitLabel.innerHTML = 'Unit <span style="color: var(--error, #ef4444);">*</span>';
        unitField.appendChild(unitLabel);
        const unitSelect = document.createElement('select');
        unitSelect.className = 'guided-input-unit form-select';
        unitSelect.required = true;
        unitSelect.setAttribute('data-inventory-required', 'true');
        unitSelect.style.cssText = 'width: 100%; padding: 8px 12px; border-radius: var(--radius-md); border: 1px solid var(--border-default); background: var(--bg-card); font-size: 13px;';
        const emptyUnitOption = document.createElement('option');
        emptyUnitOption.value = '';
        emptyUnitOption.textContent = 'Select unit';
        unitSelect.appendChild(emptyUnitOption);
        [...unitGroups.weight, ...unitGroups.volume, ...unitGroups.count].forEach(unit => {
          const option = document.createElement('option');
          option.value = unit;
          option.textContent = unit;
          unitSelect.appendChild(option);
        });
        if (preSelectedItem.unit) selectSavedValue(unitSelect, preSelectedItem.unit);
        unitField.appendChild(unitSelect);
        contentArea.appendChild(unitField);
        inputContainer.appendChild(contentArea);
        const listEl = getGuidedInputListElement(type);
        if (listEl) listEl.appendChild(inputContainer);
        updateInputButtonsText();
        if (typeof window.renderPreviousOutputsList === 'function') window.renderPreviousOutputsList();
        return;
      }
      // Pre-selected item (e.g. from inventory cards): show quantity, unit + hidden execution (variable); no execution dropdown
      if (type === 'inventory' && preSelectedItem && preSelectedItem.name) {
        nameDisplay.textContent = preSelectedItem.name;
        nameDisplay.style.display = 'inline';
        titleSpan.style.display = 'none';
        selectedInventoryItems.add(preSelectedItem.name);
        const preCat = preSelectedItem.inventory_type || preSelectedItem.category;
        if (preCat === 'raw_material' || preCat === 'work_in_progress' || preCat === 'final_product') {
          inputContainer.dataset.expectedInventoryType = preCat;
        }

        const hiddenName = document.createElement('input');
        hiddenName.type = 'hidden';
        hiddenName.className = 'guided-input-name searchable-dropdown-input';
        hiddenName.value = preSelectedItem.name;
        contentArea.appendChild(hiddenName);

        const quantityField = document.createElement('div');
        quantityField.style.marginBottom = '12px';
        const quantityLabel = document.createElement('label');
        quantityLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 4px;';
        quantityLabel.innerHTML = 'Quantity <span style="color: var(--error, #ef4444);">*</span>';
        quantityField.appendChild(quantityLabel);
        const quantityInput = document.createElement('input');
        quantityInput.type = 'number';
        quantityInput.className = 'guided-input-quantity';
        quantityInput.placeholder = 'e.g. 1';
        quantityInput.step = '0.01';
        quantityInput.min = '0.01';
        quantityInput.required = true;
        quantityInput.setAttribute('data-inventory-required', 'true');
        quantityInput.style.cssText = 'width: 100%; padding: 8px 12px; border-radius: var(--radius-md); border: 1px solid var(--border-default); font-size: 13px;';
        if (preSelectedItem.quantity != null && preSelectedItem.quantity !== '') {
          quantityInput.value = preSelectedItem.quantity;
        }
        quantityField.appendChild(quantityInput);
        contentArea.appendChild(quantityField);

        const unitField = document.createElement('div');
        unitField.style.marginBottom = '12px';
        const unitLabel = document.createElement('label');
        unitLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 4px;';
        unitLabel.innerHTML = 'Unit <span style="color: var(--error, #ef4444);">*</span>';
        unitField.appendChild(unitLabel);
        const unitSelect = document.createElement('select');
        unitSelect.className = 'guided-input-unit form-select';
        unitSelect.required = true;
        unitSelect.setAttribute('data-inventory-required', 'true');
        unitSelect.style.cssText = 'width: 100%; padding: 8px 12px; border-radius: var(--radius-md); border: 1px solid var(--border-default); background: var(--bg-card); font-size: 13px;';
        const emptyUnitOption = document.createElement('option');
        emptyUnitOption.value = '';
        emptyUnitOption.textContent = 'Select unit';
        unitSelect.appendChild(emptyUnitOption);
        [...unitGroups.weight, ...unitGroups.volume, ...unitGroups.count].forEach(unit => {
          const option = document.createElement('option');
          option.value = unit;
          option.textContent = unit;
          unitSelect.appendChild(option);
        });
        if (preSelectedItem.unit) unitSelect.value = preSelectedItem.unit;
        unitField.appendChild(unitSelect);
        contentArea.appendChild(unitField);

        const typeField = document.createElement('div');
        const hiddenType = document.createElement('input');
        hiddenType.type = 'hidden';
        hiddenType.className = 'guided-input-execution-type';
        hiddenType.value = 'variable';
        typeField.appendChild(hiddenType);
        const explanationDiv = document.createElement('div');
        explanationDiv.style.cssText = 'padding: 8px; background: var(--bg-secondary, #f9fafb); border-radius: var(--radius-md); font-size: 12px; color: var(--text-secondary); line-height: 1.4;';
        explanationDiv.id = `guided-input-explanation-${inputId}`;
        explanationDiv.textContent = inventoryExecutionHelperText(preSelectedItem);
        typeField.appendChild(explanationDiv);
        contentArea.appendChild(typeField);

        inputContainer.appendChild(contentArea);
        const listEl = getGuidedInputListElement(type);
        if (listEl) listEl.appendChild(inputContainer);
        updateInputButtonsText();
        return;
      }

      // For 'previous_output' type, only show previous outputs
      // For 'inventory' type, show inventory items (but not previous outputs)
      let allCategorizedItems;

      if (type === 'previous_output') {
        // Only get previous step outputs
        const previousOutputs = window.ProcessModalPreviousOutputs.getPreviousStepOutputs(getCreatedSteps(), getEditingStepId());

        if (previousOutputs.length === 0) {
          const messageDiv = document.createElement('div');
          messageDiv.style.cssText = 'padding: 12px; background: var(--bg-secondary, #f9fafb); border-radius: var(--radius-md); color: var(--text-secondary); font-size: 13px;';
          messageDiv.textContent = 'No previous step outputs available. Create a step with outputs first.';
          contentArea.appendChild(messageDiv);
          inputContainer.appendChild(contentArea);
          const listEl = getGuidedInputListElement(type);
          if (listEl) listEl.appendChild(inputContainer);
          return;
        }

        allCategorizedItems = {
          raw_material: [],
          work_in_progress: [],
          final_product: [],
          previous_outputs: previousOutputs.map(output => ({
            source_output_id: output.source_output_id,
            name: output.name,
            unit: output.unit || '',
            category: 'previous_outputs',
            displayName: output.displayName || output.name,
            is_previous_output: true,
            step_number: output.step_number,
            quantity: output.quantity,
            inventory_type: output.inventory_type || null
          }))
        };
      } else {
        // Load inventory items (now returns categorized object)
        const categorizedItems = await loadInventoryItems();
        allCategorizedItems = {
          ...categorizedItems,
          previous_outputs: [] // Don't include previous outputs in inventory dropdown
        };

        // Check if we have any items at all
        const totalItems = (allCategorizedItems.raw_material?.length || 0) +
                          (allCategorizedItems.work_in_progress?.length || 0) +
                          (allCategorizedItems.final_product?.length || 0);

        // A row being restored brings its own name, quantity and unit, so it is shown even with no stock.
        if (totalItems === 0 && !loadInputData) {
          // Show a message if no inventory items are available
          const messageDiv = document.createElement('div');
          messageDiv.style.cssText = 'padding: 12px; background: var(--bg-secondary, #f9fafb); border-radius: var(--radius-md); color: var(--text-secondary); font-size: 13px;';
          messageDiv.textContent = 'No inventory items available. Please add inventory items first.';
          contentArea.appendChild(messageDiv);
          inputContainer.appendChild(contentArea);
          const listEl = getGuidedInputListElement(type);
          if (listEl) listEl.appendChild(inputContainer);
          return;
        }
      }

      // Name field with searchable dropdown
      const nameField = document.createElement('div');
      nameField.style.marginBottom = '12px';
      const nameLabel = document.createElement('label');
      nameLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 4px;';
      nameLabel.textContent = type === 'previous_output' ? 'Previous Step Output' : 'Inventory Item';
      nameField.appendChild(nameLabel);

      // Filter out already selected items from each category
      const filteredCategorized = {
        raw_material: (allCategorizedItems.raw_material || []).filter(item => !selectedInventoryItems.has(item.name)),
        work_in_progress: (allCategorizedItems.work_in_progress || []).filter(item => !selectedInventoryItems.has(item.name)),
        final_product: (allCategorizedItems.final_product || []).filter(item => !selectedInventoryItems.has(item.name)),
        previous_outputs: untakenPreviousOutputs(allCategorizedItems.previous_outputs || [])
      };

      const nameDropdown = createInventorySearchableDropdown(
        filteredCategorized,
        (item) => {
          // When item is selected, update unit if available
          const unitSelect = inputContainer.querySelector('.guided-input-unit');
          if (unitSelect && item.unit) {
            unitSelect.value = item.unit;
          }
          // If it's a previous output, also auto-fill quantity
          if (item.is_previous_output && item.quantity !== null && item.quantity !== undefined) {
            const quantityInput = inputContainer.querySelector('.guided-input-quantity');
            if (quantityInput) {
              quantityInput.value = item.quantity;
            }
          }
          // Mark this item as selected (use the actual name, not displayName)
          if (item.is_previous_output) {
            inputContainer.dataset.previousOutputDisplayName = previousOutputLabel(item);
            if (item.source_output_id) inputContainer.dataset.sourceOutputId = item.source_output_id;
            else delete inputContainer.dataset.sourceOutputId;
            // Previous outputs carry an explicit type (intermediate/final) from the output definition.
            if (item.inventory_type === 'work_in_progress' || item.inventory_type === 'final_product') {
              inputContainer.dataset.expectedInventoryType = item.inventory_type;
              if (typeof inputContainer._applyExpectedTypeUI === 'function') {
                inputContainer._applyExpectedTypeUI();
              }
            } else if (type === 'previous_output') {
              // Default previous outputs to Intermediate when not specified.
              inputContainer.dataset.expectedInventoryType = 'work_in_progress';
              if (typeof inputContainer._applyExpectedTypeUI === 'function') {
                inputContainer._applyExpectedTypeUI();
              }
            }
          } else {
            selectedInventoryItems.add(item.name);
            if (type === 'inventory' && item.category && item.category !== 'previous_outputs') {
              inputContainer.dataset.expectedInventoryType = item.category;
              if (typeof inputContainer._applyExpectedTypeUI === 'function') {
                inputContainer._applyExpectedTypeUI();
              }
            }
          }
          // Update the dropdown to exclude this item from other inputs
          updateInventoryDropdowns();
          // Update name display in header directly with the item name (not displayName)
          if (item.name) {
            nameDisplay.textContent = item.name;
            nameDisplay.style.display = 'inline';
            titleSpan.style.display = 'none';
          }
          if (type === 'inventory') {
            const explanation = document.getElementById('guided-input-explanation-' + inputId);
            if (explanation) explanation.textContent = inventoryExecutionHelperText(item);
          }
        },
        inputContainer,
        type === 'previous_output' ? 'Search previous step outputs...' : null,
        selectedInventoryItems
      );
      nameField.appendChild(nameDropdown);
      contentArea.appendChild(nameField);

      // Inventory type hint (raw / intermediate / final) persisted on the step input.
      // Needed so execution can default the correct picker tab even when inventory is missing.
      if (type === 'inventory') {
        const typeField = document.createElement('div');
        typeField.style.marginBottom = '12px';
        const typeLabel = document.createElement('label');
        typeLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 6px;';
        typeLabel.textContent = 'Inventory type';
        typeField.appendChild(typeLabel);

        const seg = document.createElement('div');
        seg.className = 'flow-mode-segmented';
        seg.setAttribute('role', 'group');
        seg.setAttribute('aria-label', 'Inventory type');
        seg.style.marginBottom = '0';

        function normalizeInvCat(v) {
          v = String(v || '').toLowerCase().trim();
          if (v === 'intermediate' || v === 'wip') return 'work_in_progress';
          if (v === 'final') return 'final_product';
          if (!v) return 'raw_material';
          return v;
        }

        function applyExpectedTypeUI() {
          // A row saved with no kind has none pressed.
          const kind = inputContainer.dataset.expectedInventoryType;
          const current = !kind && inputContainer.dataset.savedRow ? '' : normalizeInvCat(kind);
          seg.querySelectorAll('.flow-mode-segment[data-inventory-cat]').forEach(function(btn) {
            const on = btn.getAttribute('data-inventory-cat') === current;
            btn.classList.toggle('flow-mode-segment--active', !!on);
            btn.setAttribute('aria-pressed', on ? 'true' : 'false');
          });
        }

        [
          { key: 'raw_material', label: 'Raw materials' },
          { key: 'work_in_progress', label: 'Intermediate' },
          { key: 'final_product', label: 'Final products' }
        ].forEach(function(opt) {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'flow-mode-segment';
          btn.setAttribute('data-inventory-cat', opt.key);
          btn.setAttribute('aria-pressed', 'false');
          btn.textContent = opt.label;
          btn.addEventListener('click', function() {
            inputContainer.dataset.expectedInventoryType = opt.key;
            applyExpectedTypeUI();
          });
          seg.appendChild(btn);
        });

        typeField.appendChild(seg);
        contentArea.appendChild(typeField);
        inputContainer._applyExpectedTypeUI = applyExpectedTypeUI;
        applyExpectedTypeUI();
      }

      // Listen for changes to the name input
      const nameInput = nameDropdown.querySelector('.searchable-dropdown-input');
      if (nameInput) {
        nameInput.addEventListener('input', updateNameDisplay);
        nameInput.addEventListener('blur', updateNameDisplay);
      }

      // Quantity field (required for inventory items)
      const quantityField = document.createElement('div');
      quantityField.style.marginBottom = '12px';
      const quantityLabel = document.createElement('label');
      quantityLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 4px;';
      quantityLabel.innerHTML = 'Quantity <span style="color: var(--error, #ef4444);">*</span>';
      quantityField.appendChild(quantityLabel);
      const quantityInput = document.createElement('input');
      quantityInput.type = 'number';
      quantityInput.className = 'guided-input-quantity';
      quantityInput.placeholder = 'e.g. 1';
      quantityInput.step = '0.01';
      quantityInput.min = '0.01';
      quantityInput.required = true;
      quantityInput.setAttribute('data-inventory-required', 'true');
      quantityInput.style.cssText = 'width: 100%; padding: 8px 12px; border-radius: var(--radius-md); border: 1px solid var(--border-default); font-size: 13px;';
      quantityField.appendChild(quantityInput);
      contentArea.appendChild(quantityField);

      // Unit dropdown (required for inventory items)
      const unitField = document.createElement('div');
      unitField.style.marginBottom = '12px';
      const unitLabel = document.createElement('label');
      unitLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 4px;';
      unitLabel.innerHTML = 'Unit <span style="color: var(--error, #ef4444);">*</span>';
      unitField.appendChild(unitLabel);
      const unitSelect = document.createElement('select');
      unitSelect.className = 'guided-input-unit form-select';
      unitSelect.required = true;
      unitSelect.setAttribute('data-inventory-required', 'true');
      unitSelect.style.cssText = 'width: 100%; padding: 8px 12px; border-radius: var(--radius-md); border: 1px solid var(--border-default); background: var(--bg-card); font-size: 13px;';
      const emptyUnitOption = document.createElement('option');
      emptyUnitOption.value = '';
      emptyUnitOption.textContent = 'Select unit';
      unitSelect.appendChild(emptyUnitOption);
      [...unitGroups.weight, ...unitGroups.volume, ...unitGroups.count].forEach(unit => {
        const option = document.createElement('option');
        option.value = unit;
        option.textContent = unit;
        unitSelect.appendChild(option);
      });
      unitField.appendChild(unitSelect);
      contentArea.appendChild(unitField);

      // Inventory: always select from stock at execution (same as raw materials); no execution-type dropdown.
      if (type === 'inventory') {
        const typeField = document.createElement('div');
        const hiddenType = document.createElement('input');
        hiddenType.type = 'hidden';
        hiddenType.className = 'guided-input-execution-type';
        hiddenType.value = 'variable';
        typeField.appendChild(hiddenType);
        const explanationDiv = document.createElement('div');
        explanationDiv.style.cssText = 'padding: 8px; background: var(--bg-secondary, #f9fafb); border-radius: var(--radius-md); font-size: 12px; color: var(--text-secondary); line-height: 1.4;';
        explanationDiv.id = `guided-input-explanation-${inputId}`;
        explanationDiv.textContent = inventoryExecutionHelperText(null);
        typeField.appendChild(explanationDiv);
        contentArea.appendChild(typeField);
      }
    } else {
      // New Input

      // Name field
      const nameField = document.createElement('div');
      nameField.style.marginBottom = '12px';
      const nameLabel = document.createElement('label');
      nameLabel.style.cssText = 'display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 4px;';
      nameLabel.textContent = 'Name';
      nameField.appendChild(nameLabel);
      const nameInput = document.createElement('input');
      nameInput.type = 'text';
      nameInput.className = 'guided-input-name';
      nameInput.placeholder = 'e.g., Water, Additive';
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
      quantityInput.className = 'guided-input-quantity';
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
      unitSelect.className = 'guided-input-unit form-select';
      unitSelect.style.cssText = 'width: 100%; padding: 8px 12px; border-radius: var(--radius-md); border: 1px solid var(--border-default); background: var(--bg-card); font-size: 13px;';
      [...unitGroups.weight, ...unitGroups.volume, ...unitGroups.count].forEach(unit => {
        const option = document.createElement('option');
        option.value = unit;
        option.textContent = unit;
        unitSelect.appendChild(option);
      });
      unitField.appendChild(unitSelect);
      contentArea.appendChild(unitField);

      const typeField = buildNewMaterialExecutionTypeField(inputId);
      contentArea.appendChild(typeField);
    }

    inputContainer.appendChild(contentArea);
    if (type === 'new') syncGuidedNewInputExecutionSegments(inputContainer);
    const listEl = getGuidedInputListElement(type);
    if (loadInputData) {
      await window.ProcessModalInputRestore.populateGuidedInputFromLoadData(inputContainer, loadInputData, type, {
        selectedInventoryItems, loadInventoryItems, syncGuidedNewInputExecutionSegments
      });
      return inputContainer;
    }
    if (listEl) listEl.appendChild(inputContainer);
    updateInputButtonsText();
  }

  function updateInputsStickySummaryBar() {
    const countEl = document.getElementById('guided-inputs-sticky-count');
    const clearBtn = document.getElementById('guided-inputs-sticky-clear');
    if (!countEl) return;
    const n = getAllGuidedInputElements().length;
    countEl.textContent = n === 1 ? '1 input' : n + ' inputs';
    if (clearBtn) {
      clearBtn.disabled = n === 0;
      clearBtn.setAttribute('aria-disabled', n === 0 ? 'true' : 'false');
    }
  }

  function clearAllGuidedInputs() {
    const ids = getAllGuidedInputElements().map(function(el) { return el.id; }).filter(Boolean);
    ids.forEach(function(id) { window.removeGuidedInput(id); });
    selectedInventoryItems.clear();
    updateInputButtonsText();
    if (typeof window.renderInventoryItemCards === 'function') window.renderInventoryItemCards();
    if (typeof window.renderPreviousOutputsList === 'function') window.renderPreviousOutputsList();
  }

  // Update input button text based on number of inputs in unified list
  function updateInputButtonsText() {
    const unifiedList = document.getElementById('guided-inputs-list-unified');
    const totalCount = unifiedList ? unifiedList.querySelectorAll(':scope > div').length : 0;
    const label = totalCount > 0 ? '+ Add another' : '+ Add input';

    const inventoryBtnText = document.getElementById('add-another-inventory-text');
    const newBtnText = document.getElementById('add-another-new-text');
    if (inventoryBtnText) inventoryBtnText.textContent = label;
    if (newBtnText) newBtnText.textContent = label;
    updateInputsStickySummaryBar();
  }

  // Summary under item name. Raw: none (user selects at execution). Intermediate/final: process name, unit.
  // Inventory category (Raw / Intermediate / Final): same flow-mode-segmented control as outputs expiry / Ready date
  function applyGuidedInventoryCategoryUI() {
    const cat = window._guidedInventoryCat || 'raw_material';
    document.querySelectorAll('#guided-inventory-category-tabs .flow-mode-segment[data-inventory-cat]').forEach(function(btn) {
      const on = btn.getAttribute('data-inventory-cat') === cat;
      btn.classList.toggle('flow-mode-segment--active', !!on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    document.querySelectorAll('#guided-inventory-cards-container .guided-inventory-cat-panel').forEach(function(el) {
      el.style.display = el.getAttribute('data-inventory-cat') === cat ? '' : 'none';
    });
  }

  // Render inventory cards by category (one visible panel at a time); each card expandable with full metadata.
  async function renderInventoryItemCards() {
    const container = document.getElementById('guided-inventory-cards-container');
    const catTabsWrap = document.getElementById('guided-inventory-category-tabs');
    if (!container) return;
    container.innerHTML = '';
    if (catTabsWrap) catTabsWrap.style.display = 'none';

    const categorized = await loadInventoryItems();
    const sections = [
      { key: 'raw_material', items: categorized.raw_material || [] },
      { key: 'work_in_progress', items: categorized.work_in_progress || [] },
      { key: 'final_product', items: categorized.final_product || [] }
    ];

    const availableByKey = { raw_material: 0, work_in_progress: 0, final_product: 0 };
    let totalAvailable = 0;
    sections.forEach(function(sec) {
      const available = (sec.items || []).filter(function(item) { return item && item.name && !selectedInventoryItems.has(item.name); });
      availableByKey[sec.key] = available.length;
      totalAvailable += available.length;
    });

    const totalItems = (categorized.raw_material || []).length + (categorized.work_in_progress || []).length + (categorized.final_product || []).length;
    if (totalAvailable === 0) {
      const msg = document.createElement('p');
      msg.style.cssText = 'font-size: 13px; color: var(--text-secondary); margin: 0; padding: 8px 0;';
      msg.textContent = totalItems === 0
        ? 'No inventory items available. Add inventory items first.'
        : 'All available items have been added. Expand an input above to edit.';
      container.appendChild(msg);
      return;
    }

    if (catTabsWrap) catTabsWrap.style.display = '';

    const order = ['raw_material', 'work_in_progress', 'final_product'];
    let resolvedCat = window._guidedInventoryCat;
    if (!resolvedCat || availableByKey[resolvedCat] === 0) {
      resolvedCat = null;
      for (let i = 0; i < order.length; i++) {
        if (availableByKey[order[i]] > 0) {
          resolvedCat = order[i];
          break;
        }
      }
      if (!resolvedCat) resolvedCat = 'raw_material';
    }
    window._guidedInventoryCat = resolvedCat;

    function emptyCategoryMessage(secKey, totalInCat, availLen) {
      const p = document.createElement('p');
      p.style.cssText = 'font-size: 13px; color: var(--text-secondary); margin: 0; padding: 8px 0;';
      if (totalInCat === 0) {
        if (secKey === 'raw_material') p.textContent = 'No raw materials in inventory yet.';
        else if (secKey === 'work_in_progress') p.textContent = 'No intermediate items in inventory yet.';
        else p.textContent = 'No final products in inventory yet.';
      } else if (availLen === 0) {
        p.textContent = 'All items in this category have been added.';
      }
      return p;
    }

    function buildInventoryCard(item) {
      const card = document.createElement('div');
      card.className = 'guided-inventory-card';
      const summary = inventoryCardSummary(item);
      const metaHtml = inventoryCardMetadataHtml(item);

      const headerRow = document.createElement('div');
      headerRow.className = 'card-header-row';
      // audited: item.name goes through escapeHtmlForText(); summary is pre-escaped by
      // inventoryCardSummary() then additionally quote-escaped for the title attribute context
      // nosemgrep: innerhtml-string-concat
      headerRow.innerHTML =
        '<div class="card-header-text">' +
          '<span class="card-name">' + escapeHtmlForText(item.name) + '</span>' +
          (summary ? '<span class="card-summary" title="' + summary.replace(/"/g, '&quot;') + '">' + summary + '</span>' : '') +
        '</div>' +
        '<button type="button" class="card-expand-btn" aria-label="Toggle details"><svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 12 15 18 9"></polyline></svg></button>';

      const metaBlock = document.createElement('div');
      metaBlock.className = 'card-meta-block';
      metaBlock.style.display = 'none';
      const metaContent = document.createElement('div');
      metaContent.innerHTML = metaHtml;
      metaBlock.appendChild(metaContent);

      const addFooter = document.createElement('div');
      addFooter.className = 'card-add-footer';
      const openBtn = document.createElement('button');
      openBtn.type = 'button';
      openBtn.className = 'card-add-btn btn btn-primary btn-sm';
      openBtn.textContent = 'Add as input';

      const inlineWrap = document.createElement('div');
      inlineWrap.className = 'guided-inv-inline-add';
      inlineWrap.style.cssText = 'display: none; margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--border-light, #eee);';
      const qtyLab = document.createElement('label');
      qtyLab.style.cssText = 'display:block;font-size:12px;color:var(--text-secondary);margin-bottom:4px;';
      qtyLab.innerHTML = 'Quantity <span style="color:var(--error,#ef4444)">*</span>';
      const qtyIn = document.createElement('input');
      qtyIn.type = 'number';
      qtyIn.step = '0.01';
      qtyIn.min = '0.01';
      qtyIn.placeholder = 'e.g. 1';
      qtyIn.style.cssText = 'width:100%;padding:8px 12px;border-radius:var(--radius-md);border:1px solid var(--border-default);font-size:13px;margin-bottom:10px;box-sizing:border-box;';
      const unitLab = document.createElement('label');
      unitLab.style.cssText = 'display:block;font-size:12px;color:var(--text-secondary);margin-bottom:4px;';
      unitLab.innerHTML = 'Unit <span style="color:var(--error,#ef4444)">*</span>';
      const unitSel = document.createElement('select');
      unitSel.className = 'form-select';
      unitSel.style.cssText = 'width:100%;padding:8px 12px;border-radius:var(--radius-md);border:1px solid var(--border-default);background:var(--bg-card);font-size:13px;margin-bottom:10px;box-sizing:border-box;';
      const emptyU = document.createElement('option');
      emptyU.value = '';
      emptyU.textContent = 'Select unit';
      unitSel.appendChild(emptyU);
      [...unitGroups.weight, ...unitGroups.volume, ...unitGroups.count].forEach(function(unit) {
        const o = document.createElement('option');
        o.value = unit;
        o.textContent = unit;
        unitSel.appendChild(o);
      });
      if (item.unit) unitSel.value = item.unit;

      const confirmBtn = document.createElement('button');
      confirmBtn.type = 'button';
      confirmBtn.className = 'btn btn-primary btn-sm';
      confirmBtn.style.cssText = 'width:100%;margin-top:4px;';
      confirmBtn.textContent = 'Click to add';

      inlineWrap.appendChild(qtyLab);
      inlineWrap.appendChild(qtyIn);
      inlineWrap.appendChild(unitLab);
      inlineWrap.appendChild(unitSel);
      inlineWrap.appendChild(confirmBtn);

      openBtn.addEventListener('click', function(e) {
        e.stopPropagation();
        openBtn.style.display = 'none';
        inlineWrap.style.display = 'block';
      });
      confirmBtn.addEventListener('click', function(e) {
        e.stopPropagation();
        const q = parseFloat(qtyIn.value, 10);
        const u = unitSel.value;
        if (!q || q <= 0 || isNaN(q)) {
          if (window.showNotification) window.showNotification('error', 'Quantity required', 'Enter a positive quantity.');
          else alert('Enter a positive quantity.');
          return;
        }
        if (!u) {
          if (window.showNotification) window.showNotification('error', 'Unit required', 'Select a unit.');
          else alert('Select a unit.');
          return;
        }
        (async function() {
          await window.addGuidedInput('inventory', true, Object.assign({}, item, { quantity: q, unit: u, executionType: 'variable' }));
          window.renderInventoryItemCards();
          updateInputButtonsText();
          const unified = document.getElementById('guided-inputs-list-unified');
          if (unified && unified.firstElementChild) {
            unified.firstElementChild.scrollIntoView({ behavior: 'smooth', block: 'start' });
          }
        })();
      });

      addFooter.appendChild(openBtn);
      addFooter.appendChild(inlineWrap);
      metaBlock.appendChild(addFooter);

      const expandBtn = headerRow.querySelector('.card-expand-btn');

      function toggleExpand() {
        const open = card.classList.toggle('expanded');
        metaBlock.style.display = open ? 'block' : 'none';
      }
      headerRow.addEventListener('click', function(e) {
        if (e.target.closest('.card-expand-btn')) return;
        toggleExpand();
      });
      expandBtn.addEventListener('click', function(e) {
        e.stopPropagation();
        toggleExpand();
      });

      card.appendChild(headerRow);
      card.appendChild(metaBlock);
      return card;
    }

    sections.forEach(function(sec) {
      const available = (sec.items || []).filter(function(item) { return item && item.name && !selectedInventoryItems.has(item.name); });
      const totalInCat = (sec.items || []).filter(function(item) { return item && item.name; }).length;

      const panel = document.createElement('div');
      panel.className = 'guided-inventory-cat-panel';
      panel.setAttribute('data-inventory-cat', sec.key);

      if (available.length === 0) {
        panel.appendChild(emptyCategoryMessage(sec.key, totalInCat, available.length));
      } else {
        available.forEach(function(item) {
          panel.appendChild(buildInventoryCard(item));
        });
      }
      container.appendChild(panel);
    });

    if (typeof window.applyGuidedInventoryCategoryUI === 'function') window.applyGuidedInventoryCategoryUI();
  }

  // Render list of previous step outputs in "Outputs from previous steps" tab; click to add as input.
  function renderPreviousOutputsList() {
    const container = document.getElementById('guided-previous-outputs-container');
    if (!container) return;
    container.innerHTML = '';
    const outputs = window.ProcessModalPreviousOutputs.getPreviousStepOutputs(getCreatedSteps(), getEditingStepId());
    const available = untakenPreviousOutputs(outputs);
    showLinkProblems(available);
    if (available.length === 0) {
      const msg = document.createElement('p');
      msg.style.cssText = 'font-size: 13px; color: var(--text-secondary); margin: 0; padding: 8px 0;';
      msg.textContent = outputs.length === 0
        ? 'No previous step outputs available. Create a step with outputs first, then add another step.'
        : 'All available outputs have been added. Expand an input above to edit.';
      container.appendChild(msg);
      return;
    }
    available.forEach(function(item) {
      const displayName = previousOutputLabel(item);
      const row = document.createElement('button');
      row.type = 'button';
      row.style.cssText = 'display: flex; align-items: center; justify-content: space-between; gap: 12px; width: 100%; padding: 12px 14px; border: 1px solid var(--border-default, #e5e7eb); border-radius: var(--radius-md); background: var(--bg-card, #fff); color: var(--text-primary); font-size: 13px; text-align: left; cursor: pointer; transition: background 0.15s, border-color 0.15s;';
      // nosemgrep: innerhtml-string-concat -- audited: all dynamic values here go through escapeHtmlForText()
      row.innerHTML = '<span style="font-weight: 600;">' + escapeHtmlForText(displayName) + '</span>' +
        (item.unit ? '<span style="font-size: 11px; color: var(--text-tertiary);">' + escapeHtmlForText(item.unit) + '</span>' : '');
      row.onmouseenter = function() { row.style.background = 'var(--bg-secondary, #f9fafb)'; row.style.borderColor = 'var(--primary, #3b82f6)'; };
      row.onmouseleave = function() { row.style.background = 'var(--bg-card, #fff)'; row.style.borderColor = 'var(--border-default, #e5e7eb)'; };
      row.onclick = async function() {
        await window.addGuidedInput('previous_output', false, item);
        window.renderPreviousOutputsList();
        updateInputButtonsText();
      };
      container.appendChild(row);
    });
  }

  // Update all inventory dropdowns to exclude selected items
  function updateInventoryDropdowns() {
    const allInputs = getAllGuidedInputElements();
    allInputs.forEach(inputEl => {
      const nameInput = inputEl.querySelector('.guided-input-name.searchable-dropdown-input');
      if (nameInput) {
        // This is an inventory input - we'd need to rebuild the dropdown
        // For now, we'll just filter on the fly when showing dropdown
      }
    });
  }

  // Remove guided input
  function removeGuidedInput(inputId) {
    const inputElement = document.getElementById(inputId);
    if (inputElement) {
      const wasInventory = inputElement.dataset.inputType === 'inventory';
      const wasPreviousOutput = inputElement.dataset.inputType === 'previous_output';
      const nameInput = inputElement.querySelector('.guided-input-name.searchable-dropdown-input');
      if (nameInput && nameInput.value && wasInventory) {
        selectedInventoryItems.delete(nameInput.value.trim());
      }
      inputElement.remove();
      updateInputButtonsText();
      if (wasInventory && typeof window.renderInventoryItemCards === 'function') {
        window.renderInventoryItemCards();
      }
      if (wasPreviousOutput && typeof window.renderPreviousOutputsList === 'function') {
        window.renderPreviousOutputsList();
      }
    }
  }

    return {
      addGuidedInput,
      clearAllGuidedInputs,
      applyGuidedInventoryCategoryUI,
      renderInventoryItemCards,
      renderPreviousOutputsList,
      removeGuidedInput,
      updateInputButtonsText
    };
  }

  window.ProcessModalInputs = Object.freeze({ create: createInputActions });
})();
