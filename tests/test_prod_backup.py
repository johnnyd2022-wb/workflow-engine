"""The daily production backup covers uploaded files, not only the database (WB ADMIN-DOCS-BACKUP).

The real script runs against a fake Docker whose volumes are folders under tmp_path, and a fake
Google Drive upload. Nothing touches a real container, volume or production.
"""

import hashlib
import os
import re
import shutil
import subprocess
import tarfile
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest
from sqlalchemy import text

from app.admin_site import documents
from app.admin_site.models.admin_org_document import AdminOrgDocument
from app.core.db.models.execution_evidence import ExecutionEvidence
from app.core.db.models.process_step_document import ProcessStepDocument
from app.core.db.models.step import Step
from app.features.compliant import record_files
from app.features.compliant.models.compliance_record import ComplianceRecord
from app.features.execution.evidence import evidence_storage
from app.features.process_design.process_docs import process_docs_storage
from app.utils.config_loader import config
from tests.factories import ExecutionFactory, OrganisationFactory, ProcessFactory

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/prod_backup.sh"
EVIDENCE, PROCESS_DOCS, ADMIN = (
    "workflow-engine-prod-evidence",
    "workflow-engine-prod-process-docs",
    "workflow-engine-admin-documents",
)

# `docker run` executes the script's own commands on this machine, with the container's paths
# mapped to folders. Everything else answers just enough for the database part to succeed.
FAKE_DOCKER = r"""#!/usr/bin/env python3
import os, pathlib, subprocess, sys, tempfile
base = pathlib.Path(os.environ["FAKE_BASE"])
a = sys.argv[1:]
with (base / "calls").open("a") as calls: calls.write(" ".join(a).replace("\n", " ") + "\n")
if a[0] == "inspect":
    print("true" if "Running" in a[2] else "sha256:the-database-image")
elif a[:2] == ["volume", "inspect"]:
    sys.exit(0 if (base / "volumes" / a[2]).is_dir() else 1)
elif a[0] == "exec":
    if "pg_dump" in a: print("a dump")
    elif "org_closures" in a[-1]:
        assert "workflow-engine-restored" in a and "erased" in a[-1]
        if not os.environ.get("FAKE_LOST_OUTPUT"):
            if os.environ.get("FAKE_ERASED"):
                print(os.environ["FAKE_ERASED"])
            print("complete")
    elif "compliance_record_files" in a[-1]:
        assert "workflow-engine-restored" in a, "the list comes from the restored copy, not from live"
        print((base / "listed").read_text(), end="")
    elif "psql" in a: print("rev orgs=1 users=3 audit=9")
    elif "pg_restore" in a: sys.stdin.read()
elif a[0] == "run":
    work = pathlib.Path(tempfile.mkdtemp(dir=base))
    (work / "files").mkdir()
    for flag, value in zip(a, a[1:]):
        if flag != "-v": continue
        source, target, mode = value.split(":")
        assert mode == "ro", value
        (work / target[1:]).symlink_to(base / "volumes" / source)
    at = a.index("-c")
    script = a[at + 1].replace("tar -C /files", "tar -h -C /files").replace("find . ", "find -L . ")
    for path in ("/files", "/copy", "/list"): script = script.replace(path, str(work) + path)
    if os.environ.get("FAKE_DROP") and "-czf" in script:
        script = script.replace("-czf", "--exclude=" + os.environ["FAKE_DROP"] + " -czf")
    sys.exit(subprocess.run(["bash", "-c", script, *a[at + 2:]]).returncode)
"""
FAKE_GAM = '#!/bin/sh\necho "$6" >> "$FAKE_BASE/uploads"\ncase "$6" in *${FAKE_GAM_FAILS:-nothing}*) exit 1;; esac\n'


FILES = {
    "evidence/org/run/photo 1.png": b"org/run/photo 1.png" * 50,
    "process_docs/org/sop.pdf": b"org/sop.pdf" * 50,
    "admin_documents/org/deed.pdf": b"org/deed.pdf" * 50,
}


def listed(**changed):
    """What the database says was uploaded, as psql prints it. Process documents have no checksum."""
    rows = []
    for path, content in FILES.items():
        checksum = "" if path.startswith("process_docs") else hashlib.sha256(content).hexdigest()
        rows.append(f"{path}|{changed.get('size', len(content))}|{changed.get('checksum', checksum)}\n")
    return "".join(rows)


@pytest.fixture
def backup(tmp_path):
    (tmp_path / "bin").mkdir()
    for name, content in (("docker", FAKE_DOCKER), ("gam", FAKE_GAM)):
        (tmp_path / "bin" / name).write_text(content)
        (tmp_path / "bin" / name).chmod(0o755)
    for volume, name in ((EVIDENCE, "org/run/photo 1.png"), (PROCESS_DOCS, "org/sop.pdf"), (ADMIN, "org/deed.pdf")):
        path = tmp_path / "volumes" / volume / name
        path.parent.mkdir(parents=True)
        path.write_bytes(name.encode() * 50)
    (tmp_path / "listed").write_text(listed())
    out = tmp_path / "backups"

    def run(*args, **env):
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            env={
                **os.environ,
                "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
                "FAKE_BASE": str(tmp_path),
                "GAM": str(tmp_path / "bin/gam"),
                "PROD_DB_BACKUP_DIR": str(out),
                **env,
            },
            capture_output=True,
            text=True,
            timeout=60,
        )

    run.base, run.out = tmp_path, out
    return run


def uploads(backup):
    path = backup.base / "uploads"
    return [Path(line).name for line in path.read_text().splitlines()] if path.exists() else []


def test_every_uploaded_file_is_archived_and_sent_to_drive_after_the_database(backup):
    done = backup()
    assert done.returncode == 0, done.stderr
    (archive,) = backup.out.glob("*.tar.gz")
    with tarfile.open(archive) as tar:
        files = {m.name: tar.extractfile(m).read() for m in tar if m.isfile()}
    assert files == {f"./{path}": content for path, content in FILES.items()}
    (dump,) = backup.out.glob("*.dump")
    assert uploads(backup) == [dump.name, archive.name]
    assert "Archive verified: 3 files" in done.stdout
    assert "Pair verified: all 3 files the database lists are in the archive" in done.stdout
    assert dump.name.removesuffix(".dump") == archive.name.removesuffix(".files.tar.gz"), "a pair shares its name"
    assert {p.stat().st_mode & 0o777 for p in (dump, archive)} == {0o600}


def test_production_volumes_are_only_mounted_read_only_and_without_a_network(backup):
    assert backup().returncode == 0
    runs = [line for line in (backup.base / "calls").read_text().splitlines() if line.startswith("run ")]
    assert len(runs) == 2
    for line in runs:
        assert "--network none" in line
        assert all(mount.endswith(":ro") for mount in re.findall(r"-v (\S+)", line))


def test_a_file_missing_from_the_archive_fails_the_backup_and_keeps_the_last_good_one(backup):
    assert backup().returncode == 0
    before = sorted(backup.out.iterdir())
    failed = backup(FAKE_DROP="deed.pdf")
    assert failed.returncode != 0
    assert "deed.pdf" in failed.stderr and "does not match" in failed.stderr
    assert set(before) <= set(backup.out.iterdir())
    assert len(list(backup.out.glob("*.files.tar.gz"))) == 1, "a broken archive must not look like a good one"
    assert len(uploads(backup)) == 3, "the broken archive must not be uploaded; the database still is"


def test_a_missing_volume_is_a_failure_unless_the_admin_site_was_never_started(backup):
    volumes = backup.base / "volumes"
    (volumes / ADMIN).rename(backup.base / "away")
    (backup.base / "listed").write_text("")
    done = backup()
    assert done.returncode == 0, done.stderr
    assert "admin site has not been started" in done.stdout
    (volumes / EVIDENCE).rename(backup.base / "gone")
    failed = backup()
    assert failed.returncode != 0
    assert f"{EVIDENCE} does not exist" in failed.stderr


def test_older_local_copies_go_only_after_both_uploads(backup):
    assert backup().returncode == 0
    old = set(backup.out.iterdir())
    for path in old:
        os.utime(path, (1, 1))
        path.rename(path.with_name(re.sub(r"\d{4}-\d\d-\d\d-\d{6}", "2026-01-01-000000", path.name)))
    old = set(backup.out.iterdir())
    assert backup(FAKE_GAM_FAILS=".files.").returncode != 0
    assert old <= set(backup.out.iterdir())
    assert backup().returncode == 0
    assert not old & set(backup.out.iterdir())


def test_files_the_database_lists_but_production_lost_are_reported_after_everything_is_saved(backup):
    assert backup().returncode == 0
    for path in backup.out.iterdir():
        path.rename(path.with_name(re.sub(r"\d{4}-\d\d-\d\d-\d{6}", "2026-01-01-000000", path.name)))
    (backup.base / "volumes" / EVIDENCE / "org/run/photo 1.png").unlink()
    done = backup()
    assert done.returncode != 0
    assert "PROBLEM: 1 of the 3 files" in done.stdout
    assert "missing: evidence/org/run/photo 1.png" in done.stdout
    assert len(uploads(backup)) == 4
    assert len(list(backup.out.iterdir())) == 4, "yesterday's pair has the lost file, so it is kept"


def test_no_files_at_all_is_not_mistaken_for_a_complete_archive(backup):
    for volume in (EVIDENCE, PROCESS_DOCS, ADMIN):
        shutil.rmtree(backup.base / "volumes" / volume / "org")
    done = backup()
    assert done.returncode != 0
    assert done.stdout.count("missing: ") == 3


@pytest.mark.parametrize("change, count", [({"checksum": "0" * 64}, 3), ({"size": 1}, 3)])
def test_a_file_that_is_not_the_one_uploaded_is_reported(backup, change, count):
    (backup.base / "listed").write_text(listed(**change))
    done = backup()
    assert done.returncode != 0
    assert done.stdout.count("not the file that was uploaded: ") == count


def test_the_list_from_the_database_uses_the_paths_the_app_saves_files_under(db, tmp_path, monkeypatch):
    """The script's own query, on rows and files made by the app's code, finds every file."""
    monkeypatch.setattr(type(config), "evidence_storage_root", str(tmp_path / "evidence"))
    monkeypatch.setattr(type(config), "process_docs_storage_root", str(tmp_path / "process_docs"))
    monkeypatch.setenv("ADMIN_DOCUMENTS_ROOT", str(tmp_path / "admin_documents"))
    org = OrganisationFactory()
    process = ProcessFactory(org_id=org.id)
    execution = ExecutionFactory(org_id=org.id, process_id=process.id)
    step = Step(org_id=org.id, process_id=process.id, step_number=1, position=1000, name="Mash")
    record = ComplianceRecord(
        org_id=org.id, framework_slug="np3", control_id="scope", record_type="attestation", title="Scope"
    )
    db.add_all([step, record])
    db.commit()

    def temp(content):
        path = tmp_path / "upload.tmp"
        path.write_bytes(content)
        return path

    checksum = hashlib.sha256(b"photo").hexdigest()
    record_files.attach_file(db, org.id, record, None, temp(b"np3 file"), "application/pdf", "scope.pdf")
    evidence = {"execution_id": execution.id, "file_name": "p.png", "mime_type": "image/png", "file_size": 5}
    path, name = evidence_storage.prepare_final_path(org.id, execution.id, "image/png")
    evidence_storage.finalize_from_temp(temp(b"photo"), org.id, execution.id, name)
    db.add(ExecutionEvidence(org_id=org.id, storage_path=path, checksum_sha256=checksum, **evidence))
    # Never saved, so production is right not to have it.
    db.add(
        ExecutionEvidence(
            org_id=org.id, storage_path="gone", checksum_sha256=checksum, evidence_status="failed", **evidence
        )
    )
    path, name = process_docs_storage.prepare_final_path(org.id, process.id, step.id, "application/pdf")
    process_docs_storage.finalize_from_temp(temp(b"how to mash"), org.id, process.id, step.id, name)
    sop = {"org_id": org.id, "process_id": process.id, "step_id": step.id, "title": "SOP"}
    db.add(ProcessStepDocument(storage_path=path, file_size=11, **sop))
    db.add(ProcessStepDocument(content_markdown="Written in the app", **sop))
    db.add(ProcessStepDocument(storage_path="removed", deleted_at=datetime.now(UTC), **sop))
    stored, size, sha256 = documents.store(org.id, BytesIO(b"%PDF deed"), "deed.pdf")
    db.add(
        AdminOrgDocument(
            org_id=org.id,
            title="Deed",
            original_filename="deed.pdf",
            stored_name=stored,
            size_bytes=size,
            sha256=sha256,
            uploaded_by="staff",
        )
    )
    db.commit()

    query = re.search(r'sql "\$RESTORED_DB" "(\s+select \'evidence/.*?)"\)"', SCRIPT.read_text(), re.S)[1]
    rows = db.execute(
        text(f"select * from ({query}) f(path, size, sha256) where path like :org"), {"org": f"%{org.id}%"}
    )
    on_disk = {
        str(p.relative_to(tmp_path)): p.read_bytes()
        for folder in ("evidence", "process_docs", "admin_documents")
        for p in (tmp_path / folder).rglob("*")
        if p.is_file()
    }
    assert len(on_disk) == 4
    assert {r.path: r.size for r in rows} == {path: len(content) for path, content in on_disk.items()}


def test_no_upload_sends_nothing(backup):
    done = backup("--no-upload")
    assert done.returncode == 0, done.stderr
    assert uploads(backup) == []
    assert len(list(backup.out.iterdir())) == 2


def test_the_backup_knows_every_volume_production_writes_uploads_to():
    """A new upload volume in a deploy script must be added to the backup too."""
    mounted = set(re.findall(r"-v (workflow-engine-prod-[\w-]+):/data/", (ROOT / "scripts/run_prod.sh").read_text()))
    admin = re.search(r"prod\)\n.*?DOCUMENTS_VOLUME=(\S+)", (ROOT / "scripts/run_admin.sh").read_text(), re.S)
    assert mounted == {EVIDENCE, PROCESS_DOCS} and admin[1] == ADMIN
    backed_up = set(re.findall(r"^\w+_VOLUME=(\S+)", SCRIPT.read_text(), re.M))
    assert backed_up == mounted | {admin[1]}


def test_the_restore_leaves_permissions_out():
    """The admin site's role isn't on a new server, so a restore that names it would stop (ADMIN-DB-ROLE)."""
    restores = [line for line in (ROOT / "scripts/prod_backup.sh").read_text().splitlines() if "pg_restore -U" in line]
    assert restores and all("--no-acl" in line for line in restores)


def test_erased_tenant_excluded_even_while_cleanup_retries(backup):
    erased = "ef65d872-539c-4882-8d14-a715e083c013"
    for volume in (EVIDENCE, PROCESS_DOCS, ADMIN):
        folder = backup.base / "volumes" / volume / erased
        folder.mkdir()
        (folder / "private").write_bytes(b"pending retry")
    done = backup(FAKE_ERASED=erased)
    assert done.returncode == 0, done.stderr
    with tarfile.open(next(backup.out.glob("*.tar.gz"))) as tar:
        assert {m.name for m in tar if m.isfile()} == {f"./{path}" for path in FILES}


def test_lost_erasure_output_stops_before_archiving(backup):
    done = backup(FAKE_LOST_OUTPUT="1")
    assert done.returncode != 0
    assert "erased organisations" in done.stderr
    assert not list(backup.out.glob("*.tar.gz*"))
    assert len(uploads(backup)) == 1
