#!/usr/bin/env python3
"""Test a merge request joined to the newest main, just before it merges.

An MR's pipeline tests the MR alone. When main has moved on, two MRs that each pass can still break main
together: a second migration head, a new route missing from a list, a renamed argument. GitLab's answer
(merge trains) is a paid feature, so `wb merge-check` runs this instead. It merges the MR into origin/main in a
throwaway worktree and checks that:

* there is exactly one alembic head;
* a Terraform plan the MR carries was made from the files main will have (terraform/ci.py refuses to apply it
  otherwise, but only after the merge, which turns main red);
* every test file still loads;
* the tests that compare the whole codebase with a written list still pass (CONSISTENCY).

It takes about a minute, touches no database, and remembers a pass for that pair of commits.

    python3 scripts/premerge_check.py <mr>

Exit 0: fine together. 1: they clash (says how). 2: could not check, which is not a pass.
"""

from __future__ import annotations

import fcntl
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

# `wb merge-check` runs main's copy of this file from a temporary place, so it says where the repo is.
REPO = Path(os.environ.get("PREMERGE_REPO") or Path(__file__).resolve().parent.parent)
CACHE = Path.home() / ".cache/workflow-engine-premerge"
RUNS = CACHE / "runs"
# Whole-codebase tests that need no database. One that does must not go here: this runs before the MR's
# migrations exist anywhere.
CONSISTENCY = (
    "tests/openapi/test_coverage.py",
    "tests/test_cache_graph.py",
    "tests/test_knowledge_docs.py",
    "tests/test_staff_site_roles.py::test_endpoint_registry_covers_live_methods_and_new_routes_deny",
)
HEADS = (
    "from alembic.config import Config; from alembic.script import ScriptDirectory; "
    "print(*ScriptDirectory.from_config(Config('alembic.ini')).get_heads())"
)


# What terraform/ci.py's config_digest() covers: the plan stands only for exactly these files.
TERRAFORM = re.compile(r"\.gitlab-ci\.yml|terraform/ci\.(yml|py)|terraform/(cloudflare|modules)/.*\.(tf|hcl|json)")

# terraform/ci.yml runs a plan on the MR, and an apply on main, when any of these changes.
PLANNED = re.compile(r"\.gitlab-ci\.yml|terraform/ci\.(yml|py)|terraform/(cloudflare|modules|tests)/.*")


class CheckError(RuntimeError):
    pass


def run(*cmd, cwd, timeout=60, **env):
    clean = {k: v for k, v in os.environ.items() if k not in ("ENVIRONMENT", "VIRTUAL_ENV", "PYTHONPATH")}
    try:
        return subprocess.run(cmd, cwd=cwd, env=clean | env, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as error:
        raise CheckError(f"{cmd[0]} {cmd[1]}: {error}") from None


def git(*args, cwd=REPO):
    out = run("git", *args, cwd=cwd)
    if out.returncode:
        raise CheckError(f"git {args[0]}: {out.stderr.strip()[-200:]}")
    return out.stdout.strip()


def tips(mr: int) -> tuple[str, str]:
    refs = {"main": "refs/heads/main", "mr": f"refs/merge-requests/{mr}/head"}
    found = dict(reversed(line.split("\t")) for line in git("ls-remote", "origin", *refs.values()).splitlines())
    if missing := [ref for ref in refs.values() if ref not in found]:
        raise CheckError(f"origin has no {missing[0]}")
    git("fetch", "-q", "origin", *refs.values())
    return found[refs["main"]], found[refs["mr"]]


def join(tree: Path, head: str) -> str | None:
    """Merge the MR into the worktree at main. Returns the clash, or None."""
    # Git insists on a name even though nothing is committed, and a CI runner has none.
    who = ("-c", "user.name=premerge", "-c", "user.email=premerge@localhost")
    out = run("git", *who, "merge", "--no-commit", "--no-ff", head, cwd=tree)
    if out.returncode:
        files = git("diff", "--name-only", "--diff-filter=U", cwd=tree).split()
        if not files:
            raise CheckError(f"git merge: {(out.stderr or out.stdout).strip()[-200:]}")
        return "conflicts with main in " + ", ".join(files[:5])
    return None


def terraform_files(ref: str, cwd: Path) -> dict[str, str]:
    """Path -> content ID of what a Terraform plan made at ``ref`` stands for."""
    rows = (line.split("\t") for line in git("ls-tree", "-r", ref, cwd=cwd).splitlines())
    return {path: meta.split()[2] for meta, path in rows if TERRAFORM.fullmatch(path)}


def stale_plan(tree: Path, main: str, head: str) -> str | None:
    """Call after ``join``. The MR's plan was made from its own files, so the joined ones must be the same."""
    if not any(
        map(PLANNED.fullmatch, git("diff", "--name-only", "--no-renames", f"{main}...{head}", cwd=tree).splitlines())
    ):
        return None  # no plan ran
    planned = terraform_files(head, tree)
    joined = terraform_files(git("write-tree", cwd=tree), tree)
    changed = sorted(path for path in planned.keys() | joined.keys() if planned.get(path) != joined.get(path))
    if not changed:
        return None
    return f"its Terraform plan is out of date (main changed {', '.join(changed[:5])}): merge main in and review the new plan"


def one_head(tree: Path, python: str) -> str | None:
    out = run(python, "-c", HEADS, cwd=tree)
    if out.returncode:
        return "the migrations do not load: " + (out.stderr.strip().splitlines() or ["no output"])[-1][:200]
    heads = out.stdout.split()
    return None if len(heads) == 1 else f"{len(heads)} migration heads ({', '.join(heads)}): rebase and re-parent yours"


def pytest(tree: Path, python: str, what: str, *args) -> str | None:
    # A database name that does not exist, so nothing here can read or write a real one.
    out = run(
        *(python, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args),
        cwd=tree,
        timeout=180,
        PYTEST_XDIST_WORKER="premerge",
    )
    if out.returncode == 0:
        return None
    bad = re.findall(r"^(?:FAILED|ERROR) (\S+)", out.stdout, re.M)
    if out.returncode not in (1, 2) or not bad:
        raise CheckError(f"{what}: pytest exit {out.returncode}: {(out.stdout + out.stderr).strip()[-300:]}")
    return f"{what}: " + ", ".join(dict.fromkeys(bad[:5]))


def _private(path: Path) -> bool:
    return (
        path.is_dir()
        and not path.is_symlink()
        and path.lstat().st_uid == os.getuid()
        and path.stat().st_mode & 0o077 == 0
    )


def _remove(folder: Path, marker) -> None:
    tree = folder / "tree"
    marker.seek(0)
    identity = marker.read()
    if not identity.startswith("gitdir: "):
        return
    if tree.exists():
        # Check both the worktree identity and registration. Git must remove it itself.
        if tree.is_symlink() or (tree / ".git").read_text() != identity:
            return
        if run("git", "worktree", "remove", "--force", str(tree), cwd=REPO).returncode:
            return
    if not tree.exists() and set(folder.iterdir()) == {folder / "owner"}:
        (folder / "owner").unlink()
        folder.rmdir()


def sweep() -> None:
    """Age alone never proves a run was abandoned. The kernel releases its lock on exit."""
    if not RUNS.exists() or not _private(RUNS):
        return
    for left in RUNS.glob("premerge-*"):
        try:
            if not _private(left) or time.time() - left.stat().st_mtime <= 3600:
                continue
            owner = left / "owner"
            if owner.is_symlink() or not owner.is_file() or owner.stat().st_uid != os.getuid():
                continue
            with owner.open() as marker:
                fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                _remove(left, marker)
        except (OSError, UnicodeError, CheckError):
            continue  # busy, changed under us, or not ours to remove


@contextmanager
def _checkout(main: str):
    RUNS.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not _private(RUNS):
        raise CheckError("unsafe premerge directory")
    folder = Path(tempfile.mkdtemp(prefix="premerge-", dir=RUNS))
    tree = folder / "tree"
    with (folder / "owner").open("x+") as marker:
        fcntl.flock(marker, fcntl.LOCK_EX)
        try:
            git("worktree", "add", "-q", "--detach", str(tree), main)
            marker.write((tree / ".git").read_text())
            marker.flush()
            yield tree
        finally:
            _remove(folder, marker)


def check(main: str, head: str) -> list[str]:
    with _checkout(main) as tree:
        if clash := join(tree, head):
            return [clash]
        if clash := stale_plan(tree, main, head):
            return [clash]
        sync = run("uv", "sync", "-q", "--frozen", "--extra", "dev", "--extra", "mcp", cwd=tree, timeout=120)
        if sync.returncode:
            raise CheckError(f"uv sync: {sync.stderr.strip()[-200:]}")
        python = str(tree / ".venv/bin/python")
        with ThreadPoolExecutor() as pool:
            jobs = [
                pool.submit(one_head, tree, python),
                pool.submit(pytest, tree, python, "tests that no longer load", "tests", "--collect-only"),
                *(pool.submit(pytest, tree, python, "tests that fail", test) for test in CONSISTENCY),
            ]
            return [clash for job in jobs if (clash := job.result())]


def main(argv: list[str]) -> int:
    if len(argv) != 1 or not argv[0].lstrip("!").isdigit():
        print(__doc__, file=sys.stderr)
        return 2
    mr = int(argv[0].lstrip("!"))
    # Stopped part way, still take the temporary worktree away: turn the signal into a normal exit.
    for stop in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(stop, lambda *_: sys.exit(2))
    try:
        sweep()
        base, head = tips(mr)
        # Only a pass is remembered: a clash is worth checking again, and an empty file can't be half written.
        passed = CACHE / f"{base}-{head}.ok"
        clashes = [] if passed.exists() else check(base, head)
        if not clashes:
            CACHE.mkdir(parents=True, exist_ok=True)
            passed.touch()
    except CheckError as error:
        print(f"could not check !{mr} with main: {error}")
        return 2
    print(f"!{mr} with main {base[:8]}: " + ("; ".join(clashes) or "fine together"))
    return 1 if clashes else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
