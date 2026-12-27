"""The red-main gate must inspect main even for stacked merge requests."""

import io
import json

import pytest

from scripts import check_main_pipeline


@pytest.fixture(autouse=True)
def _outside_runner(monkeypatch):
    monkeypatch.delenv("CI_JOB_ID", raising=False)


def test_stacked_mr_checks_default_branch(monkeypatch):
    requested = {}

    class Response(io.BytesIO):
        status = 200

    class Connection:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, _method, path, **_kwargs):
            requested["path"] = path

        def getresponse(self):
            payload = {
                "id": "a" * 40,
                "last_pipeline": {"sha": "a" * 40, "ref": "main", "source": "push", "status": "success"},
            }
            return Response(json.dumps(payload).encode())

        def close(self):
            pass

    monkeypatch.setenv("CI_API_V4_URL", "https://gitlab.example/api/v4")
    monkeypatch.setenv("CI_SERVER_HOST", "gitlab.example")
    monkeypatch.setenv("CI_PROJECT_ID", "123")
    monkeypatch.setenv("CI_DEFAULT_BRANCH", "main")
    monkeypatch.setenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "feature/parent")
    monkeypatch.setenv("CI_JOB_TOKEN", "test-token")
    monkeypatch.setattr(check_main_pipeline, "HTTPSConnection", Connection)

    assert check_main_pipeline.main() == 0
    assert requested["path"] == "/api/v4/projects/123/repository/commits/main"


def _gate(monkeypatch, status, labels=None):
    class Response(io.BytesIO):
        status = 200

    class Connection:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, *_args, **_kwargs):
            pass

        def getresponse(self):
            payload = {
                "id": "a" * 40,
                "last_pipeline": {"sha": "a" * 40, "ref": "main", "source": "push", "status": status},
            }
            return Response(json.dumps(payload).encode())

        def close(self):
            pass

    monkeypatch.setenv("CI_API_V4_URL", "https://gitlab.example/api/v4")
    monkeypatch.setenv("CI_SERVER_HOST", "gitlab.example")
    monkeypatch.setenv("CI_PROJECT_ID", "123")
    monkeypatch.setenv("CI_DEFAULT_BRANCH", "main")
    monkeypatch.setenv("CI_JOB_TOKEN", "test-token")
    if labels is None:
        monkeypatch.delenv("CI_MERGE_REQUEST_LABELS", raising=False)
    else:
        monkeypatch.setenv("CI_MERGE_REQUEST_LABELS", labels)
    monkeypatch.setattr(check_main_pipeline, "HTTPSConnection", Connection)
    return check_main_pipeline.main()


@pytest.mark.parametrize("labels", [None, "", "ui,docs", "fixes-main-later", "not-fixes-main"])
def test_red_main_blocks_an_unlabelled_merge_request(monkeypatch, labels):
    assert _gate(monkeypatch, "failed", labels) == 1


@pytest.mark.parametrize("labels", ["fixes-main", "ui, fixes-main", "fixes-main,security"])
def test_red_main_lets_through_the_merge_request_labelled_to_repair_it(monkeypatch, labels, capsys):
    """Without this a red main blocks its own fix: nothing can merge, including the repair."""
    assert _gate(monkeypatch, "failed", labels) == 0
    assert "allowed through to repair it" in capsys.readouterr().out


def test_green_main_passes_with_or_without_the_label(monkeypatch):
    assert _gate(monkeypatch, "success") == 0
    assert _gate(monkeypatch, "success", "fixes-main") == 0


def _walk(monkeypatch, chain, labels=None, messages=None, nightly_at=None):
    """chain: list of pipeline statuses from main's head backwards (None = no pipeline).
    messages: {place in the chain: commit message}."""
    shas = [str(i) * 40 for i in range(len(chain))]
    requested = []

    class Response(io.BytesIO):
        status = 200

    class Connection:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, _method, path, **_kwargs):
            requested.append(path.rsplit("/", 1)[1])

        def getresponse(self):
            ref = requested[-1]
            if ref.startswith("pipelines?"):
                from urllib.parse import parse_qs

                params = parse_qs(ref.split("?", 1)[1])
                assert params["source"] == ["push"] and params["ref"] == ["main"]
                sha = params["sha"][0]
                push = {"ref": "main", "sha": sha, "source": "push", "status": chain[shas.index(sha)]}
                return Response(json.dumps([push]).encode())
            i = 0 if ref == "main" else shas.index(ref)
            payload = {"id": shas[i], "parent_ids": shas[i + 1 : i + 2], "message": (messages or {}).get(i, "Merge")}
            if chain[i] is not None:
                payload["last_pipeline"] = {"sha": shas[i], "ref": "main", "source": "push", "status": chain[i]}
            if i in (nightly_at or {}):
                payload["last_pipeline"].update(source="schedule", status=nightly_at[i])
            return Response(json.dumps(payload).encode())

        def close(self):
            pass

    monkeypatch.setenv("CI_API_V4_URL", "https://gitlab.example/api/v4")
    monkeypatch.setenv("CI_SERVER_HOST", "gitlab.example")
    monkeypatch.setenv("CI_PROJECT_ID", "123")
    monkeypatch.setenv("CI_DEFAULT_BRANCH", "main")
    monkeypatch.setenv("CI_JOB_TOKEN", "test-token")
    if labels is None:
        monkeypatch.delenv("CI_MERGE_REQUEST_LABELS", raising=False)
    else:
        monkeypatch.setenv("CI_MERGE_REQUEST_LABELS", labels)
    monkeypatch.setattr(check_main_pipeline, "HTTPSConnection", Connection)
    return check_main_pipeline.main(), requested


@pytest.mark.parametrize("head", ["running", "pending", "created", None])
def test_main_mid_pipeline_is_judged_by_the_newest_finished_pipeline(monkeypatch, head, capsys):
    """The commonest red MR gate: main still building after the previous merge."""
    code, requested = _walk(monkeypatch, [head, "success"])
    assert code == 0
    assert requested == ["main", "1" * 40]
    assert "still building" in capsys.readouterr().out


@pytest.mark.parametrize("head", ["running", None])
def test_main_mid_pipeline_after_a_red_pipeline_still_blocks(monkeypatch, head):
    assert _walk(monkeypatch, [head, "failed", "success"])[0] == 1
    assert _walk(monkeypatch, [head, "failed"], "fixes-main")[0] == 0


def test_red_head_blocks_without_walking(monkeypatch):
    code, requested = _walk(monkeypatch, ["failed", "success"])
    assert code == 1
    assert requested == ["main"]


def test_walk_is_bounded_and_fails_closed(monkeypatch):
    chain = ["running"] * (check_main_pipeline.MAX_WALK + 3) + ["success"]
    code, requested = _walk(monkeypatch, chain)
    assert code == 1
    assert len(requested) == check_main_pipeline.MAX_WALK + 1


def test_pipelines_a_newer_queued_one_covers_are_passed_over(monkeypatch):
    """What scripts/main_queue.py leaves behind: the newest finished pipeline still decides."""
    covered = ["waiting_for_resource", "canceled", "canceled", "running"]
    assert _walk(monkeypatch, [*covered, "success"])[0] == 0
    assert _walk(monkeypatch, [*covered, "failed", "success"])[0] == 1
    assert _walk(monkeypatch, [*covered, "skipped", "success"])[0] == 1
    many = ["running"] + ["canceled"] * (check_main_pipeline.MAX_WALK + 5)
    assert _walk(monkeypatch, [*many, "success"])[0] == 0


def test_a_cancelled_pipeline_with_nothing_newer_to_decide_blocks(monkeypatch):
    assert _walk(monkeypatch, ["canceled", "success"])[0] == 1
    assert _walk(monkeypatch, [None, "canceled", "success"])[0] == 1


def test_the_walk_past_cancelled_pipelines_is_bounded(monkeypatch):
    code, requested = _walk(monkeypatch, ["running"] + ["canceled"] * 100 + ["success"])
    assert code == 1
    assert len(requested) == check_main_pipeline.MAX_COMMITS


REPAIR = "Merge branch 'fix/pypdf-7' into 'main'\n\nRepairs-Main: !914"


@pytest.mark.parametrize("status", ["waiting_for_resource", "running", None])
def test_other_merge_requests_carry_on_once_a_repair_is_merged(monkeypatch, status, capsys):
    """Nobody waits for main's full suite after a repair (Johnny, 2026-12-23)."""
    assert _walk(monkeypatch, [status, "failed"], messages={0: REPAIR})[0] == 0
    assert "repairs main" in capsys.readouterr().out
    # Also behind later merges, and when a newer queued pipeline replaced the repair's own.
    assert _walk(monkeypatch, ["running", status, "failed"], messages={1: REPAIR})[0] == 0
    assert _walk(monkeypatch, ["running", "canceled", "failed"], messages={1: REPAIR})[0] == 0


def test_a_repair_that_failed_or_came_before_the_failure_does_not_open_the_gate(monkeypatch):
    assert _walk(monkeypatch, ["failed", "failed"], messages={0: REPAIR})[0] == 1
    assert _walk(monkeypatch, ["running", "failed", "running"], messages={1: REPAIR})[0] == 1
    assert _walk(monkeypatch, ["running", "failed", "running"], messages={2: REPAIR})[0] == 1


@pytest.mark.parametrize("message", ["Repairs-Main: soon", "This says Repairs-Main: !914 in a sentence", None])
def test_only_the_exact_line_counts_as_a_repair(monkeypatch, message):
    assert _walk(monkeypatch, ["running", "failed"], messages={0: message})[0] == 1


@pytest.mark.parametrize(("refusals", "code"), [([429], 0), ([429, 503, 502], 0), ([429] * 4, 1), ([404], 1)])
def test_a_busy_gitlab_is_asked_again_and_never_read_as_green(monkeypatch, refusals, code):
    """After a repair many pipelines ask at once and GitLab refuses some (429), as on 2026-12-23."""
    waited, left = [], list(refusals)
    monkeypatch.setattr(check_main_pipeline.time, "sleep", waited.append)
    answer = {"id": "a" * 40, "last_pipeline": {"sha": "a" * 40, "ref": "main", "source": "push", "status": "success"}}

    class Response(io.BytesIO):
        def __init__(self, body):
            super().__init__(body)
            self.status = left.pop(0) if left else 200

    class Connection:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, *_args, **_kwargs):
            pass

        def getresponse(self):
            return Response(json.dumps(answer).encode())

        def close(self):
            pass

    for name in ("CI_SERVER_HOST", "CI_PROJECT_ID", "CI_JOB_TOKEN"):
        monkeypatch.setenv(name, "gitlab.example")
    monkeypatch.setenv("CI_API_V4_URL", "https://gitlab.example/api/v4")
    monkeypatch.setenv("CI_DEFAULT_BRANCH", "main")
    monkeypatch.delenv("CI_MERGE_REQUEST_LABELS", raising=False)
    monkeypatch.setattr(check_main_pipeline, "HTTPSConnection", Connection)
    assert check_main_pipeline.main() == code
    assert len(waited) == (0 if refusals == [404] else min(len(refusals), 3))


@pytest.mark.parametrize(
    "push, nightly, previous, message, expected",
    [
        ("failed", "success", "success", "Merge", 1),
        ("failed", "running", "success", "Merge", 1),
        ("running", "success", "failed", "Merge", 1),
        ("success", "failed", "failed", "Merge", 0),
        ("running", "success", "failed", REPAIR, 0),
        ("failed", "success", "success", REPAIR, 1),
        ("canceled", "success", "success", "Merge", 1),
    ],
)
def test_gate_uses_the_push_even_when_the_nightly_finished_first(
    monkeypatch, push, nightly, previous, message, expected
):
    assert _walk(monkeypatch, [push, previous], messages={0: message}, nightly_at={0: nightly})[0] == expected


def test_nightly_does_not_revive_a_superseded_push(monkeypatch):
    assert _walk(monkeypatch, ["running", "canceled", "failed"], nightly_at={1: "success"})[0] == 1
    assert _walk(monkeypatch, ["running", "canceled", "success"], nightly_at={1: "success"})[0] == 0


@pytest.mark.parametrize("runs", [[], [{"sha": "different", "ref": "main", "source": "push", "status": "success"}]])
def test_missing_or_mismatched_push_cannot_turn_a_nightly_green(runs):
    commit = {"id": "abc", "last_pipeline": {"source": "schedule", "status": "success"}}
    with pytest.raises(check_main_pipeline.GateError):
        check_main_pipeline.push_pipeline(commit, "main", lambda _: runs)
