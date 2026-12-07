# One pipeline at a time (CI-ONE-PIPELINE)

The self-hosted GitLab runner (Docker executor, `concurrent = 10`, 20 cores under WSL2) is
CPU-bound. When pipelines overlap the load average reaches about 26 and every job slows down
(measured 2026-12-08: 86–92% user CPU, 0–2% I/O wait, no swapping). So CI runs **at most one
merge-request pipeline and one main pipeline at a time**. The rest wait in GitLab and start
oldest first.

## How

```
.gitlab-ci.yml (parent)                         ci/pipeline.yml (child: every CI job)
  ci_mr    trigger, resource_group ci-mr   ──►    ruff, relevant_tests, mr_e2e, semgrep-sast, …
  ci_main  trigger, resource_group ci-main ──►    unit_tests, …, docker_build_publish, deploy_test, …
  terraform_cloudflare_plan / _apply (terraform/ci.yml, unchanged)
```

- Each trigger job uses `strategy: mirror`. It holds its resource group until the whole child
  pipeline has finished, and takes the child's exact status. A failing child job fails the
  trigger job, which fails the parent pipeline. The parent is the MR's head pipeline, so
  "Pipelines must succeed", `main_green` (`scripts/check_main_pipeline.py`) and
  `merge-queue.sh` see the child's result.
- `ci_mr` takes merge-request pipelines and branch pipelines for branches with no MR yet.
  `ci_main` takes main: merges (tests → build → `deploy_test`) and schedules (the nightly
  E2E run and Renovate). A long nightly run therefore holds up a merge's deploy until it ends.
- A waiting pipeline shows its trigger job as "Waiting for resource: ci-mr".
- **Superseded MR pipelines leave the queue.** `workflow:auto_cancel:on_new_commit:
  interruptible` plus `interruptible: true` on `ci_mr` cancel an older pipeline for the same
  MR, whether it is running or still waiting. main is never auto-cancelled (`ci_main` is
  `interruptible: false` and main's workflow rule sets `on_new_commit: none`). The child needs
  its own `workflow:` doing the same: GitLab judges each older pipeline on the ref, child
  pipelines included, by that pipeline's own `on_new_commit`, so without it a main child
  defaults to `conservative` and the next merge would cancel it mid-test. The deploy chain
  (`docker_build_publish`, `deploy_test`, `cd_e2e`, `promote_test_stable`,
  `rollback_test_on_failure`) and `terraform_cloudflare_apply` are `interruptible: false`.
- `pytest -n` is capped at 8 per job (it is 6 today). `tests/test_ci_one_pipeline.py` pins this
  and the rest of the design.

## Writing jobs in the child

A child pipeline's `CI_PIPELINE_SOURCE` is always `parent_pipeline`, and it has no push event of
its own. So in `ci/pipeline.yml`:

| Instead of | Use |
|---|---|
| `only: [merge_requests]`, `$CI_PIPELINE_SOURCE == "merge_request_event"` | `- *if_mr` (`$CI_MERGE_REQUEST_IID` is set; GitLab passes the parent's `CI_MERGE_REQUEST_*` to the child) |
| `only: [main]` | `- *if_main` |
| `only: [schedules]` | `- *if_schedule` (`$BIZE_PIPELINE_SOURCE == "schedule"`) |
| `except: variables: [$E2E_NIGHTLY == "1"]` | `- *nightly_never`, first in the rules |
| `$CI_PIPELINE_SOURCE` in a script | `$BIZE_PIPELINE_SOURCE` (the parent's source, forwarded by the trigger job) |
| `$CI_COMMIT_BEFORE_SHA` | `$BIZE_COMMIT_BEFORE_SHA` |
| `changes: [paths]` | `changes: {compare_to: $CI_MERGE_REQUEST_DIFF_BASE_SHA, paths: [...]}`. Without `compare_to`, `changes` is always true in a child |

Never give a child job the `ci-mr` or `ci-main` resource group: under `oldest_first` it would
wait on its own parent forever. Terraform stays in the parent because its rules read
`CI_PIPELINE_SOURCE`.

## Settings applied through the API, not YAML (run once, after merge)

Resource-group process mode can't be set in YAML. The groups exist once the first pipeline has
used them:

```bash
glab api -X PUT "projects/76311154/resource_groups/ci-mr"   -f process_mode=oldest_first
glab api -X PUT "projects/76311154/resource_groups/ci-main" -f process_mode=oldest_first
glab api "projects/76311154/resource_groups" | python3 -m json.tool   # check: both oldest_first
```

"Auto-cancel redundant pipelines" is a project setting (Settings → CI/CD → General pipelines). It
must be **on**. To check it and turn it on:

```bash
glab api "projects/76311154" | python3 -c 'import json,sys; print(json.load(sys.stdin)["auto_cancel_pending_pipelines"])'
glab api -X PUT "projects/76311154" -f auto_cancel_pending_pipelines=enabled
```

## Tools that read jobs

A parent pipeline's `/pipelines/:id/jobs` lists only its own jobs (Terraform). The CI jobs live in
the child, reached through `/pipelines/:id/bridges` → `downstream_pipeline.id`.
`scripts/ci_health.py` follows the bridges (`failed_jobs_with_children`). Any watcher that reads
job names from a pipeline ID must do the same.
