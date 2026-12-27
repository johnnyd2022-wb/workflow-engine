# One pipeline at a time (CI-ONE-PIPELINE)

The self-hosted GitLab runner (Docker executor, `concurrent = 10`, 20 cores under WSL2) is
CPU-bound. When pipelines overlap the load average reaches about 26 and every job slows down
(measured 2026-12-08: 86–92% user CPU, 0–2% I/O wait, no swapping). So CI runs **at most one
merge-request pipeline and one main pipeline at a time**. The rest wait in GitLab and start
oldest first.

## How

```
.gitlab-ci.yml (parent)                         ci/pipeline.yml (child: every CI job)
  main_green  seconds, no queue: stops a merge request while main is red
  ci_mr_repair  … group ci-mr-repair       ──►    the same as ci_mr, for the MR that repairs main (docs/main-repair.md)
  ci_mr    trigger, resource_group ci-mr   ──►    ruff, relevant_tests, mr_e2e, semgrep-sast, …
  ci_main  trigger, resource_group ci-main ──►    affected_tests, …, docker_build_publish, deploy_test, …
  ci_main_tests  … group ci-main-tests     ──►    unit_tests, after ci_main (docs/main-fast-lane.md)
  terraform_cloudflare_plan / _apply (terraform/ci.yml, unchanged)
```

- Each trigger job uses `strategy: mirror`. It holds its resource group until the whole child
  pipeline has finished, and takes the child's exact status. A failing child job fails the
  trigger job, which fails the parent pipeline. The parent is the MR's head pipeline, so
  "Pipelines must succeed", `main_green` (`scripts/check_main_pipeline.py`) and
  `merge-queue.sh` see the child's result.
- `ci_mr` takes merge-request pipelines and branch pipelines for branches with no MR yet.
  `ci_main` takes main: merges (affected tests → build → `deploy_test`) and schedules (the nightly
  E2E run). A long nightly run therefore holds up a merge's deploy until it ends.
- A waiting pipeline shows its trigger job as "Waiting for resource: ci-mr".
- **Superseded MR pipelines leave the queue.** `workflow:auto_cancel:on_new_commit:
  interruptible` plus `interruptible: true` on `ci_mr` cancel an older pipeline for the same
  MR, whether it is running or still waiting. GitLab never auto-cancels main (`ci_main` is
  `interruptible: false` and main's workflow rule sets `on_new_commit: none`). The child needs
  its own `workflow:` doing the same: GitLab judges each older pipeline on the ref, child
  pipelines included, by that pipeline's own `on_new_commit`, so without it a main child
  defaults to `conservative` and the next merge would cancel it mid-test. The deploy chain
  (`docker_build_publish`, `deploy_test`, `cd_e2e`, `promote_test_stable`,
  `rollback_test_on_failure`) and `terraform_cloudflare_apply` are `interruptible: false`.
- `pytest -n` is capped at 8 per job (it is 6 today). `tests/test_ci_one_pipeline.py` pins this
  and the rest of the design.

## When several merges are waiting on main

A run of merges can queue for a long time. The newest queued pipeline holds the code of all the
older ones, so `scripts/main_queue.py` cancels the older ones every two minutes. It does the same for
deployed pipelines that wait for the full suite. In the deploy queue it leaves alone:

- a pipeline that has ever started, a retried one included, and the nightly schedule
- one with a job of its own, such as `terraform_cloudflare_apply`: that job only applies the MR it
  was reviewed in
- one that changes `services/pulse`, which `pulse_go` checks on main only when it changed

`gitleaks`, `backend_size` and `cache_graph` compare with the previous merge too, so on main they
don't see a cancelled pipeline's changes. They already ran on those changes, and had to pass, in
each merge request.

`main_green` passes over a cancelled main pipeline while a newer one is still to finish, so the
newest finished one decides (`scripts/check_main_pipeline.py`).

The nightly is advisory. When a schedule or other pipeline is newest, both the MR gate
and the repair worker look up the push for the exact main commit. The nightly may finish
before or after the push. Cancellation on red only saves runner time.

Before rollout verify that the job token can list project pipelines with GitLab's
[READ_PIPELINES permission](https://docs.gitlab.com/ci/jobs/fine_grained_permissions/).
The gate stops if the lookup is refused or gives no matching push. Do not put a personal
access token in an MR job.

A cancelled pipeline also leaves out, for its commit:

- the `test-<sha>` and `prod-<sha>` images. Deploy the commit of a pipeline that ran.
- the CI image, if its inputs changed and then changed again in a newer merge. Set `CI_IMAGE_TAG`
  only to a tag that `ci_image_build` says it built.
- a performance and a test-impact sample.

Don't cancel the newest queued pipeline by hand: the ones it covered are already cancelled. If you
do, retry that same pipeline: one started from the web isn't a push pipeline, so `main_green` and
`main_queue.py` don't see it.

When a pipeline that covers several merges fails, any of them can be the cause:
`journalctl --user -u main-queue` lists what each one covered.

GitLab's `on_new_commit: conservative` looks like it does this, but don't use it on main. It only
counts ordinary jobs as started, not trigger jobs, so it would cancel `ci_main` in mid-test.

It runs on the runner's machine. `~/.config/systemd/user/main-queue.service`:

```ini
[Unit]
Description=Cancel main pipelines that a newer queued one covers
Documentation=file:///home/johnny/workflow-engine/docs/ci-one-pipeline.md
ConditionPathExists=/home/johnny/workflow-engine/scripts/main_queue.py

[Service]
Type=oneshot
WorkingDirectory=/home/johnny/workflow-engine
Environment=PATH=/home/johnny/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin
ExecStart=/home/johnny/.local/bin/python3 scripts/main_queue.py
TimeoutStartSec=100
```

`~/.config/systemd/user/main-queue.timer`:

```ini
[Unit]
Description=Tidy main's pipeline queue every two minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=2min

[Install]
WantedBy=timers.target
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now main-queue.timer
systemctl --user disable --now main-queue.timer   # to test and deploy every merge again
```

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

Never give a child job the `ci-mr`, `ci-mr-repair`, `ci-main` or `ci-main-tests` resource group: under `oldest_first` it would
wait on its own parent forever. Terraform stays in the parent because its rules read
`CI_PIPELINE_SOURCE`.

## Settings applied through the API, not YAML (run once, after merge)

Resource-group process mode can't be set in YAML. The groups exist once the first pipeline has
used them:

```bash
glab api -X PUT "projects/76311154/resource_groups/ci-mr"   -f process_mode=oldest_first
glab api -X PUT "projects/76311154/resource_groups/ci-mr-repair" -f process_mode=oldest_first
glab api -X PUT "projects/76311154/resource_groups/ci-main" -f process_mode=oldest_first
glab api -X PUT "projects/76311154/resource_groups/ci-main-tests" -f process_mode=oldest_first
glab api "projects/76311154/resource_groups" | python3 -m json.tool   # check: all oldest_first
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

## Dependency updates (Renovate)

Renovate runs in its own project, `whistlebird/renovate-runner`, on weekday mornings, and opens its merge
requests here. What it updates is set by `renovate.json`. Don't move it to a schedule in this project: `main_green`
reads a commit's latest pipeline, so a passing Renovate run on main would hide a failing one.
