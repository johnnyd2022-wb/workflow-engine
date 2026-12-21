"""scripts/test_secrets.py drop-previous fails closed (Codex review of !873).

Step 6 of the key change removes the *_PREVIOUS_TEST CI variables, so the next deploy stops passing the
retired keys to the app. It used to ignore glab's exit codes and always say "Removed": on expired GitLab
credentials the retired keys stayed accepted while the founder was told they were gone.
"""

from __future__ import annotations

import importlib.util
import json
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
    """Fake glab: ``answers`` maps ("delete", name) or ("get", name) to (returncode, stdout, stderr).

    "get" is the API read of one variable (``glab api projects/:id/variables/<name>``)."""
    calls = []

    def run(argv, **_kwargs):
        if argv[:3] == ["glab", "variable", "delete"]:
            key = ("delete", argv[3])
        else:
            assert argv[:2] == ["glab", "api"] and argv[2].startswith("projects/:id/variables/"), argv
            key = ("get", argv[2].rsplit("/", 1)[1])
        calls.append(key)
        code, out, err = answers[key]
        return subprocess.CompletedProcess(argv, code, out, err)

    monkeypatch.setattr(script.subprocess, "run", run)
    return calls


VARIABLE_404 = (1, '{"message":"404 Variable Not Found"}', "glab: 404 Variable Not Found (HTTP 404)")
PROJECT_404 = (1, '{"message":"404 Project Not Found"}', "glab: 404 Project Not Found (HTTP 404)")
UNAUTHORIZED = (1, '{"message":"401 Unauthorized"}', "glab: 401 Unauthorized (HTTP 401)")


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
        answers[("get", n)] = VARIABLE_404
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
            ("get", backup): (0, json.dumps({"key": backup, "value": SECRET_VALUE}), ""),  # still there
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
        answers[("get", n)] = UNAUTHORIZED
    _glab(monkeypatch, script, answers)
    assert script.main(["drop-previous"]) == 1
    out = capsys.readouterr().out
    assert "removed" not in out.replace("NOT REMOVED", "")
    assert all(n in out.split("FAILED:", 1)[1] for n in NAMES)


def test_a_failed_project_lookup_is_not_mistaken_for_an_absent_variable(script, monkeypatch, capsys):
    """Wrong project, or none resolved from the checkout: GitLab says the project isn't found, which
    says nothing about the variable (Codex re-check of !873)."""
    answers = {}
    for n in NAMES:
        answers[("delete", n)] = (1, "", "ERROR: 404 Project Not Found")
        answers[("get", n)] = PROJECT_404
    _glab(monkeypatch, script, answers)
    assert script.main(["drop-previous"]) == 1
    out = capsys.readouterr().out
    assert "already absent" not in out
    assert all(n in out.split("FAILED:", 1)[1] for n in NAMES)
