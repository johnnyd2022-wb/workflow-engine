# CI image and runner: how jobs start quickly

Background for anyone changing `ci/Dockerfile.ci`, `CI_IMAGE_TAG` or the runner. How pipelines
queue is in `docs/ci-one-pipeline.md`. The name dates from the October 2026 speed-up; the file
keeps it because `ci/Dockerfile.ci` points here, and changing even a comment in that file changes
the image tag.

## One pipeline per push

`workflow:rules` in `.gitlab-ci.yml` skips the branch pipeline when the branch has an open merge
request, so a push starts one pipeline and not two. The SAST scan (`semgrep-sast`) therefore runs
in the merge-request pipeline. A new push to a merge request cancels the pipeline it replaces.
`main` opts out: a later merge never cancels a release or a deploy.

## The CI image

`ci/Dockerfile.ci` holds uv, the locked dependencies, the PostgreSQL client, Node.js and Chromium,
which the Python jobs would otherwise install on every run.

- **The tag is a hash** of `ci/Dockerfile.ci`, `pyproject.toml` and `uv.lock`
  (`scripts/ci_image_tag.py`). The runner caches images and would never pull a reused tag again.
- **A stale image is safe, only slower.** Every job still runs `uv sync`, which installs the
  difference. Other install steps are skipped only when `CI_PREBUILT` is set, so jobs also run on
  a bare `python` image.
- **After a dependency or Dockerfile change,** `main` builds the new image (`ci_image_build`) and
  `ci_image_current` warns until `CI_IMAGE_TAG` in `.gitlab-ci.yml` is set to the tag it prints.
  Do that only once `main` has built the image: a tag that doesn't exist yet fails every job when
  it pulls the image.

## The runner host

These settings are on the host, not in this repository: `~/.config/gitlab-runner/config.toml`,
which the `gitlab-runner` container sees as `/etc/gitlab-runner/config.toml`. The runner reloads
the file by itself.

- **`pull_policy = ["if-not-present"]`** on the Docker runner. A new base image needs a deliberate
  `docker pull` on the host, for example `docker pull python:3.14-bookworm`.
- **uv downloads are shared between jobs.** `~/.cache/gitlab-runner-uv` on the host is mounted at
  `/uv-cache`, with `UV_CACHE_DIR=/uv-cache` and `UV_LINK_MODE=copy`.
- **`concurrent` is limited by memory, not cores.** A job takes about 1 to 1.5 GB of what WSL is
  given, which it shares with the app and the databases. With more jobs than fit, they start sooner
  and then swap.
