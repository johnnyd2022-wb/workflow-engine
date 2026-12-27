(function() {
  'use strict';

  // As a number: compared as text, position 10000 would come before 2000.
  function stepOrder(step) {
    return Number(step.position ?? step.step_number) || 0;
  }

  // The outputs of the steps before the one being edited, or of every step when a new one is being added.
  // A step can't be fed by itself or by a later one.
  function getPreviousStepOutputs(createdSteps, editingStepId) {
    const previousOutputs = [];
    const edited = editingStepId ? createdSteps.find(step => String(step.id) === String(editingStepId)) : null;
    const sortedSteps = createdSteps
      .filter(step => !edited || (step !== edited && stepOrder(step) < stepOrder(edited)))
      .sort((a, b) => (a.step_number || 0) - (b.step_number || 0));

    sortedSteps.forEach(step => {
      if (step.outputs && step.outputs.length > 0) {
        step.outputs.forEach(output => {
          if (output.name) {
            const stepNumber = step.step_number || 0;
            previousOutputs.push({
              source_output_id: output.id || null,
              name: output.name,
              quantity: output.quantity !== null && output.quantity !== undefined ? output.quantity : null,
              unit: output.unit || '',
              inventory_type: output.inventory_type || null,
              step_number: stepNumber,
              is_previous_output: true,
              displayName: `Step ${stepNumber}: ${output.name}`
            });
          }
        });
      }
    });

    console.log('getPreviousStepOutputs: found', previousOutputs.length, 'outputs from', sortedSteps.length, 'steps');
    console.log('Step numbers:', sortedSteps.map(s => s.step_number));

    return previousOutputs;
  }

  window.ProcessModalPreviousOutputs = Object.freeze({ getPreviousStepOutputs });
})();
