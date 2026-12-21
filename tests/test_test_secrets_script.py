"""scripts/test_secrets.py drop-previous fails closed (Codex review of !873).

Step 6 of the key change removes the *_PREVIOUS_TEST CI variables, so the next deploy stops passing the
retired keys to the app. It used to ignore glab's exit codes and always say "Removed": on expired GitLab
credentials the retired keys stayed accepted while the founder was told they were gone.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NAMES = ("XERO_TOKEN_ENCRYPTION_KEY_PREVIOUS_TEST", "BACKUP_CODE_ENCRYPTION_KEY_PREVIOUS_TEST")
SECRET_VALUE = "retired-key-value-that-must-never-print"


@pytest.fixture
def script():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        spec = importlib.util.spec_from_file_location("test_secrets_script", ROOT / "scripts" / "test_secrets.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def _glab(monkeypatch, script, answers):
    """Fake glab: ``answers`` maps (verb, name) to (returncode, stdout, stderr); records each call."""
    calls = []

    def run(argv, **_kwargs):
        assert argv[:2] == ["glab", "variable"], argv
        verb, name = argv[2], argv[3]
        calls.append((verb, name))
        code, out, err = answers[(verb, name)]
        return subprocess.CompletedProcess(argv, code, out, err)

    monkeypatch.setattr(script.subprocess, "run", run)
    return calls


def test_both_deleted_reports_success(script, monkeypatch, capsys):
    calls = _glab(monkeypatch, script, {("delete", n): (0, "", "") for n in NAMES})
    assert script.main(["drop-previous"]) == 0
    out = capsys.readouterr().out
    assert all(f"{n}: removed" in out for n in NAMES)
    assert calls == [("delete", n) for n in NAMES]


def test_already_absent_counts_as_removed(script, monkeypatch, capsys):
    answers = {}
    for n in NAMES:
        answers[("delete", n)] = (1, "", "ERROR: 404 Not Found")
        answers[("get", n)] = (1, "", "ERROR: 404 Variable Not Found")
    _glab(monkeypatch, script, answers)
    assert script.main(["drop-previous"]) == 0
    out = capsys.readouterr().out
    assert all(f"{n}: already absent" in out for n in NAMES)


def test_a_rejected_delete_fails_and_names_the_variable_without_its_value(script, monkeypatch, capsys):
    xero, backup = NAMES
    _glab(
        monkeypatch,
        script,
        {
            ("delete", xero): (0, "", ""),
            ("delete", backup): (1, "", "ERROR: 401 Unauthorized"),
            ("get", backup): (0, SECRET_VALUE, ""),  # still there
        },
    )
    assert script.main(["drop-previous"]) == 1
    out = capsys.readouterr().out
    assert f"{xero}: removed" in out
    assert f"{backup}: NOT REMOVED" in out and f"FAILED: {backup}" in out
    assert SECRET_VALUE not in out


def test_expired_credentials_are_not_mistaken_for_an_absent_variable(script, monkeypatch, capsys):
    answers = {}
    for n in NAMES:
        answers[("delete", n)] = (1, "", "ERROR: 401 Unauthorized")
        answers[("get", n)] = (1, "", "ERROR: 401 Unauthorized")
    _glab(monkeypatch, script, answers)
    assert script.main(["drop-previous"]) == 1
    out = capsys.readouterr().out
    assert "removed" not in out.replace("NOT REMOVED", "")
    assert all(n in out.split("FAILED:", 1)[1] for n in NAMES)
