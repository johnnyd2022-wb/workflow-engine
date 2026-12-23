# Registry-backed CD: build once, promote what's proven

## Why this exists

Before this, `scripts/git_workflow.sh` / `scripts/run_test.sh` / `scripts/deploy_test_simple.sh`
all built the Docker image **on the deploy target itself**, from whatever was checked out at
that moment. There was no registry, no immutable artifact, and no way to prove the thing
running in test was the thing CI had actually tested — CI and deploy were two separate,
unconnected processes that happened to use the same Dockerfile.

This flow decouples them: CI builds and pushes one immutable, SHA-addressed image; CD pulls
*that exact image* and never rebuilds. "Ship what was tested" is enforceable because the
deploy step is a `docker pull <sha>`, not a second build that could silently diverge.

## The pipeline (all `main`-only, after main's blocking checks pass, see main-fast-lane.md)

```
docker_build_publish          build+push $CI_REGISTRY_IMAGE/app:test-<sha>, $CI_REGISTRY_IMAGE/mcp:test-<sha>
        |                     and $CI_REGISTRY_IMAGE/pulse:test-<sha> and :prod-<sha>
deploy_test                   pull :test-<sha>, run it as workflow-engine-test, then Pulse from
        |                     pulse:test-<sha> as pulse-test (optional), then the MCP
        |                     server from mcp:test-<sha> as workflow-engine-mcp-test
        |
cd_e2e                        Playwright against the just-deployed container (E2E_BASE_URL),
        |                     plus the MCP smoke test against the MCP container (E2E_MCP_URL)
        |
   pass ----------------------------------------- fail
        |                                           |
promote_test_stable                    rollback_test_on_failure
(tag :test-<sha> -> :test-stable)      (redeploy whatever :test-stable
                                         already points to -- untouched,
                                         since promotion never ran)
```

`:test-stable` only ever moves forward in `promote_test_stable`, and only after a real
browser has exercised the deployed container and passed. A broken candidate never gets
promoted, so a failure can never leave `:test-stable` pointing at something broken — rollback
is just "redeploy the tag that was never advanced."

## The MCP server rides along, and cannot roll the app back

`deploy_test_simple.sh <app-image> <mcp-image>` deploys the app, waits for it to be healthy, and only then
runs `scripts/run_mcp.sh test` for the public MCP server (`bize_mcp`, spec `.agents/specs/public-mcp.md`
"Deploy (8.2d)"). Exit codes: **3** = the new app never became healthy, so the job redeploys `:test-stable`;
**4** = the app is healthy but the MCP server is not, so the job fails and the app is left alone. The
rollback redeploys the app image only, so it never touches the MCP container. `mcp:test-<sha>` and
`mcp:prod-<sha>` are the same bytes under two tags (there is one `mcp` target); there is no `mcp:test-stable`.
Production has no CD: `scripts/run_prod.sh` runs `scripts/run_mcp.sh prod` itself after the app.

## Pulse rides along too, and can never fail a deploy

`deploy_test_simple.sh <app-image> <mcp-image> <pulse-image>` starts Pulse, the real-time service
(`services/pulse/README.md`), as `pulse-test` once the app is healthy: on `workflow-observability`, listening on
`:8090` (so `pulse-test:8090` on that network) and published on `127.0.0.1:8091` for the Cloudflare tunnel. Real
time is an enhancement, every page polls without it, so Pulse never changes the exit code: with no secret, a failed
pull, a failed start or an unhealthy container, the job notes it and goes on (an unhealthy one is removed rather
than left crash-looping). A Pulse that is up but not yet `LISTEN`ing is a warning naming `PULSE_DATABASE_URL`. A
rollback passes no Pulse image, so `pulse-test` is left as it is. The image build is optional in the same way: if
`docker_build_publish` cannot build or push `pulse:*`, it warns and the app still deploys (the Pulse pull then fails
and `pulse-test` is left as it is).

It starts only when both CI/CD variables exist (environment `test`): `PULSE_TICKET_SECRET_TEST` (32+ bytes, shared
with the app, which gets it by name) and `PULSE_DATABASE_URL_TEST` (the DSN for its one `LISTEN` connection; URL-encode
the password). The app also gets `PULSE_PUBLIC_URL` from `[realtime] public_url` in `app/config/test.ini`. Whether
pages use Pulse is `[realtime] enabled` there, which the deploy never overrides.

## Why one repository, not one tag

`$CI_REGISTRY_IMAGE/app` is a single image repository with environment-prefixed tags
(`test-<sha>`, `prod-<sha>`, `test-stable`) — not a shared registry with unrelated images
dumped into it as tags of a generic name, and not a single `:latest` tag a deploy blindly
trusts without knowing what SHA it actually is. Every deploy pulls a specific, immutable tag.

## Production runs the image that was tested on test

`docker_build_publish` builds one app image and one MCP image per commit. Neither holds an
`ENVIRONMENT`: every `docker run` passes it, and it picks the config file, the port and the port the
health check calls. `promote_test_stable` runs only after `cd_e2e` has passed. It gives those same
images their `prod-<sha>` tags, so a `prod-` tag means "this image ran on test and passed there".
`cd_e2e` and `promote_test_stable` both check that the test site is running exactly those images
(`ci/assert_on_test.sh`), so retrying a job after a rollback or a rebuild can't promote another one.

`rollback_test_on_failure` (`ci/roll_back_test.sh`) does nothing when test no longer runs this commit's app, so
retrying an old pipeline can't undo a newer deploy. Once it has succeeded GitLab doesn't run it again: if you
retry `deploy_test` and `cd_e2e` and the browser tests fail again, retry the rollback by hand.

When `cd_e2e` fails, its `cd-e2e-app.log` artifact holds what the app logged meanwhile. The rollback removes
the container that failed, so that is the only copy.

`scripts/run_prod.sh` builds nothing. It needs main's pipeline for the commit to have passed, full
suite included (`docs/main-fast-lane.md`), then takes `app:prod-<sha>` and `mcp:prod-<sha>`, checks
their commit label and runs them by image ID. CI uses this machine's Docker, so the images are
normally here already; otherwise it pulls them, which needs a `docker login` to the registry.

`run_test.sh` and `run_admin.sh` still build on this machine from the commit.

## Image builds use the existing deployment runner

`docker_build_publish` runs on the `deploy-target` shell executor with the host
Docker socket. The ordinary Docker executor is unprivileged, so a Docker-in-Docker
service cannot run there. This follows the [GitLab shell-executor Docker build pattern](https://docs.gitlab.com/ci/docker/using_docker_build/#use-the-shell-executor). Main-only builds retain the same test/production image
tags and downstream deployment gates. A resource group serialises image builds
across pipelines, and registry credentials use a temporary private Docker config
removed on exit.

The deployment runner starts shell jobs as `gitlab-runner`. Run setup after
recreating its container or if Docker Desktop resets the socket on restart.
Run these commands from the WSL host where the socket belongs to the Docker
group. Verify that the host GID is nonzero and belongs to that group first.

```bash
stat -c '%G %g %a' /var/run/docker.sock
docker exec -i --env HOST_DOCKER_GID="$(stat -c %g /var/run/docker.sock)" gitlab-runner \
  bash -s < scripts/setup_runner_docker_access.sh
docker exec --user gitlab-runner --env DOCKER_API_VERSION=1.43 gitlab-runner docker version
```

Docker Desktop can expose a root:root socket with mode 0755 inside the
container even when the WSL socket is root:docker 0660. In that case setup
uses the supplied host GID to restore the Docker group and mode 0660 on the
mounted socket. This affects the underlying socket and any other containers
sharing it. For a nonzero socket group, setup leaves permissions alone.
It adds the runner to the socket group and verifies access in a fresh session
without restarting jobs. This is host Docker access,
which grants control of host containers: keep the runner scoped to trusted jobs.
The ordinary MR jobs retain the Docker executor without a host socket mount.
Group membership is in the runner container's writable layer, so rerun setup
when that container is recreated. The Docker CLI and runner API1.43 setting must
also remain configured as described below.

## Runner setup — done

The `deploy-target` tag is a real, registered runner, not a placeholder: a second
`[[runners]]` entry (project runner id `54420399`) added to this project's existing
self-hosted `gitlab-runner` container, alongside the original `docker`-executor one
(`biz-e`, id `53089900`, untouched).

It's a **separate runner definition, not a converted one**, deliberately — the existing
runner's `docker` executor is what every other job here (`ruff`, `unit_tests`, `semgrep`,
etc.) relies on for `image:` isolation, and `image:` is silently ignored under `shell`
executor. Converting the existing runner wholesale would have broken all of those. The
new one uses `executor = "shell"` instead: the `docker` executor spins up a **fresh
container per job**, which by this runner's config only mounts `/cache`, not the host's
`/var/run/docker.sock` — no path to the real containers a tunnel/DNS actually points at.
`shell` executor runs job scripts directly in the runner's own environment, which has the
host socket bind-mounted in (`/var/run/docker.sock:/var/run/docker.sock`).

Two things the runner container needed that its base image doesn't ship with, found by
actually trying to run a job rather than assuming the socket mount was sufficient:
- **`docker` CLI itself** — `gitlab/gitlab-runner:latest` has the socket but no client
  binary. Installed via `apt-get install docker.io` inside the running container. This is
  a live modification to the container's writable layer, not baked into the image — if
  this container is ever removed and recreated from scratch, this step needs repeating.
- **`DOCKER_API_VERSION=1.43`** as a runner-level `environment` entry in `config.toml`.
  The apt-installed CLI (29.1.3) defaults to a newer Docker API than the host daemon
  (24.0.5, max 1.43) supports, and — unlike this machine's own host-side `docker` CLI,
  which auto-negotiates down — errors instead of downgrading automatically.

Still open: `XERO_CLIENT_ID_TEST` / `XERO_CLIENT_SECRET_TEST` (and the lowercase pair the
script also sets) as masked CI/CD variables, if the deployed test container needs a
working Xero OAuth connection. Optional in the same sense PostHog is below — omit them
and Xero connect just won't complete; nothing else breaks.

`POSTHOG_PROJECT_API_KEY` is **deliberately not wired up in CD at all** — it's genuinely
optional (an empty key just means client-side RUM doesn't initialize;
`config_loader.rum_posthog_api_key` falls back to `""`, no crash) and CD has no KeePassXC
to resolve it from. `scripts/deploy_test_simple.sh` only attempts KeePassXC resolution
when run locally with no image ref; CD never requests it and the container just runs
without that one env var.

**GitLab Container Registry** must be enabled for the project (Settings → General →
Visibility → Container Registry). `CI_REGISTRY`, `CI_REGISTRY_USER`,
`CI_REGISTRY_PASSWORD`, and `CI_REGISTRY_IMAGE` are then auto-populated by GitLab for every
job — no separate token needed for the registry itself, unlike Renovate/Socket.

## Production is not deployed by CI

Nothing in this pipeline deploys production; a person runs `scripts/run_prod.sh`
(`docs/production-deploy.md`). Deploying test on every merge was an explicit decision. Doing the same
for production is a much bigger risk and needs its own explicit sign-off.

## Local dev is unaffected

`scripts/deploy_test_simple.sh` still works exactly as before when run with no arguments — it
builds locally, same as always. The registry-pull path only activates when it's given an
image reference as `$1` (what the CD jobs above do).

### Manual staging safeguards

For a human-triggered local build, `scripts/run_test.sh` now requires clean tracked
files at freshly fetched main and builds from that commit's archive, leaving local
untracked files untouched and outside the image. It backs up the existing test database
before migrations, checks
a candidate alongside the running app, and restores the previous app on failed
handover. It binds loopback port 8001 and retains a stopped previous container after
success. See [manual deployment and recovery](production-deploy.md#manual-staging-deployment).
The registry CD path described here still uses `deploy_test_simple.sh` and its
`:test-stable` flow. Its locking/rollback is separate; avoid concurrent manual and CI
deployments. No production backup or database is involved in a staging deploy.
