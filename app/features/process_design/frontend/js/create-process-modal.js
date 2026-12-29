(function() {
  'use strict';

  const {
    summaryInputDisplayName,
    summaryOutputDisplayName,
    isCustomExecutionPrompt,
    countLabeledExecutionPrompts,
    normalisePromptOptions,
    base64ToBlob,
    escapeHtmlForText
  } = window.ProcessModalUtils;
  const {
    mapSessionInputsToApiPayloadFromRows,
    mapSessionOutputsToApiPayload,
    validateInventoryInputsFromSession,
    buildExecutionPromptsForApiFromSession,
    wizardSessionHasDraftStepData,
    mapSessionInputsToSummaryRows,
    mapApiInputToWizardSessionInput,
    mapApiOutputToWizardSessionOutput
  } = window.ProcessModalMappers;
  const {
    applyProcessFlowWizardFreshStart,
    bindProcessFlowWizardExitCleanup,
    clearProcessFlowWizardRecoveryState,
    getDraftKey,
    getFlowWizardPageSlug,
    getProcessFlowSpaStorageKey,
    isProcessFlowSpaPage,
    isProcessFlowWizardPage,
    loadWizardSessionMergeBase,
    migrateProcessFlowSpaStorage,
    shouldMergePersistSpaFormFields,
    replaceWizardUrl,
    isOnOwnUrl
  } = window.ProcessModalSession;
  const {
    formatStep4ModeLabel,
    buildOutputModeSegmentRow,
    syncOutputExpiryModeSegments,
    syncOutputReadyDateModeSegments,
    initGuidedOutputsListModeSegments,
    applyNewMaterialExecutionExplanation,
    syncGuidedNewInputExecutionSegments,
    buildNewMaterialExecutionTypeField,
    initGuidedNewInputExecutionSegments,
    syncStep4ModeSegments,
    updateStep4SummaryBar,
    initStep4SegmentControls
  } = window.ProcessModalControls;
  const {
    syncDocInlineDisabledState,
    ensureDocFileListener,
    loadAttachedStepDocs,
    getPendingGuidedDocFileUpload,
    setPendingGuidedDocFileUpload
  } = window.ProcessModalDocs;
  const {
    deriveTraceabilityModes,
    formatTraceabilityModeLabel,
    formatOutputExpirySummary,
    formatOutputReadySummary,
    buildStepSummaryWarnings
  } = window.ProcessModalSummaryUtils;
  const {
    countNamedStepInputs,
    countNamedStepOutputs,
    mergeDraftCreatedStepsIntoApiSteps,
    sortStepsForDisplay
  } = window.ProcessModalStepData;
  const {
    getGuidedInputListElement,
    getAllGuidedInputElements,
    collectCurrentInputs,
    collectCurrentOutputs,
    collectCurrentPrompts,
    collapseAllInputs,
    collapseAllOutputs,
    toggleInputExpand,
    toggleOutputExpand
  } = window.ProcessModalRows;
  const restorePromptList = window.ProcessModalPromptRestore.create({ normalisePromptOptions });
  const restoreDocFields = window.ProcessModalDocRestore.create({
    syncDocInlineDisabledState,
    setPendingGuidedDocFileUpload
  });
  // Unit groups (matching flows2.html)
  const unitGroups = {
    weight: ['kg', 'g'],
    volume: ['L', 'mL'],
    count: ['pcs', 'units']
  };
  const processModalOutputActions = window.ProcessModalOutputs.create({
    unitGroups,
    buildOutputModeSegmentRow,
    collapseAllOutputs,
    syncOutputExpiryModeSegments,
    syncOutputReadyDateModeSegments,
    toggleOutputExpand
  });
  const { updateOutputButtonText } = processModalOutputActions;
  const selectedInventoryItems = new Set(); // Track selected inventory items to prevent duplicates
  const {
    inventoryCardSummary,
    inventoryExecutionHelperText,
    inventoryCardMetadataHtml
  } = window.ProcessModalInventoryCards;
  const loadInventoryItems = window.ProcessModalInventoryLoader.loadInventoryItems;
  const createInventorySearchableDropdown = window.ProcessModalInventoryDropdown.createInventorySearchableDropdown;
  const processModalInputActions = window.ProcessModalInputs.create({
    buildNewMaterialExecutionTypeField,
    collapseAllInputs,
    createInventorySearchableDropdown,
    escapeHtmlForText,
    getAllGuidedInputElements,
    getCreatedSteps: function() { return createdSteps; },
    getEditingStepId: function() { return editingStepId; },
    getGuidedInputListElement,
    areStepsLoaded: function() { return stepsLoaded; },
    inventoryCardMetadataHtml,
    inventoryCardSummary,
    inventoryExecutionHelperText,
    loadInventoryItems,
    selectedInventoryItems,
    syncGuidedNewInputExecutionSegments,
    toggleInputExpand,
    unitGroups
  });
  const { updateInputButtonsText } = processModalInputActions;
  const restoreControls = window.ProcessModalRestoreControls.create({
    updateInputButtonsText,
    updateOutputButtonText,
    syncStep4ModeSegments,
    updateStep4SummaryBar
  });
  const {
    collectSpaWizardOutputsPayload,
    preserveCreatedStepsIoFromPrev
  } = window.ProcessModalSpaPayloads;
  
  let currentStep = 1;
  const totalSteps = 4;
  let guidedInputs = [];
  let guidedOutputs = [];
  let guidedPrompts = [];
  let createdSteps = []; // Track steps created in this session
  let stepsLoaded = false; // Until they are, an input can't be checked against them
  const SLOW_LOAD_MS = 15000;
  let slowLoadTimer = null;
  let wizardReady = false; // what was saved is back on the page and its buttons work
  let stepNotLoaded = false; // the step in ?edit= could not be read
  let editingStepId = null; // Track which step is being edited (if resuming draft)
  let isRestoringDraft = false; // Flag to prevent step reset during draft restoration
  let isEditingExistingProcess = false; // True when modal was opened for a non-draft process with steps (show list + Edit / Add new step)
  let isStartNewOverwriteDraft = false; // True when user chose "Start New" on resume draft — save/finish should overwrite old draft steps
  let startNewOldStepIds = []; // Step IDs that existed when user clicked Start New; we delete these on save draft or finish
  let processFlowWizardInitGeneration = 0;

  // Get draft key for current process




  /** When true, serializeSpaWizardState merges missing DOM fields from session (summary page has no wizard form). */








  const serializeSpaWizardState = window.ProcessModalSpaPayloads.createStateSerializer({
    shouldMergePersistSpaFormFields,
    loadWizardSessionMergeBase,
    getAllGuidedInputElements,
    collectCurrentPrompts,
    getCreatedSteps: function() { return createdSteps; },
    getEditingStepId: function() { return editingStepId; },
    getFlowWizardPageSlug,
    getPendingGuidedDocFileUpload
  });

  window.persistSpaWizardState = function() {
    if (!isProcessFlowSpaPage()) return;
    try {
      const payload = serializeSpaWizardState();
      sessionStorage.setItem(getProcessFlowSpaStorageKey(), JSON.stringify(payload));
    } catch (e) {
      console.warn('persistSpaWizardState failed', e);
    }
  };

  /**
   * Persist without an in-progress step draft (empty step fields, no doc file payload).
   * Keeps process id, workflowProcessName, and createdSteps.
   * Required when the current route has no wizard DOM (e.g. next-steps): plain persistSpaWizardState
   * would merge the previous session snapshot back in and repopulate the next step.
   * Also call after saving a step so session does not still look like an unsaved draft (blocks Finish).
   */
  function persistClearedWizardDraftState() {
    if (!isProcessFlowSpaPage()) return;
    try {
      const prev = loadWizardSessionMergeBase() || {};
      const pid =
        new URLSearchParams(window.location.search || '').get('id') || prev.processId || null;
      const payload = window.ProcessModalSpaPayloads.buildClearedDraftPayload(
        prev,
        pid,
        createdSteps
      );
      sessionStorage.setItem(getProcessFlowSpaStorageKey(), JSON.stringify(payload));
    } catch (e) {
      console.warn('persistClearedWizardDraftState failed', e);
    }
  }

  const applyOutputPayloadToLastContainer = window.ProcessModalOutputRestore.create({
    syncOutputExpiryModeSegments,
    syncOutputReadyDateModeSegments
  });

  window.restoreSpaWizardState = async function(options) {
    if (!isProcessFlowSpaPage()) return;
    const isCurrent = options && typeof options.isCurrent === 'function' ? options.isCurrent : function() { return true; };
    if (!isCurrent()) return;
    migrateProcessFlowSpaStorage();
    const raw = sessionStorage.getItem(getProcessFlowSpaStorageKey());
    if (!raw) return;
    let data;
    try {
      data = JSON.parse(raw);
    } catch (e) {
      return;
    }
    if (!data || data.v !== 1) return;
    isRestoringDraft = true;
    const stepNameInput = document.getElementById('guided-step-name');
    const stepDescInput = document.getElementById('guided-step-description');
    if (stepNameInput) stepNameInput.value = data.stepName || '';
    if (stepDescInput) stepDescInput.value = data.stepDescription || '';
    const timingEl = document.querySelector('[data-step-timing]');
    if (timingEl && window.StepTiming) window.StepTiming.fill(timingEl, data.durationMinutes, data.waitMinutes);
    const workflowNameInput = document.getElementById('guided-process-workflow-name');
    if (workflowNameInput && Object.prototype.hasOwnProperty.call(data, 'workflowProcessName')) {
      workflowNameInput.value = data.workflowProcessName != null ? data.workflowProcessName : '';
    }
    // Server data is authoritative once a process exists. Session storage only
    // protects the form currently being composed between wizard pages.
    const hasPersistedProcess = !!new URLSearchParams(window.location.search || '').get('id');
    if (!hasPersistedProcess && Array.isArray(data.createdSteps)) {
      createdSteps = data.createdSteps;
    }
    if (Object.prototype.hasOwnProperty.call(data, 'editingStepId')) {
      // With nothing in the draft there is no step being edited, only one that was.
      editingStepId = (wizardSessionHasDraftStepData(data) && data.editingStepId) || null;
    }
    if (data.processId && typeof data.processId === 'string' && !new URLSearchParams(window.location.search || '').get('id')) {
      try {
        const u = new URL(window.location.href);
        u.searchParams.set('id', data.processId);
        replaceWizardUrl(u);
      } catch (e) {}
    }
    restoreDocFields(data);
    const listEl = getGuidedInputListElement('inventory');
    if (listEl) {
      listEl.innerHTML = '';
      selectedInventoryItems.clear();
      for (const inp of data.inputs || []) {
        if (!isCurrent()) return;
        try {
          if (inp.inputType === 'inventory' && inp.inventoryPreselected && inp.name) {
            const categorized = await loadInventoryItems();
            const allItems = [
              ...(categorized.raw_material || []),
              ...(categorized.work_in_progress || []),
              ...(categorized.final_product || [])
            ];
            const item = allItems.find(i => i.name === inp.name);
            if (item) {
              await window.addGuidedInput('inventory', true, {
                ...item,
                quantity: inp.quantity,
                unit: inp.unit,
                executionType: inp.executionType
              }, undefined);
              if (!isCurrent()) return;
              continue;
            }
          }
          if (inp.inputType === 'previous_output' && inp.name) {
            // Restored from the draft alone: the earlier steps may not have loaded yet.
            await window.addGuidedInput('previous_output', true, {
              ...inp,
              displayName: inp.previousOutputDisplayName || inp.name
            });
            if (!isCurrent()) return;
            continue;
          }
          const apiShape = {
            name: inp.name,
            quantity: inp.quantity,
            unit: inp.unit,
            is_variable: inp.is_variable,
            requires_inventory_selection: inp.requires_inventory_selection,
            source_output_id: inp.source_output_id,
            expected_inventory_type: inp.expected_inventory_type,
            saved: inp.saved
          };
          const container = await window.addGuidedInput(inp.inputType || 'new', true, undefined, apiShape);
          if (!isCurrent()) return;
          if (container && listEl) listEl.appendChild(container);
        } catch (err) {
          console.warn('restore input failed', err);
        }
      }
    }
    const outputsList = document.getElementById('guided-outputs-list');
    if (outputsList) {
      outputsList.innerHTML = '';
      for (const out of data.outputs || []) {
        if (!isCurrent()) return;
        await window.addGuidedOutput();
        if (!isCurrent()) return;
        await applyOutputPayloadToLastContainer(out);
      }
    }
    restorePromptList(data.prompts || []);
    restoreControls(data);
    isRestoringDraft = false;
  };
  
  // Restore a step's data into the form (name, description, inputs, outputs, execution_prompts). Caller sets editingStepId.
  async function restoreStepIntoForm(step) {
    const stepNameInput = document.getElementById('guided-step-name');
    const stepDescInput = document.getElementById('guided-step-description');
    if (stepNameInput) stepNameInput.value = step.name || '';
    if (stepDescInput) stepDescInput.value = step.description || '';
    
    if (step.inputs && step.inputs.length > 0) {
      const inputContainers = await Promise.all(step.inputs.map(input => {
        const inputType = input.source_output_id ? 'previous_output' : (input.requires_inventory_selection ? 'inventory' : 'new');
        return window.addGuidedInput(inputType, true, undefined, input);
      }));
      const listEl = getGuidedInputListElement('inventory');
      if (listEl) {
        inputContainers.forEach(c => listEl.appendChild(c));
      }
      updateInputButtonsText();
    }
    
    if (step.outputs && step.outputs.length > 0) {
      for (const output of step.outputs) {
        await window.addGuidedOutput();
        const outputContainers = document.querySelectorAll('#guided-outputs-list > div');
        const lastOutputContainer = outputContainers[outputContainers.length - 1];
        if (lastOutputContainer) {
          if (output.inventory_type === 'work_in_progress' || output.inventory_type === 'final_product') {
            lastOutputContainer.dataset.outputInventoryType = output.inventory_type;
          } else if (!lastOutputContainer.dataset.outputInventoryType) {
            lastOutputContainer.dataset.outputInventoryType = 'work_in_progress';
          }
          const nameInput = lastOutputContainer.querySelector('.guided-output-name');
          if (nameInput) {
            nameInput.value = output.name || '';
            nameInput.dispatchEvent(new Event('input'));
            nameInput.dispatchEvent(new Event('blur'));
          }
          const quantityInput = lastOutputContainer.querySelector('.guided-output-quantity');
          if (quantityInput && output.quantity !== null && output.quantity !== undefined) {
            quantityInput.value = output.quantity;
          }
          const unitSelect = lastOutputContainer.querySelector('.guided-output-unit');
          if (unitSelect && output.unit) unitSelect.value = output.unit;
          if (output.id) lastOutputContainer.dataset.outputId = output.id;
          const nameDisplay = lastOutputContainer.querySelector('.guided-output-name-display');
          const titleSpan = lastOutputContainer.querySelector('.guided-output-title');
          if (nameDisplay && titleSpan && output.name) {
            nameDisplay.textContent = output.name;
            nameDisplay.style.display = 'inline';
            titleSpan.style.display = 'none';
          }
          // Restore custom expiry sub-pane for this output
          const ce = (output.extra_data || {}).custom_expiry;
          const expiryModeEl = lastOutputContainer.querySelector('.guided-output-expiry-mode');
          const expiryValueEl = lastOutputContainer.querySelector('.guided-output-expiry-value');
          const expiryUnitEl = lastOutputContainer.querySelector('.guided-output-expiry-unit');
          const warningValueEl = lastOutputContainer.querySelector('.guided-output-expiry-warning-value');
          const warningUnitEl = lastOutputContainer.querySelector('.guided-output-expiry-warning-unit');
          const expiryFieldsWrap = lastOutputContainer.querySelector('.guided-output-expiry-fields');
          const fixedWrap = lastOutputContainer.querySelector('.guided-output-expiry-fixed-fields');
          const execHint = lastOutputContainer.querySelector('.guided-output-expiry-exec-hint');
          const enabled = !!(ce && ce.enabled);
          let mode = enabled ? (ce.mode || null) : null;
          if (enabled && !mode) {
            mode = (ce.set_at_execution || ce.set_during_execution) ? 'set_at_execution' : 'fixed_duration';
            if (ce.expiry_days != null) mode = 'fixed_duration';
          }
          if (expiryModeEl) {
            expiryModeEl.value = enabled ? (mode || 'fixed_duration') : 'none';
            const m = expiryModeEl.value;
            if (expiryFieldsWrap) expiryFieldsWrap.style.display = m !== 'none' ? 'block' : 'none';
            if (fixedWrap) fixedWrap.style.display = m === 'fixed_duration' ? 'block' : 'none';
            if (execHint) execHint.style.display = m === 'set_at_execution' ? 'block' : 'none';
          }
          if (enabled) {
            const durVal = ce.duration_value != null ? ce.duration_value : ce.expiry_days;
            const durUnit = ce.duration_unit || 'days';
            if (expiryValueEl && durVal != null) expiryValueEl.value = String(durVal);
            if (expiryUnitEl && durUnit) expiryUnitEl.value = durUnit;
            if (mode === 'fixed_duration') {
              const warnVal = ce.warning_value != null ? ce.warning_value : ce.warning_days;
              const warnUnit = ce.warning_unit || 'days';
              if (warningValueEl && warnVal != null) warningValueEl.value = String(warnVal);
              if (warningUnitEl && warnUnit) warningUnitEl.value = warnUnit;
            } else {
              // For set_at_execution, warning is set during execution (do not show / restore here)
              if (warningValueEl) warningValueEl.value = '';
              if (warningUnitEl) warningUnitEl.value = 'days';
            }
          }
          // Restore ready date sub-pane for this output (mode: none | fixed_duration | set_at_execution)
          const rd = (output.extra_data || {}).ready_date;
          const readyDateModeEl = lastOutputContainer.querySelector('.guided-output-ready-date-mode');
          const readyDateValueEl = lastOutputContainer.querySelector('.guided-output-ready-date-value');
          const readyDateUnitEl = lastOutputContainer.querySelector('.guided-output-ready-date-unit');
          const readyDateWarnValueEl = lastOutputContainer.querySelector('.guided-output-ready-date-warning-value');
          const readyDateWarnUnitEl = lastOutputContainer.querySelector('.guided-output-ready-date-warning-unit');
          const readyDateFieldsEl = lastOutputContainer.querySelector('.guided-output-ready-date-fields');
          const readyDateFixedEl = lastOutputContainer.querySelector('.guided-output-ready-date-fixed-fields');
          const readyDateExecHintEl = lastOutputContainer.querySelector('.guided-output-ready-date-exec-hint');
          const readyDateWarnWrapEl = lastOutputContainer.querySelector('.guided-output-ready-date-warning-wrap');
          if (readyDateModeEl) {
            const mode = (rd && rd.enabled && rd.mode) ? rd.mode : 'none';
            readyDateModeEl.value = mode;
            if (readyDateFieldsEl) readyDateFieldsEl.style.display = mode !== 'none' ? 'block' : 'none';
            if (readyDateFixedEl) readyDateFixedEl.style.display = mode === 'fixed_duration' ? 'block' : 'none';
            if (readyDateExecHintEl) readyDateExecHintEl.style.display = mode === 'set_at_execution' ? 'block' : 'none';
            if (readyDateWarnWrapEl) readyDateWarnWrapEl.style.display = mode === 'fixed_duration' ? 'block' : 'none';
          }
          if (rd && (rd.mode === 'fixed_duration' || (rd.enabled && rd.duration_value != null))) {
            if (readyDateValueEl && rd.duration_value != null) readyDateValueEl.value = String(rd.duration_value);
            if (readyDateUnitEl && rd.duration_unit) readyDateUnitEl.value = rd.duration_unit;
            if (readyDateWarnValueEl && rd.warning_value != null) readyDateWarnValueEl.value = String(rd.warning_value);
            if (readyDateWarnUnitEl && rd.warning_unit) readyDateWarnUnitEl.value = rd.warning_unit;
          }
          if (expiryModeEl) expiryModeEl.dispatchEvent(new Event('change', { bubbles: true }));
          if (readyDateModeEl) readyDateModeEl.dispatchEvent(new Event('change', { bubbles: true }));
        }
      }
    }
    
    if (step.execution_prompts && step.execution_prompts.length > 0) {
      const batchNumberModeEl = document.getElementById('guided-prompt-batch-number-mode');
      const evidenceModeEl = document.getElementById('guided-prompt-evidence-mode');
      if (batchNumberModeEl) batchNumberModeEl.value = 'dont_ask';
      if (evidenceModeEl) evidenceModeEl.value = 'dont_ask';
      for (const prompt of step.execution_prompts) {
        const isBatchNumber = (prompt.label || '').toLowerCase() === 'batch number';
        const isEvidence = prompt.type === 'evidence' || (prompt.label || '').toLowerCase() === 'evidence';
        if (isBatchNumber && batchNumberModeEl) {
          batchNumberModeEl.value = prompt.required !== false ? 'required' : 'optional';
          continue;
        }
        if (isEvidence && evidenceModeEl) {
          evidenceModeEl.value = prompt.required !== false ? 'required' : 'optional';
          continue;
        }
        if (!isBatchNumber && !isEvidence) {
          window.addGuidedPrompt();
          const promptContainers = document.querySelectorAll('#guided-prompts-list > div');
          const lastPromptContainer = promptContainers[promptContainers.length - 1];
          if (lastPromptContainer) {
            const labelInput = lastPromptContainer.querySelector('.guided-prompt-label');
            if (labelInput) {
              labelInput.value = prompt.label || '';
              labelInput.dispatchEvent(new Event('input'));
              labelInput.dispatchEvent(new Event('blur'));
            }
            const typeSelect = lastPromptContainer.querySelector('.guided-prompt-type');
            if (typeSelect && prompt.type) {
              typeSelect.value = prompt.type;
              typeSelect.dispatchEvent(new Event('change'));
            }
            const unitSelect = lastPromptContainer.querySelector('.guided-prompt-unit');
            if (unitSelect && prompt.unit) unitSelect.value = prompt.unit;
            const requiredSelect = lastPromptContainer.querySelector('.guided-prompt-required');
            if (requiredSelect) requiredSelect.value = prompt.required !== false ? 'true' : 'false';
            const optionsInput = lastPromptContainer.querySelector('.guided-prompt-options');
            if (optionsInput) optionsInput.value = normalisePromptOptions(prompt.options).join('\n');
            const labelDisplay = lastPromptContainer.querySelector('.guided-prompt-label-display');
            const titleSpan = lastPromptContainer.querySelector('.guided-prompt-title');
            if (labelDisplay && titleSpan && prompt.label) {
              labelDisplay.textContent = prompt.label;
              labelDisplay.style.display = 'inline';
              titleSpan.style.display = 'none';
            }
          }
        }
      }
    }
    syncStep4ModeSegments();
    updateStep4SummaryBar();
  }
  
  // "Start new" replaces the steps that were there. The server removes every one or none, so if another workflow uses
  // one of them this throws, saying which, and the recipe stays whole.
  async function removeOldSteps(processId) {
    if (!isStartNewOverwriteDraft || !startNewOldStepIds.length) return;
    try {
      await CoreAPI.deleteSteps(processId, startNewOldStepIds);
    } catch (error) {
      if (error.status === 409) throw new Error(`${error.message} The old steps are all still there.`);
      throw error;
    }
    startNewOldStepIds = [];
    isStartNewOverwriteDraft = false;
  }

  // Save draft to database
  window.saveDraft = async function() {
    if (isProcessFlowSpaPage() && typeof window.persistSpaWizardState === 'function') {
      window.persistSpaWizardState();
    }
    const stepName = document.getElementById('guided-step-name')?.value.trim() || '';
    const stepDescription = document.getElementById('guided-step-description')?.value.trim() || '';
    
    // Get process ID from URL
    const urlParams = new URLSearchParams(window.location.search);
    let processId = urlParams.get('id');
    if (!processId) {
      try {
        const snap = loadWizardSessionMergeBase();
        if (snap && snap.processId) processId = snap.processId;
      } catch (e) {}
    }
    
    try {
      // If no process ID, create a new draft process
      if (!processId) {
        // Create a draft process with a temporary name
        const processName = stepName || 'Untitled Process';
        const newProcess = await CoreAPI.createProcess({
          name: processName,
          description: stepDescription || '',
          is_draft: true
        });
        processId = newProcess.id;
        
        // Update URL to include the new process ID
        const newUrl = new URL(window.location);
        newUrl.searchParams.set('id', processId);
        replaceWizardUrl(newUrl);
      } else {
        await removeOldSteps(processId);
        // Mark existing process as draft
        await CoreAPI.updateProcess(processId, { is_draft: true });
      }
      
      // Collect current form data
      const inputs = collectCurrentInputs();
      const outputs = collectCurrentOutputs();
      const prompts = collectCurrentPrompts();
      
      // If we have a step name and form data, save the current step as a draft
      if (stepName && (inputs.length > 0 || outputs.length > 0 || prompts.length > 0)) {
        // Calculate step number (after possible deletion of old steps)
        let stepCount = createdSteps.length + 1;
        try {
          const processData = await CoreAPI.getProcess(processId);
          if (processData && processData.steps) {
            stepCount = processData.steps.length + 1;
          }
        } catch (err) {
          console.warn('Could not fetch process data to determine step count:', err);
        }
        
        const currentStepData = {
          step_number: stepCount,
          name: stepName,
          description: stepDescription,
          inputs: inputs || [],
          outputs: outputs || [],
          execution_prompts: prompts || []
        };
        
        // Create the step
        await CoreAPI.createStep(processId, currentStepData);
      }
      
      // Show success notification and close modal
      if (window.showNotification) {
        window.showNotification(
          'success',
          'Draft Saved',
          'Your progress has been saved as a draft. You can resume later from any device.'
        );
      }
      
      // Close modal
      closeModal();
      
      // Reload process data to show draft status
      if (window.loadProcessData) {
        await window.loadProcessData();
      }
    } catch (error) {
      console.error('Error saving draft:', error);
      const errorMessage = error.message || 'Unknown error';
      if (window.showNotification) {
        window.showNotification(
          'error',
          'Failed to Save Draft',
          `Failed to save draft: ${errorMessage}`
        );
      } else {
        alert('Failed to save draft: ' + errorMessage);
      }
    }
  };
  
  // Single unified list: all inputs visible from both tabs; type stored on each card (data-input-type) for DB
  
  // All input rows from the unified list (order preserved)
  
  // Collect current inputs from form (from both tabs); include requires_inventory_selection so draft restore puts them in the correct tab
  
  // Collect current outputs from form
  
  // Collect current prompts from form
  
  // Show resume draft confirmation modal (returns a promise)
  function showResumeDraftModal() {
    return new Promise((resolve) => {
      // Store the resolve function globally so buttons can call it
      window._resumeDraftResolve = resolve;
      
      // Show the modal
      const modal = document.getElementById('resume-draft-confirmation-modal');
      if (modal) {
        modal.style.display = 'flex';
        document.body.style.overflow = 'hidden';
      }
    });
  }
  
  // Confirm resume draft
  window.confirmResumeDraft = function() {
    // Hide the modal
    const modal = document.getElementById('resume-draft-confirmation-modal');
    if (modal) {
      modal.style.display = 'none';
    }
    document.body.style.overflow = 'auto';
    
    // Resolve the promise with true
    if (window._resumeDraftResolve) {
      window._resumeDraftResolve(true);
      window._resumeDraftResolve = null;
    }
  };
  
  // Cancel resume draft (user chose "Start New" — we will overwrite old draft on save/finish)
  window.cancelResumeDraft = function() {
    window._userChoseStartNew = true;
    const modal = document.getElementById('resume-draft-confirmation-modal');
    if (modal) {
      modal.style.display = 'none';
    }
    document.body.style.overflow = 'auto';
    
    if (window._resumeDraftResolve) {
      window._resumeDraftResolve(false);
      window._resumeDraftResolve = null;
    }
  };
  
  // Check for and load draft from database
  async function loadDraft() {
    const urlParams = new URLSearchParams(window.location.search);
    const processId = urlParams.get('id');
    
    console.log('loadDraft called, processId:', processId);
    
    if (!processId) {
      console.log('No processId, returning false');
      return false;
    }
    
    try {
      // Get process data
      const processData = await CoreAPI.getProcess(processId);
      
      console.log('Process data loaded:', processData?.is_draft, 'steps:', processData?.steps?.length);
      
      if (!processData || !processData.is_draft) {
        console.log('Not a draft or no process data, returning false');
        return false;
      }
      
      // Show resume prompt using modal (returns a promise)
      const resume = await showResumeDraftModal();
      
      console.log('User chose to resume:', resume);
      
      if (!resume) {
        return false;
      }
      
      // Set flag IMMEDIATELY after user confirms
      isRestoringDraft = true;
      console.log('Set isRestoringDraft = true');
      
      // Update modal title if editing
      const modalTitle = document.getElementById('modal-title');
      const modalDescription = document.getElementById('modal-description');
      if (modalTitle) {
        modalTitle.textContent = 'Edit Process - Add Step';
      }
      if (modalDescription) {
        modalDescription.textContent = '';
      }
      
      // Flag is already set above, but ensure it's still true
      console.log('About to restore steps, isRestoringDraft:', isRestoringDraft);
      
      // Load existing steps
      if (processData.steps && processData.steps.length > 0) {
        // Convert steps to createdSteps format
        const allSteps = processData.steps.map(step => ({
          id: step.id,
          step_number: step.step_number,
          name: step.name,
          description: step.description,
          inputs: step.inputs || [],
          outputs: step.outputs || [],
          execution_prompts: step.execution_prompts || [],
          duration_minutes: step.duration_minutes,
          wait_minutes: step.wait_minutes,
          updated_at: step.updated_at
        }));
        
        // Store all steps for summaries (excluding the one we'll restore for editing)
        // We'll restore the most recent step into the form, so don't include it in summaries yet
        const stepsForSummaries = allSteps.slice(0, -1); // All except the last one
        createdSteps = stepsForSummaries;
        
        // Show step summaries (for steps other than the one being edited)
        if (stepsForSummaries.length > 0) {
          await updateStepSummaries();
        }
        
        // Restore the most recent step's data into the form for editing
        const mostRecentStep = allSteps[allSteps.length - 1];
        if (mostRecentStep) {
          // Clear form and lists first so we don't append to leftover DOM (fixes duplicate inputs/steps on resume)
          resetForm(true);
          editingStepId = mostRecentStep.id;
          await restoreStepIntoForm(mostRecentStep);
          
          // Navigate to the appropriate step based on what data exists
          // Determine which step to show based on what was filled in
          let targetStep = 1;
          if (mostRecentStep.inputs && mostRecentStep.inputs.length > 0) {
            targetStep = 2; // Go to inputs step
          } else if (mostRecentStep.outputs && mostRecentStep.outputs.length > 0) {
            targetStep = 3; // Go to outputs step
          } else if (mostRecentStep.execution_prompts && mostRecentStep.execution_prompts.length > 0) {
            targetStep = 4; // Go to prompts step
          }
          
          console.log('Draft restoration complete, setting currentStep to:', targetStep, 'isRestoringDraft:', isRestoringDraft);
          
          // Set currentStep immediately (don't wait for animation frames)
          currentStep = targetStep;
          console.log('Immediately set currentStep to:', currentStep);
          
          // Update display immediately (don't wait for animation frames)
          updateStepDisplay();
          console.log('Called updateStepDisplay immediately after setting currentStep');
          
          // Also update display after all restoration is complete (double-check)
          // Use multiple animation frames to ensure modal is fully rendered
          requestAnimationFrame(() => {
            requestAnimationFrame(() => {
              // Set the step again to ensure it wasn't reset (use closure variable)
              const stepToShow = targetStep;
              currentStep = stepToShow;
              console.log('In requestAnimationFrame, setting currentStep to:', currentStep, 'before updateStepDisplay');
              updateStepDisplay();
              console.log('Step display updated, currentStep:', currentStep);
              
              // Double-check that the correct step is visible
              const stepDiv = document.getElementById(`create-process-step-${currentStep}`);
              if (stepDiv) {
        console.log('Step display style:', { step: currentStep, display: stepDiv.style.display });
                if (stepDiv.style.display !== 'block') {
                  console.warn(`Step ${currentStep} is not visible, forcing display`);
                  stepDiv.style.display = 'block';
                }
              }
              
              // Also hide step 1 explicitly to prevent it from showing
              const step1Div = document.getElementById('create-process-step-1');
              if (step1Div && currentStep !== 1) {
                step1Div.style.display = 'none';
                console.log('Explicitly hid step 1');
              }
              
              // Clear restoration flag AFTER display is updated
              isRestoringDraft = false;
              console.log('Cleared isRestoringDraft flag');
            });
          });
        }
      }
      
      // Only clear restoration flag if we didn't restore a step (no steps to restore)
      if (!processData.steps || processData.steps.length === 0) {
        isRestoringDraft = false;
      }
      
      return true;
    } catch (error) {
      console.error('Error loading draft:', error);
      return false;
    }
  }
  
  // Open the create process modal
  window.openCreateProcessModal = async function() {
    const modal = document.getElementById('create-process-modal');
    if (modal) {
      modal.style.display = 'flex';
      document.body.style.overflow = 'hidden';
      
      // Clear inventory cache to get fresh data
      window.ProcessModalInventoryLoader.reset();
      selectedInventoryItems.clear();
      
      // Reset restoration flag before loading
      isRestoringDraft = false;
      console.log('openCreateProcessModal: Reset isRestoringDraft to false');
      
      // Try to load draft from database
      const draftLoaded = await loadDraft();
      
      console.log('openCreateProcessModal: draftLoaded =', draftLoaded, 'isRestoringDraft =', isRestoringDraft);
      
      if (!draftLoaded) {
        // Check if we're editing a non-draft process with existing steps — show steps list with Edit / Add new step
        const urlParams = new URLSearchParams(window.location.search);
        const processIdForEdit = urlParams.get('id');
        if (processIdForEdit) {
          try {
            const processData = await CoreAPI.getProcess(processIdForEdit);
            if (processData && !processData.is_draft && processData.steps && processData.steps.length > 0) {
              // Load existing steps into createdSteps and show the "existing steps" view
              createdSteps = processData.steps.map(step => ({
                id: step.id,
                step_number: step.step_number,
                name: step.name,
                description: step.description,
                inputs: step.inputs || [],
                outputs: step.outputs || [],
                execution_prompts: step.execution_prompts || [],
                duration_minutes: step.duration_minutes,
                wait_minutes: step.wait_minutes,
                updated_at: step.updated_at
              }));
              isEditingExistingProcess = true;
              showExistingStepsView();
              const modalTitle = document.getElementById('modal-title');
              const modalDescription = document.getElementById('modal-description');
              if (modalTitle) modalTitle.textContent = 'Edit Process';
              if (modalDescription) modalDescription.textContent = 'Edit an existing step or add a new one.';
              return;
            }
          } catch (err) {
            console.warn('Could not load process for edit view:', err);
          }
        }
        // If user chose "Start New" on resume draft, remember existing step IDs so we overwrite them on save/finish
        if (window._userChoseStartNew && processIdForEdit) {
          try {
            const processData = await CoreAPI.getProcess(processIdForEdit);
            if (processData && processData.steps && processData.steps.length > 0) {
              startNewOldStepIds = processData.steps.map(s => s.id);
              isStartNewOverwriteDraft = true;
            }
          } catch (err) {
            console.warn('Could not fetch process steps for Start New overwrite:', err);
          }
          window._userChoseStartNew = false;
        }
        // Only reset if we're not restoring a draft
        if (!isRestoringDraft) {
          console.log('openCreateProcessModal: No draft loaded and not restoring, resetting to step 1');
          currentStep = 1;
          guidedInputs = [];
          guidedOutputs = [];
          updateStepDisplay();
          resetForm();
        } else {
          console.log('openCreateProcessModal: No draft loaded but isRestoringDraft is true, skipping reset');
        }
        
        // Reset modal title
        const modalTitle = document.getElementById('modal-title');
        const modalDescription = document.getElementById('modal-description');
        if (modalTitle) {
          modalTitle.textContent = 'Create Process Step';
        }
        if (modalDescription) {
          modalDescription.textContent = '';
        }
      } else {
        // If draft loaded, loadDraft() already set currentStep to the appropriate step
        // and will call updateStepDisplay() after restoration completes
        // We don't need to do anything here - just wait for loadDraft() to finish
        // The step will be set and displayed by loadDraft()
        // DO NOT call updateStepDisplay() or resetForm() here as it will override loadDraft()
        console.log('Draft loaded, waiting for loadDraft() to set step and update display');
      }
    }
  };
  
  // Close modal and refresh process steps in parent page so new/saved steps appear without reload
  function closeModal() {
    const modal = document.getElementById('create-process-modal');
    if (modal) {
      modal.style.display = 'none';
      document.body.style.overflow = 'auto';
      isEditingExistingProcess = false;
      isStartNewOverwriteDraft = false;
      startNewOldStepIds = [];
    }
    if (typeof window.loadProcessData === 'function') {
      window.loadProcessData();
    } else if (typeof window.loadSteps === 'function') {
      window.loadSteps();
    }
  }
  
  // Hide the "Save as draft or discard?" confirmation modal
  function hideSaveDraftOrDiscardModal() {
    const confirmModal = document.getElementById('save-draft-or-discard-modal');
    if (confirmModal) {
      confirmModal.style.display = 'none';
    }
  }
  
  // Show "Save as draft or discard?" when user clicks Cancel or X (instead of closing immediately)
  function requestCloseCreateProcessModal() {
    const confirmModal = document.getElementById('save-draft-or-discard-modal');
    if (confirmModal) {
      confirmModal.style.display = 'flex';
      document.body.style.overflow = 'hidden';
    }
  }
  
  // Reset form (but keep created steps)
  function resetForm(keepSteps = false) {
    const gsn = document.getElementById('guided-step-name');
    if (gsn) gsn.value = '';
    const gsd = document.getElementById('guided-step-description');
    if (gsd) gsd.value = '';
    const gst = document.querySelector('[data-step-timing]');
    if (gst && window.StepTiming) window.StepTiming.fill(gst, null, null);
    const unifiedList = document.getElementById('guided-inputs-list-unified');
    if (unifiedList) unifiedList.innerHTML = '';
    const gOut = document.getElementById('guided-outputs-list');
    if (gOut) gOut.innerHTML = '';
    const gPrompts = document.getElementById('guided-prompts-list');
    if (gPrompts) gPrompts.innerHTML = '';
    const batchNumberMode = document.getElementById('guided-prompt-batch-number-mode');
    if (batchNumberMode) batchNumberMode.value = 'optional';
    const evidenceMode = document.getElementById('guided-prompt-evidence-mode');
    if (evidenceMode) evidenceMode.value = 'optional';
    if (typeof syncStep4ModeSegments === 'function') syncStep4ModeSegments();
    if (typeof updateStep4SummaryBar === 'function') updateStep4SummaryBar();
    guidedInputs = [];
    guidedOutputs = [];
    guidedPrompts = [];
    selectedInventoryItems.clear();

    // Reset button text to initial state
    updateInputButtonsText();
    updateOutputButtonText();
    
    // Hide post-creation options
    const postCreationOptions = document.getElementById('post-creation-options');
    if (postCreationOptions) {
      postCreationOptions.style.display = 'none';
    }

    const guidedDocFile = document.getElementById('guided-doc-file');
    if (guidedDocFile) guidedDocFile.value = '';
    setPendingGuidedDocFileUpload(null);
    const guidedDocTitle = document.getElementById('guided-doc-inline-title');
    const guidedDocContent = document.getElementById('guided-doc-inline-content');
    if (guidedDocTitle) guidedDocTitle.value = '';
    if (guidedDocContent) guidedDocContent.value = '';
    if (typeof syncDocInlineDisabledState === 'function') syncDocInlineDisabledState();
    
    // Reset to step 1 (unless we're restoring a draft)
    if (!isRestoringDraft) {
      currentStep = 1;
      updateStepDisplay();
    }
    
    // Clear created steps if not keeping them
    if (!keepSteps) {
      createdSteps = [];
      editingStepId = null;
      isEditingExistingProcess = false;
      const summariesContainer = document.getElementById('step-summaries-container');
      if (summariesContainer) {
        summariesContainer.style.display = 'none';
      }
      const summariesList = document.getElementById('step-summaries-list');
      if (summariesList) {
        summariesList.innerHTML = '';
      }
    }
  }
  
  // Show the "existing steps" view when editing a non-draft process (list steps with Edit + Add new step)
  const showExistingStepsView = window.ProcessModalExistingSteps.create({
    getCreatedSteps: function() { return createdSteps; }
  });

  // Update step display
  const updateStepDisplay = window.ProcessModalNavigation.createStepDisplayUpdater({
    getCurrentStep: function() { return currentStep; },
    isRestoringDraft: function() { return isRestoringDraft; },
    getEditingStepId: function() { return editingStepId; },
    totalSteps,
    updateInputButtonsText,
    updateOutputButtonText,
    loadAttachedStepDocs,
    ensureDocFileListener,
    syncDocInlineDisabledState,
    syncStep4ModeSegments,
    updateStep4SummaryBar
  });
  window.updateStepDisplay = updateStepDisplay;











  // Expose for SPA page so it can sync step display without opening the modal
  window.updateStepDisplay = updateStepDisplay;



  const { validateInventoryInputs, validateFixedExpiryWarning } = window.ProcessModalValidation;

  const processModalNavigationActions = window.ProcessModalNavigationActions.create({
    getCurrentStep: function() { return currentStep; },
    setCurrentStep: function(step) { currentStep = step; },
    totalSteps,
    validateInventoryInputs,
    validateFixedExpiryWarning,
    toggleOutputExpand,
    isProcessFlowSpaPage,
    updateStepDisplay
  });
  window.goFromProcessOverviewToStepName = processModalNavigationActions.goFromProcessOverviewToStepName;
  window.createProcessNextStep = processModalNavigationActions.createProcessNextStep;
  window.createProcessPreviousStep = processModalNavigationActions.createProcessPreviousStep;
  // Collapse all inputs except the specified one
  
  // Collapse all outputs except the specified one
  
  // Toggle input expand/collapse
  
  // Toggle output expand/collapse
  
  window.addGuidedInput = processModalInputActions.addGuidedInput;
  window.clearAllGuidedInputs = processModalInputActions.clearAllGuidedInputs;
  window.applyGuidedInventoryCategoryUI = processModalInputActions.applyGuidedInventoryCategoryUI;
  window.renderInventoryItemCards = processModalInputActions.renderInventoryItemCards;
  window.renderPreviousOutputsList = processModalInputActions.renderPreviousOutputsList;
  window.removeGuidedInput = processModalInputActions.removeGuidedInput;

  window.addGuidedOutput = processModalOutputActions.addGuidedOutput;
  window.clearAllGuidedOutputs = processModalOutputActions.clearAllGuidedOutputs;
  window.removeGuidedOutput = processModalOutputActions.removeGuidedOutput;

  const processModalPromptActions = window.ProcessModalPrompts.create({
    unitGroups,
    updateStep4SummaryBar
  });
  window.addGuidedPrompt = processModalPromptActions.addGuidedPrompt;
  window.removeGuidedPrompt = processModalPromptActions.removeGuidedPrompt;



  function hasPendingUnsavedWizardStepForFinish() {
    if (getFlowWizardPageSlug() === 'next-steps') {
      return false;
    }
    if (editingStepId) return false;
    return wizardSessionHasDraftStepData(loadWizardSessionMergeBase());
  }



  async function navigateProcessFlowSpaEvidenceToSummary() {
    if (typeof window.persistSpaWizardState === 'function') window.persistSpaWizardState();
    const session = loadWizardSessionMergeBase();
    if (!session || session.v !== 1) {
      if (window.showNotification) window.showNotification('error', 'Nothing to review', 'Could not read wizard state.');
      return;
    }
    const stepName = (session.stepName || '').trim();
    if (!stepName) {
      if (window.showNotification) {
        window.showNotification('error', 'Step name required', 'Enter a step name on the first page.');
      }
      return;
    }
    const invResult = validateInventoryInputsFromSession(session);
    if (!invResult.valid) {
      if (window.showNotification) window.showNotification('error', 'Inventory inputs required', invResult.message);
      return;
    }
    const outputs = session.outputs || [];
    const expiryValidation = validateFixedExpiryWarning(outputs);
    if (!expiryValidation.valid) {
      if (window.showNotification) window.showNotification('error', 'Invalid expiry settings', expiryValidation.message);
      return;
    }
    window.location.href = '/core/flows/create/summary' + (window.location.search || '');
  }

  // The steps may have changed since the inputs were picked, so they are read again right before saving.
  async function checkEarlierOutputLinks(inputs, processId, stepId) {
    const linked = inputs.filter(function(input) { return input.source_output_id; });
    if (!linked.length) return;
    const process = await CoreAPI.getProcess(processId);
    linked.forEach(function(input) {
      const problem = window.ProcessModalPreviousOutputs.linkProblem(input, process.steps || [], stepId);
      if (problem && problem.blocks) throw new Error(problem.why + ' Go back to Inputs to change it.');
    });
  }

  async function commitGuidedStepToProcessApiFromSessionSnapshot(session) {
    const stepName = (session.stepName || '').trim();
    const stepDescription = (session.stepDescription || '').trim();
    if (!stepName) throw new Error('Step name required');
    const durationMinutes = session.durationMinutes != null ? session.durationMinutes : null;
    const waitMinutes = session.waitMinutes != null ? session.waitMinutes : null;

    const inputs = mapSessionInputsToApiPayloadFromRows(session.inputs || []);
    const outputs = mapSessionOutputsToApiPayload(session.outputs);
    const executionPrompts = buildExecutionPromptsForApiFromSession(session);

    const invResult = validateInventoryInputsFromSession(session);
    if (!invResult.valid) throw new Error(invResult.message);

    const expiryValidation = validateFixedExpiryWarning(outputs);
    if (!expiryValidation.valid) throw new Error(expiryValidation.message);

    const batchNumberMode = session.batchNumberMode || 'optional';
    const evidenceMode = session.evidenceMode || 'optional';

    let processId = new URLSearchParams(window.location.search || '').get('id');
    if (!processId && session.processId) processId = session.processId;

    if (!processId) {
      const wfTitle = (session.workflowProcessName || '').trim();
      const newProcess = await CoreAPI.createProcess({
        name: wfTitle || stepName || 'Untitled Process',
        description: stepDescription || '',
        is_draft: true
      });
      processId = (newProcess && (newProcess.id || newProcess.process_id || newProcess.processId)) || null;
      if (!processId) throw new Error('Could not create process (missing id)');
      const newUrl = new URL(window.location.href);
      newUrl.searchParams.set('id', processId);
      replaceWizardUrl(newUrl);
    }

    let stepCount = 1;
    // Match modal draft save: only update an existing row when explicitly editing it (in-memory id).
    // If in-memory id was lost (e.g. id type mismatch), session.editingStepId is safe only when it
    // matches a step that exists in createdSteps — never for a blank "new step" draft.
    let eid =
      editingStepId != null && editingStepId !== '' ? editingStepId : null;
    if (!eid && session && session.editingStepId != null && session.editingStepId !== '') {
      const cand = session.editingStepId;
      if (createdSteps.some(s => String(s.id) === String(cand))) {
        eid = cand;
      }
    }
    const stepBeingEdited = eid ? createdSteps.find(s => String(s.id) === String(eid)) : null;
    await checkEarlierOutputLinks(session.inputs || [], processId, eid);

    if (stepBeingEdited) {
      stepCount = stepBeingEdited.step_number ?? 1;
    } else {
      if (createdSteps.length > 0) {
        stepCount = Math.max(...createdSteps.map(s => s.step_number || 0)) + 1;
      }
      try {
        const processData = await CoreAPI.getProcess(processId);
        if (processData && processData.steps && processData.steps.length > 0) {
          const maxDbStepNumber = Math.max(...processData.steps.map(s => s.step_number || 0));
          stepCount = Math.max(stepCount, maxDbStepNumber + 1);
        }
      } catch (err) {
        console.warn('Could not fetch process data to determine step count:', err);
      }
    }

    const stepData = {
      step_number: stepCount,
      name: stepName,
      description: stepDescription,
      inputs: inputs,
      outputs: outputs,
      execution_prompts: executionPrompts,
      duration_minutes: durationMinutes,
      wait_minutes: waitMinutes
    };

    const wasEditingStepId = eid;
    let saved;
    if (eid) {
      // If-Match guards against a colleague editing this step while the wizard held it.
      const expectedUpdatedAt = stepBeingEdited && stepBeingEdited.updated_at;
      saved = await CoreAPI.updateStep(processId, eid, stepData, expectedUpdatedAt);
    } else {
      saved = await CoreAPI.createStep(processId, stepData);
    }

    if (!saved || !saved.id) throw new Error('Save failed');

    const savedStepNumber = saved.step_number || stepCount;

    const docInlineTitle = (session.docInlineTitle || '').trim();
    const docInlineContent = (session.docInlineContent || '').trim();
    const hasInline = docInlineTitle && docInlineContent;
    const du = session.docFileUpload;

    if (typeof CoreAPI.uploadProcessDoc === 'function' && typeof CoreAPI.createProcessDocInline === 'function') {
      try {
        if (du && du.base64) {
          const blob = base64ToBlob(du.base64, du.mime || 'application/octet-stream');
          const fd = new FormData();
          fd.append('process_id', processId);
          fd.append('step_id', saved.id);
          fd.append('file', blob, du.fileName || 'document');
          if (docInlineTitle) fd.append('title', docInlineTitle);
          await CoreAPI.uploadProcessDoc(fd);
        } else if (hasInline) {
          await CoreAPI.createProcessDocInline(processId, saved.id, docInlineTitle, docInlineContent);
        }
      } catch (docErr) {
        console.warn('Could not add step documentation:', docErr);
        if (window.showNotification) {
          window.showNotification('warning', 'Step saved', 'Documentation could not be added. ' + (docErr.message || ''));
        }
      }
    }

    const hasFile = !!(du && du.base64);
    const documentation_summary = hasFile ? 'SOP file attached' : hasInline ? 'Instructions: ' + docInlineTitle : undefined;

    const stepSummary = {
      id: saved.id,
      step_number: savedStepNumber,
      name: stepName,
      description: stepDescription,
      inputs: inputs,
      outputs: outputs,
      execution_prompts: executionPrompts,
      duration_minutes: durationMinutes,
      wait_minutes: waitMinutes,
      documentation_summary: documentation_summary,
      batch_number_mode: batchNumberMode,
      evidence_mode: evidenceMode
    };

    if (wasEditingStepId) {
      const stepIndex = createdSteps.findIndex(s => s.id === wasEditingStepId);
      if (stepIndex !== -1) {
        createdSteps[stepIndex] = stepSummary;
      } else {
        createdSteps.push(stepSummary);
      }
    } else {
      createdSteps.push(stepSummary);
    }

    // After creating a new step, clear editing id so the next wizard round (add another step)
    // does not treat the saved step as "being edited" and overwrite it via updateStep.
    editingStepId = wasEditingStepId ? saved.id : null;
    setPendingGuidedDocFileUpload(null);

    if (isEditingExistingProcess) {
      isEditingExistingProcess = false;
      try {
        const processData = await CoreAPI.getProcess(processId);
        if (processData && processData.steps && processData.steps.length > 0) {
          createdSteps = processData.steps.map(s => ({
            id: s.id,
            step_number: s.step_number,
            name: s.name,
            description: s.description,
            inputs: s.inputs || [],
            outputs: s.outputs || [],
            execution_prompts: s.execution_prompts || [],
            duration_minutes: s.duration_minutes,
            wait_minutes: s.wait_minutes,
            updated_at: s.updated_at
          }));
        }
      } catch (err) {
        console.warn('Could not reload process steps after save:', err);
      }
    }

    return { processId: processId, step: stepSummary };
  }

  // Create step from guided flow — SPA evidence: review only (session). Persist to API via Save step on summary.
  window.createProcessFromGuidedFlow = async function() {
    await navigateProcessFlowSpaEvidenceToSummary();
  };

  let savingPendingStep = false; // a second click would save the step, and its outputs' ids, twice
  window.savePendingStepFromFlowWizard = async function() {
    if (!isProcessFlowSummaryPage() || savingPendingStep) return;
    savingPendingStep = true;
    try {
      await savePendingStep();
    } finally {
      savingPendingStep = false;
    }
  };

  async function savePendingStep() {
    if (typeof window.persistSpaWizardState === 'function') window.persistSpaWizardState();
    const session = loadWizardSessionMergeBase();
    if (!session || session.v !== 1) {
      if (window.showNotification) window.showNotification('error', 'Nothing to save', 'No wizard data found.');
      return;
    }
    try {
      const commitResult = await commitGuidedStepToProcessApiFromSessionSnapshot(session);
      persistClearedWizardDraftState();
      if (typeof updateStepSummaries === 'function') await updateStepSummaries();
      // Do not reuse window.location.search here: it can be "?id=" (empty) which causes the
      // server wizard enforcement to bounce the user back to process-overview.
      const pid =
        (commitResult && commitResult.processId) ||
        new URLSearchParams(window.location.search || '').get('id') ||
        (session && session.processId) ||
        '';
      const qs = pid ? ('?id=' + encodeURIComponent(String(pid))) : '';
      window.location.href = '/core/flows/create/next-steps' + qs;
      return;
    } catch (e) {
      if (typeof CoreAPI !== 'undefined' && CoreAPI.isStaleWrite && CoreAPI.isStaleWrite(e)) {
        if (window.showNotification) {
          window.showNotification(
            'warning',
            'Changed elsewhere',
            'Someone else edited this step while you had it open. Reload the page to get the latest, then re-apply your change.'
          );
        }
        return;
      }
      console.error(e);
      if (window.showNotification) {
        window.showNotification('error', 'Could not save step', e.message || 'Unknown error');
      } else {
        alert(e.message || 'Failed to save step');
      }
    }
  }
  
  function isProcessFlowSummaryPage() {
    return document.body && document.body.getAttribute('data-flow-wizard-page') === 'summary';
  }





  /**
   * Summary page: unsaved in-progress step comes only from session; saved steps from createdSteps / API.
   */
  const summarySessionHelpers = window.ProcessModalSummarySession.create({
    loadWizardSessionMergeBase,
    getEditingStepId: function() { return editingStepId; },
    wizardSessionHasDraftStepData,
    buildVirtualSummaryStepFromWizardSession: function(session) {
      return window.ProcessModalSessionSummary.buildVirtualSummaryStepFromWizardSession(
        session,
        { buildExecutionPromptsForApiFromSession, mapSessionInputsToSummaryRows }
      );
    },
    summaryInputDisplayName,
    summaryOutputDisplayName,
    mapSessionInputsToSummaryRows,
    buildExecutionPromptsForApiFromSession
  });
  const { resolveCurrentStepForSummary, enrichStepForSummaryFromSession } = summarySessionHelpers;

  /** Derived issues only — scoped to the current step (no filler when empty). */



  /**
   * A saved step is edited only when the person chose it, and then the draft holds its rows. Anything else is a
   * new step. Never guess: guessing "the last step" made a new step replace it on save.
   */
  function reconcileEditingStepIdAfterStepsSync() {
    const session = loadWizardSessionMergeBase();
    const chosen = editingStepId || (session && session.editingStepId);
    const step = wizardSessionHasDraftStepData(session) && createdSteps.find(s => String(s.id) === String(chosen));
    editingStepId = step ? step.id : null;
  }

  /**
   * Replace createdSteps from API when the URL has a process id (summary + wizard routes).
   * Keeps editingStepId valid via reconcileEditingStepIdAfterStepsSync.
   */
  async function mergeProcessStepsFromApiForCurrentProcess(isCurrent) {
    const pid = new URLSearchParams(window.location.search).get('id');
    if (!pid || typeof CoreAPI === 'undefined' || !CoreAPI.getProcess) return;
    const current = typeof isCurrent === 'function' ? isCurrent : function() { return true; };
    try {
      const proc = await CoreAPI.getProcess(pid);
      if (!current()) return;
      if (!proc || !Array.isArray(proc.steps)) return;
      stepsLoaded = true;
      if (proc.steps.length === 0) return;

      // Do not let an old browser session shadow the process definition. The
      // session still holds only the uncommitted form while the server remains
      // the source of truth for every saved step.
      const merged = proc.steps.map(function (s) {
        return { ...s };
      });

      createdSteps = merged;
      reconcileEditingStepIdAfterStepsSync();
    } catch (e) {
      console.warn('mergeProcessStepsFromApiForCurrentProcess', e);
    }
  }



  const persistStepOrder = window.ProcessModalStepOrder.create({
    getCoreApi: function() { return typeof CoreAPI === 'undefined' ? null : CoreAPI; },
    getCreatedSteps: function() { return createdSteps; },
    sortStepsForDisplay,
    reloadSteps: function() { return mergeProcessStepsFromApiForCurrentProcess(function() { return true; }); },
    refreshSummaries: function() { return updateStepSummaries(); }
  });

  async function persistStepOrderIfPossible() {
    return persistStepOrder();
  }

  async function mergeProcessStepsFromApiForSummary(isCurrent) {
    if (!isProcessFlowSummaryPage()) return;
    await mergeProcessStepsFromApiForCurrentProcess(isCurrent);
  }

  const processStepSummaryRenderer = window.ProcessModalStepSummary.create({
    getCreatedSteps: function() { return createdSteps; },
    setCreatedSteps: function(steps) { createdSteps = steps; },
    loadWizardSessionMergeBase,
    wizardSessionHasDraftStepData,
    sortStepsForDisplay,
    isProcessFlowSummaryPage,
    resolveCurrentStepForSummary,
    enrichStepForSummaryFromSession,
    formatStep4ModeLabel,
    persistStepOrderIfPossible,
    updateStepSummaries: function() { return updateStepSummaries(); }
  });

  async function updateStepSummaries() {
    return processStepSummaryRenderer.updateStepSummaries();
  }

  // Start editing an existing step (from the "existing steps" view when editing a non-draft process)
  window.startEditingStep = async function(stepId) {
    const step = createdSteps.find(s => String(s.id) === String(stepId));
    if (!step) return;
    editingStepId = step.id;
    resetForm(true);
    await restoreStepIntoForm(step);
    const existingView = document.getElementById('existing-steps-list-view');
    if (existingView) existingView.style.display = 'none';
    const indicators = document.getElementById('create-process-step-indicators');
    if (indicators) indicators.style.display = 'flex';
    currentStep = 1;
    updateStepDisplay();
  };

  /**
   * Deep-link / resume: ?edit=<stepId> on step wizard SPA pages (after mergeProcessStepsFromApiForCurrentProcess).
   * Each route mounts partial DOM; seed session from the API step then restore so inputs/outputs/evidence load correctly.
   */
  const applyEditStepFromUrl = window.ProcessModalDeepLinkEdit.create({
    getCoreApi: function() { return typeof CoreAPI === 'undefined' ? null : CoreAPI; },
    getCreatedSteps: function() { return createdSteps; },
    setEditingStepId: function(stepId) { editingStepId = stepId; },
    resetForm,
    buildSessionPayload: function(step, opts) {
      return window.ProcessModalApiSession.buildSpaWizardSessionPayloadFromApiStep(step, opts, {
        createdSteps,
        deriveTraceabilityModes,
        mapApiInputToWizardSessionInput,
        mapApiOutputToWizardSessionOutput,
        isCustomExecutionPrompt,
        normalisePromptOptions
      });
    },
    getProcessFlowSpaStorageKey,
    setCurrentStep: function(step) { currentStep = step; },
    updateStepDisplay
  });
  window.applyEditStepFromUrl = applyEditStepFromUrl;
  
  // Add new step from the "existing steps" view (when editing a non-draft process)
  window.addNewStepFromEditView = function() {
    editingStepId = null;
    const existingView = document.getElementById('existing-steps-list-view');
    if (existingView) existingView.style.display = 'none';
    const indicators = document.getElementById('create-process-step-indicators');
    if (indicators) indicators.style.display = 'flex';
    resetForm(true);
    if (createdSteps.length > 0) {
      updateStepSummaries();
      const summariesContainer = document.getElementById('step-summaries-container');
      if (summariesContainer) summariesContainer.style.display = 'block';
    }
    updateInputButtonsText();
    currentStep = 1;
    updateStepDisplay();
  };

  // Start new process from the "existing steps" view (when editing a saved/complete process — replaces all steps)
  window.startNewFromEditView = async function() {
    const urlParams = new URLSearchParams(window.location.search);
    const processId = urlParams.get('id');
    if (processId) {
      try {
        const processData = await CoreAPI.getProcess(processId);
        if (processData && processData.steps && processData.steps.length > 0) {
          startNewOldStepIds = processData.steps.map(function(s) { return s.id; });
          isStartNewOverwriteDraft = true;
        }
      } catch (err) {
        console.warn('Could not fetch process steps for Start new overwrite:', err);
      }
    }
    createdSteps = [];
    isEditingExistingProcess = false;
    editingStepId = null;
    const existingView = document.getElementById('existing-steps-list-view');
    if (existingView) existingView.style.display = 'none';
    const indicators = document.getElementById('create-process-step-indicators');
    if (indicators) indicators.style.display = 'flex';
    const summariesContainer = document.getElementById('step-summaries-container');
    if (summariesContainer) summariesContainer.style.display = 'none';
    const postCreationOptions = document.getElementById('post-creation-options');
    if (postCreationOptions) postCreationOptions.style.display = 'none';
    resetForm(true);
    updateInputButtonsText();
    currentStep = 1;
    updateStepDisplay();
    const modalTitle = document.getElementById('modal-title');
    const modalDescription = document.getElementById('modal-description');
    if (modalTitle) modalTitle.textContent = 'Create Process Step';
    if (modalDescription) modalDescription.textContent = '';
  };
  
  /** The first page for a new step: this workflow, without the ?edit= of a step edited before. */
  function newStepUrl() {
    const params = new URLSearchParams(window.location.search || '');
    params.delete('edit');
    const query = params.toString();
    return '/core/flows/create/step-name' + (query ? '?' + query : '');
  }

  // Add another step
  window.addAnotherStep = function() {
    editingStepId = null;
    const summarySticky = document.getElementById('flow-wizard-summary-sticky');
    if (summarySticky) summarySticky.style.display = 'none';
    const postCreationOptions = document.getElementById('post-creation-options');
    if (postCreationOptions) {
      postCreationOptions.style.display = 'none';
    }

    if (isProcessFlowWizardPage()) {
      resetForm(true);
      persistClearedWizardDraftState();
      window.location.href = newStepUrl();
      return;
    }

    if (isProcessFlowSpaPage() && document.body.getAttribute('data-flow-wizard-page') === 'summary') {
      resetForm(true);
      persistClearedWizardDraftState();
      window.location.href = newStepUrl();
      return;
    }

    // Show step summaries
    if (createdSteps.length > 0) {
      updateStepSummaries();
    }
    
    // Reset form but keep created steps
    resetForm(true);
    
    // Update button visibility (previous output button should now be visible)
    updateInputButtonsText();
    
    // Show step 1 again
    currentStep = 1;
    updateStepDisplay();
  };
  
  // Finish process (SPA: no confirmation modal — finalize draft and open flows2)
  window.finishProcess = function() {
    void window.confirmFinishProcess();
  };

  // Confirm finish process (also used by legacy modal "Finish creating process" where present)
  window.confirmFinishProcess = async function() {
    const confirmationModal = document.getElementById('finish-process-confirmation-modal');
    if (confirmationModal) {
      confirmationModal.style.display = 'none';
    }

    if (typeof window.persistSpaWizardState === 'function') window.persistSpaWizardState();
    if (hasPendingUnsavedWizardStepForFinish()) {
      if (window.showNotification) {
        window.showNotification(
          'warning',
          'Save your step first',
          'Use Save step on the summary page to store the current step before finishing the process.'
        );
      }
      return;
    }
    
    const urlParams = new URLSearchParams(window.location.search);
    const processId = urlParams.get('id');
    if (processId) {
      try {
        await removeOldSteps(processId);
        await CoreAPI.updateProcess(processId, { is_draft: false });
      } catch (error) {
        console.error('Could not finish the process:', error);
        if (window.showNotification) window.showNotification('error', 'Not finished yet', error.message || 'Try again.');
        return;
      }
    }

    const finishedStepCount = createdSteps.length;
    if (window.showNotification) {
      window.showNotification(
        'success',
        'Process created',
        `Your process is ready with ${finishedStepCount} step${finishedStepCount > 1 ? 's' : ''}.`
      );
    }

    resetForm(false);
    closeModal();
  };
  
  async function initProcessFlowWizardFromDom() {
    if (!isProcessFlowSpaPage()) return;
    bindProcessFlowWizardExitCleanup();
    applyProcessFlowWizardFreshStart();
    const slug = document.body.getAttribute('data-flow-wizard-page');
    const initGeneration = ++processFlowWizardInitGeneration;
    const isCurrent = function() {
      return processFlowWizardInitGeneration === initGeneration &&
        isProcessFlowSpaPage() &&
        document.body.getAttribute('data-flow-wizard-page') === slug;
    };
    const slugToStep = { 'step-name': 1, 'inputs': 2, 'outputs': 3, 'evidence-and-prompts': 4 };
    if (slug && slugToStep[slug]) {
      currentStep = slugToStep[slug];
    }
    if (slug === 'process-overview') {
      if (typeof window.restoreSpaWizardState === 'function') {
        await window.restoreSpaWizardState({ isCurrent: isCurrent });
      }
      if (!isCurrent()) return;
      const pidOv = new URLSearchParams(window.location.search || '').get('id');
      if (pidOv && typeof CoreAPI !== 'undefined' && CoreAPI.getProcess) {
        try {
          const proc = await CoreAPI.getProcess(pidOv);
          if (!isCurrent()) return;
          if (proc && proc.name) {
            const wf = document.getElementById('guided-process-workflow-name');
            if (wf && !(wf.value || '').trim()) {
              wf.value = proc.name;
            }
          }
        } catch (e) {
          console.warn('process-overview: could not load process', e);
        }
      }
      if (typeof window.persistSpaWizardState === 'function') {
        window.persistSpaWizardState();
      }
    } else if (slug === 'next-steps') {
      if (typeof window.restoreSpaWizardState === 'function') {
        await window.restoreSpaWizardState({ isCurrent: isCurrent });
      }
      if (!isCurrent()) return;
      const pidNs = new URLSearchParams(window.location.search || '').get('id');
      if (pidNs) {
        await mergeProcessStepsFromApiForCurrentProcess(isCurrent);
        if (!isCurrent()) return;
        if (typeof window.persistSpaWizardState === 'function') {
          window.persistSpaWizardState();
        }
      }
    } else if (slug === 'summary') {
      if (typeof window.restoreSpaWizardState === 'function') {
        await window.restoreSpaWizardState({ isCurrent: isCurrent });
      }
      if (!isCurrent()) return;
      await mergeProcessStepsFromApiForSummary(isCurrent);
      if (!isCurrent()) return;
      if (typeof window.persistSpaWizardState === 'function') {
        window.persistSpaWizardState();
      }
      const emptyEl = document.getElementById('process-flow-summary-empty');
      const postCreationOptions = document.getElementById('post-creation-options');
      const summarySticky = document.getElementById('flow-wizard-summary-sticky');
      const hasPending = wizardSessionHasDraftStepData(loadWizardSessionMergeBase());
      if (createdSteps.length > 0 || hasPending) {
        if (emptyEl) emptyEl.style.display = 'none';
        await updateStepSummaries();
        const summariesContainer = document.getElementById('step-summaries-container');
        if (summariesContainer) summariesContainer.style.display = 'block';
        if (postCreationOptions) postCreationOptions.style.display = 'none';
        if (summarySticky) summarySticky.style.display = '';
      } else {
        if (emptyEl) emptyEl.style.display = 'block';
        if (postCreationOptions) postCreationOptions.style.display = 'none';
        if (summarySticky) summarySticky.style.display = 'none';
        const summariesContainer = document.getElementById('step-summaries-container');
        if (summariesContainer) summariesContainer.style.display = 'none';
      }
    } else {
      const qsInit = new URLSearchParams(window.location.search || '');
      const pid = qsInit.get('id');
      const urlEditStepId = qsInit.get('edit');
      const slugAllowsEditFromUrl = ['step-name', 'inputs', 'outputs', 'evidence-and-prompts'].indexOf(slug) !== -1;
      const existingSession = loadWizardSessionMergeBase();
      const sessionHasSameEdit =
        !!(
          existingSession &&
          existingSession.v === 1 &&
          urlEditStepId &&
          existingSession.editingStepId != null &&
          String(existingSession.editingStepId) === String(urlEditStepId) &&
          // Only treat the session as "already seeded" if it has real wizard data.
          // A stale/empty session would otherwise block loading the DB step into the form.
          wizardSessionHasDraftStepData(existingSession) &&
          // A draft from before rows carried what was saved would still drop it. Load the step again.
          !!existingSession.savedSwitchPrompts
        );
      // Only seed from API when starting an edit, not on every wizard page navigation.
      // Otherwise we'd wipe unsaved edits each time (the URL keeps ?edit=... across pages).
      const shouldApplyEditFromUrl = !!(urlEditStepId && slugAllowsEditFromUrl && !sessionHasSameEdit);
      if (shouldApplyEditFromUrl && typeof sessionStorage !== 'undefined' && pid) {
        sessionStorage.removeItem('process-flow-spa-wizard-v1-' + pid);
      }
      if (typeof window.restoreSpaWizardState === 'function') {
        await window.restoreSpaWizardState({ isCurrent: isCurrent });
      }
      if (!isCurrent()) return;
      if (pid) {
        await mergeProcessStepsFromApiForCurrentProcess(isCurrent);
      }
      if (!isCurrent()) return;
      if (
        shouldApplyEditFromUrl &&
        urlEditStepId &&
        typeof window.applyEditStepFromUrl === 'function'
      ) {
        await window.applyEditStepFromUrl(urlEditStepId, isCurrent);
        // The step couldn't be loaded, so the form is empty: saving it would lose the step.
        if (isCurrent() && String(editingStepId) !== String(urlEditStepId)) stepNotLoaded = true;
      }
      if (!isCurrent()) return;
      if (pid && typeof window.persistSpaWizardState === 'function') {
        window.persistSpaWizardState();
      }
      if (typeof window.updateStepDisplay === 'function') {
        window.updateStepDisplay();
      }
      if (slug === 'evidence-and-prompts') {
        if (typeof window.ensureGuidedDocFileListener === 'function') {
          window.ensureGuidedDocFileListener();
        }
        if (typeof syncDocInlineDisabledState === 'function') {
          syncDocInlineDisabledState();
        }
      }
    }
    if (typeof window.spaSyncBannerBack === 'function') {
      window.spaSyncBannerBack();
    }
    initGuidedNewInputExecutionSegments();
    document.querySelectorAll('#guided-inputs-list-unified > div[data-input-type="new"]').forEach(function(row) {
      syncGuidedNewInputExecutionSegments(row);
    });
  }

  // Close modal on overlay click or close button — show "Save as draft or discard?" first
  // Use data-create-step-close so the global [data-modal-close] handler (e.g. on flows2) does not run and close the modal before our prompt appears
  async function startWizard() {
    if (isProcessFlowSpaPage()) {
      await initProcessFlowWizardFromDom();
    }

    const modal = document.getElementById('create-process-modal');
    if (modal) {
      const closeButtons = modal.querySelectorAll('[data-create-step-close]');
      closeButtons.forEach(btn => {
        btn.addEventListener('click', function(e) {
          e.preventDefault();
          e.stopPropagation();
          requestCloseCreateProcessModal();
        });
      });
    }
    
    // Save as draft or discard confirmation modal buttons
    const saveDraftSaveBtn = document.getElementById('save-draft-save-btn');
    const saveDraftDiscardBtn = document.getElementById('save-draft-discard-btn');
    const saveDraftContinueBtn = document.getElementById('save-draft-continue-btn');
    if (saveDraftSaveBtn) {
      saveDraftSaveBtn.addEventListener('click', function() {
        hideSaveDraftOrDiscardModal();
        window.saveDraft();
      });
    }
    if (saveDraftDiscardBtn) {
      saveDraftDiscardBtn.addEventListener('click', function() {
        hideSaveDraftOrDiscardModal();
        resetForm(false);
        closeModal();
      });
    }
    if (saveDraftContinueBtn) {
      saveDraftContinueBtn.addEventListener('click', function() {
        hideSaveDraftOrDiscardModal();
        // Keep create-process-modal open; user continues creating steps
      });
    }
    
    // Define Inputs step 2: tab switching (Inventory | Outputs from previous steps | Other materials)
    const inputTabInventory = document.getElementById('input-tab-inventory');
    const inputTabPreviousOutput = document.getElementById('input-tab-previous-output');
    const inputTabNew = document.getElementById('input-tab-new');
    const panelInventory = document.getElementById('guided-inputs-panel-inventory');
    const panelPreviousOutput = document.getElementById('guided-inputs-panel-previous-output');
    const panelNew = document.getElementById('guided-inputs-panel-new');
    function switchInputTab(tab) {
      const isInventory = tab === 'inventory';
      const isPreviousOutput = tab === 'previous_output';
      const isNew = tab === 'new';
      if (inputTabInventory) {
        inputTabInventory.classList.toggle('flow-mode-segment--active', isInventory);
        inputTabInventory.setAttribute('aria-pressed', isInventory ? 'true' : 'false');
      }
      if (inputTabPreviousOutput) {
        inputTabPreviousOutput.classList.toggle('flow-mode-segment--active', isPreviousOutput);
        inputTabPreviousOutput.setAttribute('aria-pressed', isPreviousOutput ? 'true' : 'false');
      }
      if (inputTabNew) {
        inputTabNew.classList.toggle('flow-mode-segment--active', isNew);
        inputTabNew.setAttribute('aria-pressed', isNew ? 'true' : 'false');
      }
      if (panelInventory) panelInventory.style.display = isInventory ? 'block' : 'none';
      if (panelPreviousOutput) panelPreviousOutput.style.display = isPreviousOutput ? 'block' : 'none';
      if (panelNew) panelNew.style.display = isNew ? 'block' : 'none';
      if (isInventory && typeof window.renderInventoryItemCards === 'function') window.renderInventoryItemCards();
      if (isPreviousOutput && typeof window.renderPreviousOutputsList === 'function') window.renderPreviousOutputsList();
    }
    if (inputTabInventory) inputTabInventory.addEventListener('click', function() { switchInputTab('inventory'); });
    if (inputTabPreviousOutput) inputTabPreviousOutput.addEventListener('click', function() { switchInputTab('previous_output'); });
    if (inputTabNew) inputTabNew.addEventListener('click', function() { switchInputTab('new'); });

    const invCatTabs = document.getElementById('guided-inventory-category-tabs');
    if (invCatTabs && !invCatTabs.dataset.guidedInvCatBound) {
      invCatTabs.dataset.guidedInvCatBound = '1';
      invCatTabs.addEventListener('click', function(e) {
        const btn = e.target && e.target.closest ? e.target.closest('.flow-mode-segment[data-inventory-cat]') : null;
        if (!btn || !invCatTabs.contains(btn)) return;
        const cat = btn.getAttribute('data-inventory-cat');
        if (!cat) return;
        window._guidedInventoryCat = cat;
        if (typeof window.applyGuidedInventoryCategoryUI === 'function') window.applyGuidedInventoryCategoryUI();
      });
    }
    
    // Show "Outputs from previous steps" tab only when there is at least one previous (saved/finished) step
    window.updatePreviousOutputTabVisibility = function() {
      const tab = document.getElementById('input-tab-previous-output');
      const panel = document.getElementById('guided-inputs-panel-previous-output');
      if (!tab || !panel) return;
      let hasPreviousSteps = false;
      if (editingStepId) {
        const sorted = sortStepsForDisplay(createdSteps);
        const idx = sorted.findIndex(function(s) { return String(s.id) === String(editingStepId); });
        hasPreviousSteps = idx > 0;
      } else {
        hasPreviousSteps = createdSteps.length >= 1;
      }
      if (hasPreviousSteps) {
        tab.style.display = '';
        tab.removeAttribute('aria-hidden');
      } else {
        tab.style.display = 'none';
        tab.setAttribute('aria-hidden', 'true');
        if (tab.classList.contains('flow-mode-segment--active')) {
          switchInputTab('inventory');
        }
        panel.style.display = 'none';
      }
    };

    initStep4SegmentControls();
    initGuidedOutputsListModeSegments();
    initGuidedNewInputExecutionSegments();
  }

  /** The form arrives inert: until what was saved is back and its buttons are wired, a click would do nothing and
   * typing would be overwritten. A slow load says so and offers another try; the form still opens if it finishes.
   * It never opens on a step that couldn't be loaded. */
  async function openWizard() {
    const form = document.querySelector('#workflow-editor .workflow-editor__form');
    const status = document.getElementById('workflow-editor-status');
    const retry = document.getElementById('workflow-editor-retry');
    const say = function(text, canRetry) {
      if (status) status.querySelector('p').textContent = text;
      if (status) status.classList.toggle('workflow-editor__status--shown', canRetry);
      if (retry) retry.hidden = !canRetry;
    };
    if (retry) retry.addEventListener('click', function() { window.location.reload(); });
    say('Loading this stage', false);
    slowLoadTimer = setTimeout(function() {
      say('This stage is taking longer than usual to load. Check your connection, then try again.', true);
    }, SLOW_LOAD_MS);
    try {
      await startWizard();
    } finally {
      clearTimeout(slowLoadTimer);
      if (form && !stepNotLoaded) {
        wizardReady = true;
        form.inert = false;
      }
      if (form) form.removeAttribute('aria-busy');
      if (stepNotLoaded) say("This step couldn't be loaded. Check your connection, then try again.", true);
      else say('', false);
    }
  }

  // The visitor moved on while this visit's scripts were still loading: the page isn't ours.
  if (!document.currentScript.isConnected) return;

  // After a boosted visit DOMContentLoaded is long gone, and this script runs once for the new page.
  if (window.ProcessFlowPage.swappedIn) openWizard();
  else document.addEventListener('DOMContentLoaded', openWizard);

  function persistOnPageHide() {
    // Until it is ready the page holds only part of the draft. The whole of it is still in the session.
    if (!wizardReady || !isProcessFlowSpaPage() || !isOnOwnUrl()) return;
    if (typeof window.persistSpaWizardState === 'function') {
      try {
        window.persistSpaWizardState();
      } catch (e) {}
    }
  }
  window.addEventListener('pagehide', persistOnPageHide);

  window.ProcessFlowPage.onLeave(function() {
    processFlowWizardInitGeneration += 1; // stops a restore still under way
    clearTimeout(slowLoadTimer);
    window.removeEventListener('pagehide', persistOnPageHide);
  });
})();
