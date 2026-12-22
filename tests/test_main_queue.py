"""main_queue cancels only queued main pipelines that a newer queued one covers completely."""

import re
from pathlib import Path

import pytest
import yaml

from scripts import main_queue as queue

ROOT = Path(__file__).resolve().parents[1]


class GitLab:
    """main's pipelines, oldest first. Commit N is part of commit M when N <= M."""

    def __init__(self, *statuses):
        self.runs = [{"id": i, "sha": f"sha{i}", "status": status} for i, status in enumerate(statuses, 1)]
        self.jobs, self.pulse, self.diverged, self.cancelled = {}, set(), set(), []
        self.retried = set()  # queued again, after having run
        self.lanes = {}  # deployed: (ci_main, ci_main_tests, the full suite's child pipeline)
        self.finished = set()
        self.job_status = "created"
        self.starts = None  # starts just after the list was read

    def __call__(self, path, method="GET"):
        if path.startswith("pipelines?"):
            assert "ref=main" in path and "source=push" in path
            listed = [dict(run) for run in reversed(self.runs)]
            if self.starts:
                self.runs[self.starts - 1]["status"] = "running"
            return listed
        if path.startswith("repository/commits?"):
            before, sha = map(int, re.search(r"=sha(\d+)\.\.sha(\d+)&path=services/pulse", path).groups())
            assert before == sha - 1, "must cover the whole merge"
            return [{"id": "c"}] if sha in self.pulse else []
        if path.startswith("repository/merge_base?"):
            older, newer = re.findall(r"sha(\d+)", path)
            return {"id": "elsewhere" if int(older) in self.diverged else f"sha{min(int(older), int(newer))}"}
        number = int(re.match(r"pipelines/(\d+)", path)[1])
        if path.endswith("/cancel"):
            assert method == "POST"
            self.cancelled.append(number)
            self.runs[number - 1]["status"] = "canceled"
        elif "/jobs" in path:
            return [{"name": name, "status": self.job_status} for name in self.jobs.get(number, [])]
        elif path.endswith("/bridges"):
            first, suite, child = self.lanes.get(number, (W, "created", None))
            return [
                {"name": "ci_main", "status": first, "downstream_pipeline": {"id": 9}},
                {"name": "ci_main_tests", "status": suite, "downstream_pipeline": child},
            ]
        run = self.runs[number - 1]
        fresh = run["status"] == "waiting_for_resource" and number not in self.retried and number not in self.lanes
        finished = "2026-12-22" if number in self.finished else None
        started = None if fresh else "2026-12-22"
        return run | {"before_sha": f"sha{number - 1}", "started_at": started, "finished_at": finished}


@pytest.fixture
def gitlab(monkeypatch):
    def start(*statuses):
        fake = GitLab(*statuses)
        monkeypatch.setattr(queue, "glab", fake)
        return fake

    return start


W = "waiting_for_resource"


def test_only_the_newest_queued_run_is_left_and_a_started_one_is_never_touched(gitlab):
    fake = gitlab("success", "running", W, W, W)
    assert queue.main([]) == 0
    assert fake.cancelled == [3, 4]
    queue.main([])
    assert fake.cancelled == [3, 4]


def test_a_single_queued_run_stays(gitlab):
    fake = gitlab("failed", "running", W)
    queue.main([])
    assert fake.cancelled == []


def test_a_run_with_a_terraform_apply_stays_in_the_queue(gitlab):
    fake = gitlab("running", W, W, W)
    fake.jobs[2] = ["terraform_cloudflare_apply"]
    queue.main([])
    assert fake.cancelled == [3]


def test_a_run_that_changes_the_real_time_service_stays(gitlab):
    fake = gitlab("running", W, W, W)
    fake.pulse = {3}
    queue.main([])
    assert fake.cancelled == [2]


def test_a_run_the_newest_does_not_contain_stays(gitlab):
    fake = gitlab("running", W, W)
    fake.diverged = {2}
    queue.main([])
    assert fake.cancelled == []


@pytest.mark.parametrize("started", [2, 3])
def test_nothing_is_cancelled_when_the_queue_moved_meanwhile(gitlab, started):
    fake = gitlab("success", W, W)
    fake.starts = started
    queue.main([])
    assert fake.cancelled == []


@pytest.mark.parametrize("retried", [2, 3])
def test_a_retried_run_is_neither_cancelled_nor_relied_on(gitlab, retried):
    """It looks queued while its deploy may be running, and cancelling it would hide that it failed."""
    fake = gitlab("running", W, W)
    fake.retried = {retried}
    fake.lanes = {retried: ("failed", "skipped", None)}
    queue.main([])
    assert fake.cancelled == []


DEPLOYED = ("success", W, None)


def test_only_the_newest_deployed_run_waits_for_the_full_suite(gitlab):
    """Runs 2 to 4 are deployed and wait for the full suite; 5 and 6 still wait to deploy."""
    fake = gitlab("running", W, W, W, W, W)
    fake.lanes = {2: DEPLOYED, 3: DEPLOYED, 4: DEPLOYED}
    queue.main([])
    assert sorted(fake.cancelled) == [2, 3, 5]


@pytest.mark.parametrize(
    ("lanes", "why"),
    [
        (("running", "created", None), "still deploying"),
        (("success", W, {"id": 5}), "the full suite has started before"),
        (("failed", W, None), "its deploy failed"),
    ],
)
@pytest.mark.parametrize("which", [2, 3])
def test_a_deployed_run_in_any_other_state_is_left_alone(gitlab, lanes, why, which):
    fake = gitlab("running", W, W)
    fake.lanes = {2: DEPLOYED, 3: DEPLOYED} | {which: lanes}
    queue.main([])
    assert fake.cancelled == [], why


@pytest.mark.parametrize(
    ("apply", "cancelled"), [("created", []), ("running", []), ("failed", []), ("canceled", []), ("success", [2])]
)
def test_only_a_successful_terraform_apply_lets_a_deployed_run_go(gitlab, apply, cancelled):
    """GitLab calls the pipeline waiting even when its apply failed, and a cancelled one no longer shows it."""
    fake = gitlab("running", W, W)
    fake.lanes, fake.jobs, fake.job_status = {2: DEPLOYED, 3: DEPLOYED}, {2: ["terraform_cloudflare_apply"]}, apply
    queue.main([])
    assert fake.cancelled == cancelled


def test_a_deployed_run_that_finished_once_or_still_has_a_job_is_left_alone(gitlab):
    fake = gitlab("running", W, W, W)
    fake.lanes = {2: DEPLOYED, 3: DEPLOYED, 4: DEPLOYED}
    fake.finished, fake.jobs = {2}, {3: ["terraform_cloudflare_apply"]}
    queue.main([])
    assert fake.cancelled == []


def test_dry_run_only_says_what_it_would_do(gitlab, capsys):
    fake = gitlab("running", W, W)
    queue.main(["--dry-run"])
    assert fake.cancelled == []
    assert "would cancel 2" in capsys.readouterr().out


def test_glab_sends_the_method(monkeypatch):
    sent = []

    class Done:
        stdout = "{}"

    monkeypatch.setattr(queue.subprocess, "run", lambda command, **_: sent.append(command) or Done)
    queue.glab("pipelines/1/cancel", method="POST")
    assert sent == [["glab", "api", "-X", "POST", f"{queue.PROJECT}/pipelines/1/cancel"]]


def test_every_path_main_checks_only_when_changed_is_known():
    """A new `changes:` rule for main would be skipped along with a cancelled run unless it is listed."""
    jobs = yaml.safe_load((ROOT / "ci/pipeline.yml").read_text())
    paths = {
        path.split("/**")[0]
        for job in jobs.values()
        if isinstance(job, dict)
        for rule in job.get("rules") or []
        if "changes" in rule and "BIZE_COMMIT_BEFORE_SHA" in rule["changes"]["compare_to"]
        for path in rule["changes"]["paths"]
    }
    assert paths == set(queue.CHECKED_ONLY_WHEN_CHANGED)
