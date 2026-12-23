"""Uploaded files on the test site outlive a deploy.

Test kept uploads inside the app container, and every deploy replaces that container. On 2026-12-23 both NP3
files recorded for Whistlebird on test were gone. Production already used volumes (scripts/run_prod.sh).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.features.execution.evidence import evidence_storage
from app.features.process_design.process_docs import process_docs_storage
from app.utils.config_loader import config
from tests.test_deploy_test_mcp import APP_REF, MCP_REF, _deploy

ROOT = Path(__file__).resolve().parents[1]


def _folders_the_app_writes_to(monkeypatch) -> set[str]:
    """Where uploads go with no folder configured, as in test.ini, as paths inside the image (/app)."""
    for setting in ("evidence_storage_root", "process_docs_storage_root"):
        monkeypatch.setattr(type(config), setting, "")
    folders = (evidence_storage.get_storage_root(), process_docs_storage.get_storage_root())
    return {f"/app/{Path(folder).resolve().relative_to(ROOT)}" for folder in folders}


def _volumes(text: str) -> dict[str, str]:
    return {path: name for name, path in re.findall(r"-v ([\w-]+):(\S+)", text)}


def test_a_deploy_keeps_the_folders_uploads_are_saved_in(tmp_path, monkeypatch):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF)
    assert out.returncode == 0, out.stdout + out.stderr
    app_run = next(line for line in log if line.startswith("docker run -d --name workflow-engine-test "))
    volumes = _volumes(app_run)
    assert set(volumes) == _folders_the_app_writes_to(monkeypatch)
    assert all(name.startswith("workflow-engine-test-") for name in volumes.values()), "never production's"


@pytest.mark.parametrize("folder", ["evidence", "process_docs"])
def test_test_ini_leaves_the_folder_to_the_default(folder):
    """A folder set here would move uploads off the volumes above."""
    text = (ROOT / "app/config/test.ini").read_text()
    section = re.search(rf"^\[{folder}\]\n(.*?)(?=^\[|\Z)", text, re.S | re.M)
    assert section is None or re.search(r"^storage_root *= *\S", section[1], re.M) is None


def test_the_manual_deploy_uses_the_same_volumes():
    assert _volumes((ROOT / "scripts/run_test.sh").read_text()) == _volumes(
        (ROOT / "scripts/deploy_test_simple.sh").read_text()
    )
