(function() {
  'use strict';

  // As a number: compared as text, position 10000 would come before 2000.
  function stepOrder(step) {
    return Number(step.position ?? step.step_number) || 0;
  }

  function linksOf(step) {
    return (step.inputs || []).map(input => input && input.source_output_id).filter(Boolean).map(String);
  }

  // Every step output with this id. It should be one: with more, the link can't say which it means.
  function outputsWithId(steps, outputId) {
    return steps.flatMap(step => (step.outputs || [])
      .filter(output => output && String(output.id) === String(outputId))
      .map(output => `${output.name} in ${step.name}`));
  }

  function makerOf(steps, outputId) {
    return steps.find(step => (step.outputs || []).some(output => output && String(output.id) === String(outputId)));
  }

  // Whether a step uses what another makes, directly or through the steps between them.
  function dependsOn(steps, step, target, seen = new Set()) {
    if (seen.has(step)) return false;
    seen.add(step);
    return linksOf(step).some(id => {
      const maker = makerOf(steps, id);
      return !!maker && (maker === target || dependsOn(steps, maker, target, seen));
    });
  }

  // The one rule for a link: its output is made by an earlier step that doesn't itself wait for this one.
  // Returns why it doesn't hold (and any extra way to fix it), or null. An output no step here makes can still be another recipe's, so a
  // link that was already saved is only pointed out; one picked in this wizard was made here, and has gone.
  function linkProblem(input, steps, editingStepId) {
    const id = input.source_output_id;
    if (!id) return null;
    const name = input.name || 'This input';
    const edited = editingStepId ? steps.find(step => String(step.id) === String(editingStepId)) : null;
    const maker = makerOf(steps, id);
    if (!maker) {
      if (input.saved && String(input.saved.source_output_id) === String(id)) {
        return { blocks: false, why: `No step in this workflow makes ${name}. If another workflow makes it, leave it as it is.` };
      }
      return { blocks: true, why: `No step makes ${name} any more.` };
    }
    const sharing = outputsWithId(steps, id);
    if (sharing.length > 1) {
      return {
        blocks: false,
        message: `${sharing.join(' and ')} share one link, so biz-e can't tell which is meant. ` +
          `Remove one from its step, add it again as a new output, then pick ${name} here again.`
      };
    }
    if (!edited) return null;
    if (maker === edited) {
      return { blocks: true, why: `This step makes ${name} itself.` };
    }
    if (dependsOn(steps, maker, edited)) {
      return { blocks: true, why: `${maker.name} makes ${name}, but it needs what this step makes first.` };
    }
    if (stepOrder(maker) >= stepOrder(edited)) {
      return { blocks: true, why: `${maker.name} makes ${name}, but it now comes after this step.`, fix: `move ${maker.name} back before it` };
    }
    return null;
  }

  // The outputs of the steps before the one being edited, or of every step when a new one is being added.
  // A step can't be fed by itself, by a later one, or by one that waits for it.
  function getPreviousStepOutputs(createdSteps, editingStepId) {
    const previousOutputs = [];
    const edited = editingStepId ? createdSteps.find(step => String(step.id) === String(editingStepId)) : null;
    const sortedSteps = createdSteps
      .filter(step => !edited || (step !== edited && stepOrder(step) < stepOrder(edited) && !dependsOn(createdSteps, step, edited)))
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

  window.ProcessModalPreviousOutputs = Object.freeze({ getPreviousStepOutputs, linkProblem });
})();
