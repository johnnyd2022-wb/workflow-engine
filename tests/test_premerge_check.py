"""premerge_check finds what breaks when an MR meets the newest main, and never calls "could not check" a pass."""

import subprocess
import sys

import pytest

from scripts import premerge_check as premerge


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


@pytest.mark.parametrize(("clashes", "code"), [([], 0), (["2 migration heads"], 1)])
def test_the_answer_is_remembered_for_that_pair(pair, monkeypatch, clashes, code):
    monkeypatch.setattr(premerge, "check", lambda _main, _head: clashes)
    assert premerge.main(["12"]) == code
    monkeypatch.setattr(premerge, "check", lambda *_: pytest.fail("checked twice"))
    assert premerge.main(["!12"]) == code


def test_a_check_that_could_not_run_is_not_a_pass_and_is_not_remembered(pair, monkeypatch, tmp_path):
    def broken(*_):
        raise premerge.CheckError("uv sync: offline")

    monkeypatch.setattr(premerge, "check", broken)
    assert premerge.main(["12"]) == 2
    assert not list(tmp_path.iterdir())


def test_every_consistency_test_exists():
    for target in premerge.CONSISTENCY:
        path, _, name = target.partition("::")
        assert f"def {name}" in (premerge.REPO / path).read_text()
