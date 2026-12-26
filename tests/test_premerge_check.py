"""premerge_check finds what breaks when an MR meets the newest main, and never calls "could not check" a pass."""

import importlib.util
import os
import subprocess
import sys
import time

import pytest
import yaml

from scripts import premerge_check as premerge


@pytest.fixture(autouse=True)
def _a_machine_with_no_git_identity(monkeypatch):
    """As in CI: git has no name or email to fall back on."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.useConfigOnly")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    for name in ("EMAIL", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(name, raising=False)


def _migration(tree, revision, down):
    path = tree / "migrations/versions" / f"{revision}.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"revision = {revision!r}\ndown_revision = {down!r}\n")


@pytest.fixture
def repo(tmp_path):
    """main and an MR that both add a migration on top of the same one."""

    def git(*args):
        who = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        return subprocess.run(
            ("git", *who, *args), cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(message):
        git("add", "-A")
        git("commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "-q")
    (tmp_path / "alembic.ini").write_text("[alembic]\nscript_location = migrations\n")
    (tmp_path / "shared.txt").write_text("one\n")
    _migration(tmp_path, "base", None)
    base = commit("base")
    _migration(tmp_path, "theirs", "base")
    (tmp_path / "shared.txt").write_text("main\n")
    main = commit("main moves on")
    git("checkout", "-q", "--detach", base)
    _migration(tmp_path, "ours", "base")
    head = commit("the MR")
    (tmp_path / "shared.txt").write_text("mr\n")
    conflicting = commit("the MR edits the same line")
    git("checkout", "-q", "--detach", main)
    return tmp_path, head, conflicting


def test_two_good_branches_with_two_migration_heads_clash(repo):
    tree, head, _ = repo
    assert premerge.one_head(tree, sys.executable) is None
    assert premerge.join(tree, head) is None
    assert "2 migration heads (ours, theirs)" in premerge.one_head(tree, sys.executable)


def test_a_conflict_names_the_file(repo):
    tree, _, conflicting = repo
    assert premerge.join(tree, conflicting) == "conflicts with main in shared.txt"


@pytest.mark.parametrize(
    ("ours", "theirs", "clash"),
    [
        ("terraform/cloudflare/dns.tf", "terraform/cloudflare/access.tf", True),
        ("terraform/ci.py", ".gitlab-ci.yml", True),
        ("terraform/cloudflare/dns.tf", "terraform/cloudflare/notes.md", False),
        ("terraform/tests/test_ci.py", "terraform/cloudflare/access.tf", True),  # a plan runs for this too
        ("app.py", "terraform/cloudflare/access.tf", False),
        ("terraform/cloudflare/dns.tf", "app.py", False),
    ],
)
def test_a_terraform_plan_made_before_main_changed_is_out_of_date(tmp_path, ours, theirs, clash):
    def commit(name):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
        premerge.git("add", "-A", cwd=tmp_path)
        who = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        premerge.git(*who, "commit", "-qm", name, cwd=tmp_path)
        return premerge.git("rev-parse", "HEAD", cwd=tmp_path)

    premerge.git("init", "-q", cwd=tmp_path)
    base = commit("README")
    head = commit(ours)
    premerge.git("checkout", "-q", "--detach", base, cwd=tmp_path)
    main = commit(theirs)
    assert premerge.join(tmp_path, head) is None
    found = premerge.stale_plan(tmp_path, main, head)
    assert (found is not None) is clash
    if clash:
        assert theirs in found and ours not in found


def test_the_terraform_files_are_the_ones_the_apply_job_compares():
    """terraform/ci.py keeps the same list twice; a third copy here must not drift from it."""
    spec = importlib.util.spec_from_file_location("terraform_ci", premerge.REPO / "terraform/ci.py")
    ci = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ci)
    ref = premerge.git("rev-parse", "HEAD")
    tree = [line.split("\t") for line in premerge.git("ls-tree", "-r", ref).splitlines()]

    class Api:
        def all(self, path):
            return [{"path": path, "type": "blob", "id": meta.split()[2]} for meta, path in tree]

    assert premerge.terraform_files(ref, premerge.REPO) == ci.config_blobs(Api(), ref)


def test_a_terraform_file_moved_away_still_counts(tmp_path):
    def commit(message):
        premerge.git("add", "-A", cwd=tmp_path)
        who = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        premerge.git(*who, "commit", "-qm", message, cwd=tmp_path)
        return premerge.git("rev-parse", "HEAD", cwd=tmp_path)

    stack, archive = tmp_path / "terraform/cloudflare", tmp_path / "archive"
    stack.mkdir(parents=True)
    archive.mkdir()
    premerge.git("init", "-q", cwd=tmp_path)
    (stack / "old.tf").write_text("old\n" * 20)
    (stack / "kept.tf").write_text("kept\n")
    base = commit("base")
    (stack / "old.tf").rename(archive / "old.tf")
    head = commit("the MR moves it")
    premerge.git("checkout", "-q", "--detach", base, cwd=tmp_path)
    (stack / "dns.tf").write_text("dns\n")
    main = commit("main adds another")
    assert premerge.join(tmp_path, head) is None
    assert "dns.tf" in premerge.stale_plan(tmp_path, main, head)


def test_a_plan_is_expected_for_every_path_that_runs_one():
    rules = yaml.safe_load((premerge.REPO / "terraform/ci.yml").read_text())
    [changes] = [rule["changes"] for rule in rules["terraform_cloudflare_plan"]["rules"] if "changes" in rule]
    assert all(premerge.PLANNED.fullmatch(path.replace("**/*", "a/b.txt")) for path in changes), changes
    assert not premerge.PLANNED.fullmatch("ci/pipeline.yml")


def test_pytest_results_become_clashes_only_when_a_test_failed(tmp_path):
    (tmp_path / "test_ok.py").write_text("def test_a(): pass\n")
    (tmp_path / "test_bad.py").write_text("def test_b(): assert 0\n")
    (tmp_path / "test_broken.py").write_text("import nothing_like_this\n")
    run = lambda name, *more: premerge.pytest(tmp_path, sys.executable, "failing", name, *more)  # noqa: E731
    assert run("test_ok.py") is None
    assert run("test_bad.py") == "failing: test_bad.py::test_b"
    assert run("test_broken.py", "--collect-only") == "failing: test_broken.py"
    with pytest.raises(premerge.CheckError):
        run("test_missing.py")


@pytest.fixture
def pair(monkeypatch, tmp_path):
    monkeypatch.setattr(premerge, "CACHE", tmp_path)
    monkeypatch.setattr(premerge, "tips", lambda _mr: ("a" * 40, "b" * 40))


def test_only_a_pass_is_remembered(pair, monkeypatch):
    answers = [["2 migration heads"], []]
    monkeypatch.setattr(premerge, "check", lambda _main, _head: answers.pop(0))
    assert premerge.main(["12"]) == 1
    assert premerge.main(["12"]) == 0
    assert premerge.main(["!12"]) == 0  # a third check would have no answer left
    assert not answers


def test_a_check_that_could_not_run_is_not_a_pass_and_is_not_remembered(pair, monkeypatch, tmp_path):
    def broken(*_):
        raise premerge.CheckError("uv sync: offline")

    monkeypatch.setattr(premerge, "check", broken)
    assert premerge.main(["12"]) == 2
    assert not list(tmp_path.iterdir())


@pytest.fixture
def stubbed(repo, monkeypatch, tmp_path_factory):
    """check() on the small repo, without uv or a real test suite."""
    tree, head, _ = repo
    temp = tmp_path_factory.mktemp("temp")
    monkeypatch.setattr(premerge, "RUNS", temp)
    monkeypatch.setattr(premerge.tempfile, "tempdir", str(temp))
    monkeypatch.setattr(premerge, "REPO", tree)
    real = premerge.run

    def run(*cmd, **kwargs):
        if cmd[0] == "uv":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real(*(sys.executable if str(c).endswith(".venv/bin/python") else c for c in cmd), **kwargs)

    monkeypatch.setattr(premerge, "run", run)
    # git() defaults to the real repo, so point it at the small one.
    monkeypatch.setattr(premerge.git, "__defaults__", None)
    monkeypatch.setattr(premerge.git, "__kwdefaults__", {"cwd": tree})
    monkeypatch.setattr(premerge, "pytest", lambda _tree, _python, what, *_: what if "load" in what else None)
    return tree, head, temp


def test_check_merges_reports_every_clash_and_cleans_up(stubbed):
    tree, head, temp = stubbed
    clashes = premerge.check(premerge.git("rev-parse", "HEAD"), head)
    assert "2 migration heads" in clashes[0]
    assert clashes[1:] == ["tests that no longer load"]
    assert not list(temp.iterdir()) and len(premerge.git("worktree", "list").splitlines()) == 1


def test_a_tree_left_by_a_killed_run_is_swept_after_an_hour(stubbed):
    _, _, temp = stubbed
    for name, age in (("premerge-old", 7200), ("premerge-running", 60)):
        premerge.git("worktree", "add", "-q", "--detach", str(temp / name / "tree"), "HEAD")
        (temp / name / "owner").write_text((temp / name / "tree/.git").read_text())
        (temp / name).chmod(0o700)
        when = time.time() - age
        os.utime(temp / name, (when, when))
    premerge.sweep()
    assert [left.name for left in temp.iterdir()] == ["premerge-running"]
    assert "premerge-old" not in premerge.git("worktree", "list")


def test_every_consistency_test_exists():
    for target in premerge.CONSISTENCY:
        path, _, name = target.partition("::")
        assert f"def {name}" in (premerge.REPO / path).read_text()


def test_sweep_leaves_unrelated_old_folders_alone(stubbed):
    _, _, temp = stubbed
    notes = temp / "premerge-notes"
    notes.mkdir()
    (notes / "notes.txt").write_text("keep me")
    notes.chmod(0o700)
    (notes / "owner").write_text("someone else")
    os.utime(notes, (1, 1))
    premerge.sweep()
    assert (notes / "notes.txt").read_text() == "keep me"


def test_sweep_skips_a_long_check_and_failed_git_removal(stubbed, monkeypatch):
    with premerge._checkout("HEAD") as tree:
        os.utime(tree.parent, (1, 1))
        premerge.sweep()
        assert tree.is_dir()
        real = premerge.run
        monkeypatch.setattr(premerge, "run", lambda *cmd, **kw: subprocess.CompletedProcess(cmd, 1))
    assert tree.is_dir()
    premerge.sweep()
    assert tree.is_dir()
    monkeypatch.setattr(premerge, "run", real)
    premerge.sweep()
    assert not tree.parent.exists()
