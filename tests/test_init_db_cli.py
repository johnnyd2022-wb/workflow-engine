"""The CLI should use the same schema and propagate the same failures as deployment."""

import subprocess

import pytest
from click.testing import CliRunner

from app.cli.migrations import init_db


@pytest.mark.parametrize("status", [0, 1])
def test_init_runs_migrations(monkeypatch, status):
    calls = []

    def run(cmd):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, status)

    monkeypatch.setattr(subprocess, "run", run)
    result = CliRunner().invoke(init_db)
    assert calls == [["alembic", "upgrade", "head"]]
    assert result.exit_code == status
