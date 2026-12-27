"""main_queue cancels only queued main pipelines that a newer queued one covers completely."""

import re
import subprocess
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

        self.commits = [("success", "Merge")]  # main's, newest first: (pipeline status, message)
        self.nightly = None  # (status, the run whose commit it runs on)
        self.requests, self.failed, self.children, self.rerun, self.refused = [], {}, {}, [], set()

    def merge_requests(self, path):
        """The part rerun_stopped reads. None when the path belongs to the queue."""
        if path.startswith("repository/commits/"):
            ref = path.rsplit("/", 1)[1]
            i = 0 if ref == "main" else int(ref.removeprefix("main~"))
            status, message = self.commits[i]
            last = (
                {"id": 900 + i, "sha": f"main~{i}", "ref": "main", "source": "push", "status": status}
                if status
                else None
            )
            return {
                "id": f"main~{i}",
                "message": message,
                "last_pipeline": last,
                "parent_ids": [f"main~{i + 1}"],
                "committed_date": "2026-12-23T13:00:00+13:00",
            }
        if (found := re.match(r"pipelines/(\d+)", path)) and int(found[1]) >= 100:
            number = int(found[1])
            if path.endswith("/retry"):
                if number in self.refused:
                    raise subprocess.CalledProcessError(1, "glab")
                return self.rerun.append(number)
            if path.endswith("/bridges"):
                child = self.children.get(number)
                return [{"downstream_pipeline": {"id": child} if child else None}]
            if "/jobs" in path:
                return [
                    {"name": n, "allow_failure": f, "finished_at": t, "pipeline": {"id": number}}
                    for n, f, t in self.failed.get(number, [])
                ]
            return {"finished_at": "2026-12-23T00:00:00.000Z"}  # main's green pipeline
        return None

    def __call__(self, path, method="GET"):
        if (answer := self.merge_requests(path)) is not None or path.endswith("/retry"):
            return answer
        if path.startswith("pipelines?") and "source=schedule" in path:
            status, on = self.nightly or (None, None)
            return [{"id": 77, "sha": f"sha{on}", "status": status}] if status else []
        if found := re.search(r"source=push&sha=(sha\d+)&", path):
            return [dict(run) for run in reversed(self.runs) if run["sha"] == found[1]][:1]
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
            if number == 77:
                return {}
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
        monkeypatch.setattr(queue, "failed_requests", lambda: [(str(iid), iid) for iid in fake.requests])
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


BEFORE, AFTER = "2026-12-22T23:30:00.000Z", "2026-12-23T00:30:00.000Z"
STOPPED = [("main_green", False, BEFORE)]
REPAIR = "Update pypdf\n\nRepairs-Main: !914"


@pytest.mark.parametrize(
    "main, nightly, cancelled",
    [
        (("failed",), ("running", 1), [77]),
        (("failed",), ("waiting_for_resource", 1), [77]),
        (("success",), ("running", 1), []),
        (("running",), ("waiting_for_resource", 1), []),
        (("failed", "success"), ("running", 2), []),  # an older commit failed, not the one it runs on
        (("failed",), ("success", 1), []),  # finished: there is nothing left to cancel
        (("failed",), None, []),
    ],
)
def test_the_nightly_never_covers_up_a_commit_that_failed(gitlab, main, nightly, cancelled):
    """Everything in it is advisory, so it passes, and the gate would read a red main as green."""
    fake = gitlab(*main)
    fake.nightly = nightly
    assert queue.main([]) == 0
    assert fake.cancelled == cancelled


def test_a_merge_request_only_a_red_main_stopped_is_rerun(gitlab, capsys):
    fake = gitlab("success")
    fake.requests = [201, 202, 203, 204, 205]
    fake.failed = {
        201: STOPPED,
        202: [*STOPPED, ("ruff", False, BEFORE)],  # a fault of its own
        203: [*STOPPED, ("ci_image_current", True, BEFORE)],  # that job only warns
        204: [("main_green", False, AFTER)],  # asked after the repair, and still refused
        305: STOPPED,
    }
    fake.children = {205: 305}  # from before the gate moved into the parent
    queue.main(["--dry-run"])
    assert fake.rerun == [] and "would rerun !201" in capsys.readouterr().out
    queue.main([])
    assert fake.rerun == [201, 203, 305]


@pytest.mark.parametrize(
    ("commits", "rerun"),
    [
        ([("failed", "Merge")], False),
        ([("running", "Merge"), ("failed", "Merge")], False),
        ([("running", REPAIR), ("failed", "Merge")], True),
        ([(None, "Merge"), ("running", REPAIR), ("failed", "Merge")], True),
        ([("running", "Merge"), ("canceled", REPAIR), ("failed", "Merge")], True),
        ([("failed", REPAIR), ("success", "Merge")], False),
        ([("canceled", REPAIR), ("success", "Merge")], False),
        ([("running", "Merge"), ("success", "Merge")], True),
    ],
)
def test_reruns_start_when_the_repair_is_merged_and_not_before(gitlab, commits, rerun):
    fake = gitlab("success")
    fake.commits, fake.requests, fake.failed = commits, [201], {201: STOPPED}
    queue.main([])
    assert fake.rerun == ([201] if rerun else [])


def test_one_refused_rerun_does_not_stop_the_others(gitlab, capsys):
    fake = gitlab("success")
    fake.requests, fake.failed, fake.refused = [201, 202, 203], dict.fromkeys([201, 202, 203], STOPPED), {201}
    assert queue.main([]) == 0
    assert fake.rerun == [202, 203] and "could not rerun !201" in capsys.readouterr().out


def test_only_ready_merge_requests_whose_newest_pipeline_failed_are_looked_at(monkeypatch):
    def request(iid, status="FAILED", sha="new", draft=False):
        run = {"id": f"gid://gitlab/Ci::Pipeline/{iid}0", "sha": sha, "status": status} if status else None
        return {"iid": str(iid), "draft": draft, "diffHeadSha": "new", "headPipeline": run}

    nodes = [request(1), request(2, "SUCCESS"), request(3, sha="old"), request(4, draft=True), request(5, None)]
    asked = []

    def answer(command, **_):
        asked.append(command)
        return subprocess.CompletedProcess(
            command, 0, queue.json.dumps({"data": {"project": {"mergeRequests": {"nodes": nodes}}}})
        )

    monkeypatch.setattr(queue.subprocess, "run", answer)
    assert queue.failed_requests() == [("1", 10)]
    assert len(asked) == 1 and asked[0][:3] == ["glab", "api", "graphql"]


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


@pytest.mark.parametrize(
    "push, schedule, repaired",
    [
        ("failed", "success", False),
        ("failed", "running", False),
        ("success", "failed", True),
    ],
)
def test_repair_check_reads_the_same_push_as_the_gate(monkeypatch, push, schedule, repaired):
    def lookup(path):
        if path == "repository/commits/main":
            return {
                "id": "abc",
                "message": "Merge",
                "last_pipeline": {
                    "id": 50,
                    "sha": "abc",
                    "ref": "main",
                    "source": "schedule",
                    "status": schedule,
                },
            }
        if path == "pipelines?ref=main&source=push&sha=abc&per_page=1":
            return [{"id": 40, "sha": "abc", "ref": "main", "source": "push", "status": push}]
        assert path == "pipelines/40"
        return {"finished_at": AFTER}

    monkeypatch.setattr(queue, "glab", lookup)
    assert queue.repaired_at() == (AFTER if repaired else None)
