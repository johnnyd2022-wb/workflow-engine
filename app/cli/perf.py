"""``workflow perf sweep``: one SQL profiling sweep over pages, their APIs and the DAG engine.

A thin wrapper over ``scripts/sql_sweep.py`` (PERF-SQLPROF-SWEEP, spec ``.agents/specs/sql-sweep.md``), run as a
child process so the sweep's private-DB environment (``PYTEST_XDIST_WORKER``) never leaks into this one. Local
only: it creates and drops ``workflow-engine-test_<worker>`` and writes to the bize_dev metrics store.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import click

REPO_ROOT = Path(__file__).resolve().parents[2]


@click.group()
def perf() -> None:
    """Performance tooling (SQL profiling sweep)."""


@perf.command(context_settings={"ignore_unknown_options": True})
@click.option("--dataset", type=click.Choice(["fixture", "10x"]), default="fixture", show_default=True)
@click.option("--suite", default="pages,api,dag", show_default=True, help="comma list of pages, api, dag")
@click.argument("extra", nargs=-1, type=click.UNPROCESSED)
def sweep(dataset: str, suite: str, extra: tuple[str, ...]) -> None:
    """Private DB, seed, profile, flush to bize_dev, write .agents/reports/perf/sql-sweep-<date>.md.

    Extra options pass through to scripts/sql_sweep.py: --dag-sizes default|full, --routes, --keep-db,
    --no-record, --report-only, --worker, and --pgss (a throwaway postgres:16 with pg_stat_statements; needs
    docker). Ends with the detection report, .agents/reports/perf/sql-detect-<date>.md.
    """
    cmd = [sys.executable, str(REPO_ROOT / "scripts" / "sql_sweep.py"), "--dataset", dataset, "--suite", suite, *extra]
    raise SystemExit(subprocess.call(cmd, cwd=REPO_ROOT))
