"""scripts/forbid_skips.py: the nightly's guard turns any skip into a failed run that names it."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
PASSES = "def test_ok():\n    pass\n"


def _run(tmp_path, source, *args):
    (tmp_path / "test_sample.py").write_text("import pytest\n" + source)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_"))}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "forbid_skips", "-p", "no:cacheprovider", *args, str(tmp_path)],
        cwd=tmp_path,
        env={**env, "PYTHONPATH": str(SCRIPTS)},
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["one process", "xdist"])
@pytest.mark.parametrize(
    "skipping",
    [
        "def test_a():\n    pytest.skip('no server')\n",
        "@pytest.mark.skip(reason='no server')\ndef test_a():\n    pass\n",
        "@pytest.fixture\ndef f():\n    pytest.skip('no server')\ndef test_a(f):\n    pass\n",
        "pytest.skip('no server', allow_module_level=True)\n",
    ],
    ids=["call", "mark", "fixture", "module"],
)
def test_a_skip_fails_the_run_and_is_named(tmp_path, skipping, workers):
    (tmp_path / "test_other.py").write_text(PASSES)
    result = _run(tmp_path, skipping, *workers)
    assert result.returncode == 1, result.stdout + result.stderr
    summary = result.stdout.split("skips are not allowed in this run")[1]
    assert "test_sample.py" in summary and "no server" in summary


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["one process", "xdist"])
def test_passes_and_expected_failures_are_not_skips(tmp_path, workers):
    result = _run(tmp_path, PASSES + "@pytest.mark.xfail\ndef test_known():\n    assert False\n", *workers)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "skips are not allowed" not in result.stdout
