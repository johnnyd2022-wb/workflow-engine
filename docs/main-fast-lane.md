# main: test what changed, deploy to test, then run everything

A merge reaches the test site after the tests it affects have passed. The full suite runs straight
afterwards, in its own queue. Production needs the full suite.

```
.gitlab-ci.yml                       ci/pipeline.yml, started twice
  ci_main        group ci-main         affected_tests + lint, security, migrations
                                       → docker_build_publish → deploy_test → cd_e2e → promote_test_stable
  ci_main_tests  group ci-main-tests   unit_tests (the full suite), perf_baseline       [BIZE_LANE=tests]
```

## What runs before the deploy

`affected_tests` asks `scripts/main_lane.py targets`. It takes the newest recorded full run that is
part of this commit and selects the tests affected by **everything since then**, not only by the
newest merge (`docs/test-impact-analysis.md`). A change whose full run was skipped or is still
running is therefore tested again.

It runs the full suite first when:

- the change can affect everything: a migration, `conftest.py`, the lockfile, an app config file
- the last full run failed, so the site isn't updated from a broken main on a partial test
- there is no recorded run, or the test-impact database can't be reached

That full run is recorded, so `unit_tests` sees the commit has passed and doesn't repeat it. Browser
tests are left out: the merge request ran them, and `cd_e2e` opens the deployed app in a browser.

`docker_build_publish` lists every blocking job in `needs:`, so advisory scans don't hold it up.
`tests/test_ci_main_lanes.py` fails if a new blocking job is missing from the list.

## When the full suite fails after a deploy

The pipeline is red, so `main_green` stops merging and `main_watch.py` sends its alert, as before.
The test site keeps the new version until a fix is merged. `test-stable`, the version `deploy_test`
rolls back to, has passed the affected tests and the browser check, but perhaps not the full suite.

## Production

`scripts/run_prod.sh` stops before it does anything unless main's pipeline for the exact commit
passed, full suite included (`scripts/check_main_tested.py`). If GitLab can't be asked, it stops.

## Several merges at once

`scripts/main_queue.py` thins out both queues: only the newest pipeline waiting to deploy, and only
the newest waiting for the full suite, is kept. One that has started its full suite, failed, or still
has a Terraform apply to run is never cancelled. See `docs/ci-one-pipeline.md`.

The runner can now have three things going at once: one merge request, one deploy, one full suite.
