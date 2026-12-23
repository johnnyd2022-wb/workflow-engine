# When main is red: the repair lane

A red main blocks every merge. The merge request (MR) that repairs it goes first, and everyone else
carries on as soon as it is merged. A security advisory that fails `uv_audit` on main is the same case.
Johnny decided this on 2026-12-23, after a two-line fix waited behind CI runs that could not pass.

## You are repairing main

1. Check that nobody else is: open MRs with the `fixes-main` label, and the WB board.
2. Branch from the latest `origin/main` and change only what repairs it.
3. Create the MR **with the label**: `glab mr create --label fixes-main ...`. GitLab reads the label when
   the pipeline is created. If you add it later, start a new pipeline from the MR's Pipelines tab.
4. The MR runs the usual checks in a queue of its own (`ci_mr_repair`), so it waits for nobody. It needs
   the usual review, and Johnny's approval if the change is one he approves.
5. Merge it with this line in the merge commit:

   ```bash
   glab mr merge <mr> --sha <commit> --yes --message "<MR title>

   Repairs-Main: !<mr>"
   ```

From that merge on, `main_green` lets the other MRs through. They don't wait for main's own pipeline.
Without the line, everyone waits until main's full suite has passed.

An MR uses the CI files on its own branch. One that branched before 2026-12-23 doesn't know the line and still
waits for main to go green, unless `origin/main` is merged into it.

Nothing checks that the line names the right MR, so write it only when you merge the repair. Use the label and
the line only for a change that repairs main. Neither skips a check on the MR itself.

## Your MR was stopped by a red main

`main_green` fails before your MR joins the queue. It is asked again after the queue, in case main went red
while your MR waited. You don't need to do anything: `scripts/main_queue.py` runs every two minutes and reruns
each MR that failed only on `main_green`, once main is repaired. Drafts are not rerun. Don't label your MR `fixes-main` to get past it.

If a test that the repair fixed also fails on your branch, merge `origin/main` into it and push.

## If the repair doesn't hold

Main still runs everything after the merge. If that pipeline fails, main is red again, `main_green` stops
MRs again, and Johnny is told (`docs/main-watch.md`).

Production still needs the full suite: `scripts/run_prod.sh` refuses a commit that hasn't passed it.

## Where it lives

| Part | File |
|---|---|
| The gate and both queues | `.gitlab-ci.yml` (`main_green`, `ci_mr`, `ci_mr_repair`); `ci/pipeline.yml` asks `main_green` again |
| Who may pass | `scripts/check_main_pipeline.py` |
| The automatic reruns | `scripts/main_queue.py` |

A repair can run next to a normal MR pipeline, so the runner can have four things going at once.
