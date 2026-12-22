---
name: golive-ux
description: "Apply the approved exemplar to WB GL-UX-* rollout tasks. Use for 'go-live UX', 'apply the exemplar to this page' or 'roll out the reference journey'. Ordinary new pages, redesigns and exploring alternatives belong to page-design. Small unrelated bug and copy fixes skip this skill."
---

# Go-live UX

A journey can look polished in isolation while making producers relearn the same
task on every screen. Use one approved direction across the rollout. WB owns the
live brief. Follow [autonomy](../../../.agents/autonomy.md) for MR decisions.

1. **Check before claiming or starting.** Run the following read-only checks.

   ```bash
   wb show GL-DESIGN-BRIEF
   wb show GL-DESIGN-EXEMPLAR
   wb doc GL-DESIGN-BRIEF
   ```

   Stop if Johnny's explicit exemplar approval is missing from WB. Pass this
   dependency, the brief and the MR rules to every child task. Leave the exemplar
   and fixtures to Johnny and Codex. Small UI bug and copy fixes outside GL-UX
   can proceed independently.

2. **Scope the journey.** Read the live sections for dependencies, reservations,
   screen inventory, tier and test data before editing.

   ```bash
   for key in coordination plan audit tiers fixtures; do
     wb doc GL-DESIGN-BRIEF "$key"
   done
   ```

   Record FULL or LIGHT on the task. Reserve shared files and use a private test DB.
3. **Apply the exemplar.** Follow GL-UX-SYSTEM controls and the GL-UX-REFERENCE
   journey. Keep shared changes in the shared layer. Never explore competing
   directions during rollout.

   ```bash
   for key in visual journey principles language targets; do
     wb doc GL-DESIGN-BRIEF "$key"
   done
   ```

4. **Verify and report.** Run the applicable GL-UX-CHECKS and the tier's browser,
   role, isolation, accessibility and performance checks. Use the live checklist.

   ```bash
   for key in checks review mr; do
     wb doc GL-DESIGN-BRIEF "$key"
   done
   ```

   Fix, retest and recapture until the checks pass. Compare each UI pair with
   the exemplar. Both tiers need all three MR pairs for UI work. Apply the
   approval scope in `.agents/autonomy.md` if older WB wording differs.
   Never weaken a gate or count an unrun check as passing.

5. **Hand off.** Log the tier, per-screen evidence from `checks`, outstanding
   issues and verdict on the WB task. Use **blocked** for missing dependencies,
   **findings-open** for failed or incomplete checks, or **ready for review**
   with the MR link after verification. Follow `review` for independent
   cross-model review within two rounds. Keep unresolved items open on WB.

## Handoffs

- ← **entrypoint** or an assigned WB GL-UX task after the approval check.
- → **merge-request** for the verified evidence and review pipeline.
