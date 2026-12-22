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
            return [{"name": name} for name in self.jobs.get(number, [])]
        run = self.runs[number - 1]
        started = None if run["status"] == "waiting_for_resource" and number not in self.retried else "2026-12-22"
        return run | {"before_sha": f"sha{number - 1}", "started_at": started}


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
