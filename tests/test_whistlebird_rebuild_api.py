"""The one-command rebuild must never run a destructive step it was not cleared to run."""

import contextlib
import json
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import whistlebird_legacy as legacy  # noqa: E402
import whistlebird_migration as wm  # noqa: E402
import whistlebird_np3 as np3  # noqa: E402
import whistlebird_rebuild_api as rebuild_api  # noqa: E402

_REAL_CHECK_REPLAY_PLAN = rebuild_api.check_replay_plan
ORG_ID = uuid.UUID("5c0f3e8e-2a51-4b8e-9d1f-1e2f3a4b5c6d")


class _FakeEngine:
    def connect(self):
        return contextlib.nullcontext(object())

    def dispose(self):
        pass


@pytest.fixture
def steps(monkeypatch, tmp_path):
    """Replace every step with a recorder so no database or server is touched."""
    called: list[str] = []

    def record(name, result=None):
        def _step(*_args, **_kwargs):
            called.append(name)
            return result if result is not None else {}

        return _step

    manifest = tmp_path / "np3.json"
    manifest.write_text(json.dumps({"profile": None, "staff": [], "attestations": [], "logs": []}))
    monkeypatch.setenv("WHISTLEBIRD_ADMIN_PASSWORD", "not-a-real-password")
    monkeypatch.setattr(rebuild_api, "server_reachable", lambda *_a, **_k: None)
    # The real plan check runs the whole replay allocation in memory; it has its own tests below.
    monkeypatch.setattr(rebuild_api, "check_replay_plan", lambda *_a, **_k: [])
    # The org-id interlock reads the target database; it has its own tests below.
    monkeypatch.setattr(rebuild_api, "target_org_problems", lambda *_a, **_k: [])
    monkeypatch.setattr(rebuild_api, "create_engine", lambda _url: _FakeEngine())
    monkeypatch.setattr(wm, "target_org_name", lambda *_a: "Whistlebird Ltd")
    monkeypatch.setattr(np3, "np3_unsnapshotted", lambda *_a, **_k: [])
    monkeypatch.setattr(wm, "ensure_target_org_admin", record("tenant"))
    monkeypatch.setattr(wm, "sync_whistlebird_admin_password", record("password"))
    monkeypatch.setattr(wm, "reset_target_org", record("reset"))
    monkeypatch.setattr(wm, "setup_product_workflows", record("workflows"))
    monkeypatch.setattr(wm, "ensure_compliant_nz_alcohol_setup", record("compliant"))
    monkeypatch.setattr(
        rebuild_api.replay, "ReplayClient", lambda *_a, **_k: type("ReplayClient", (), {"login": record("login")})()
    )
    monkeypatch.setattr(rebuild_api.replay, "run_replay", record("replay"))
    monkeypatch.setattr(rebuild_api.correct, "correct_timestamps", record("timestamps"))
    monkeypatch.setattr(rebuild_api.lot_details, "apply_lot_details", record("lot_details"))
    monkeypatch.setattr(rebuild_api.trace_dates, "apply_trace_dates", record("trace_dates"))
    monkeypatch.setattr(rebuild_api.suppliers, "date_suppliers", record("suppliers_dated"))
    monkeypatch.setattr(rebuild_api.suppliers, "verify_suppliers", record("suppliers_verify"))
    monkeypatch.setattr(wm, "build_import_verification", record("verify"))
    monkeypatch.setattr(wm, "_require_matching_import", record("require"))
    return {"called": called, "manifest": manifest}


def _args(steps, *extra):
    return rebuild_api._arguments(
        [
            "--target-url=postgresql://target",
            f"--np3-manifest={steps['manifest']}",
            f"--org-id={ORG_ID}",
            *extra,
        ]
    )


def test_without_the_confirm_flag_nothing_runs(steps):
    report = rebuild_api.rebuild(_args(steps))

    assert report["dry_run"] is True
    assert steps["called"] == []


def test_confirmed_rebuild_runs_the_documented_path_in_order(steps):
    rebuild_api.rebuild(_args(steps, "--confirm-reset-whistlebird-ltd"))

    assert steps["called"] == [
        "tenant",
        "password",
        "login",
        "reset",
        "workflows",
        "compliant",
        "replay",
        "timestamps",
        "lot_details",
        "trace_dates",
        "suppliers_dated",
        "suppliers_verify",
        "require",
        "verify",
        "require",
    ]


def test_wrong_api_organisation_stops_before_reset(steps, monkeypatch):
    class WrongOrgClient:
        def login(self, _email, _password, org_id, *, expected_org_name):
            assert org_id == ORG_ID
            assert expected_org_name == "Whistlebird Ltd"
            raise rebuild_api.replay.ReplayRejectedError("wrong API organisation")

    monkeypatch.setattr(rebuild_api.replay, "ReplayClient", lambda *_a, **_k: WrongOrgClient())
    with pytest.raises(rebuild_api.replay.ReplayRejectedError, match="wrong API organisation"):
        rebuild_api.rebuild(_args(steps, "--confirm-reset-whistlebird-ltd"))
    assert steps["called"] == ["tenant", "password"]


def test_unsnapshotted_np3_evidence_blocks_the_reset(steps, monkeypatch):
    monkeypatch.setattr(np3, "np3_unsnapshotted", lambda *_a, **_k: ["staff-competency: attestation not in manifest"])

    with pytest.raises(rebuild_api.RebuildRefusedError, match="would delete NP3 evidence"):
        rebuild_api.rebuild(_args(steps, "--confirm-reset-whistlebird-ltd"))

    assert steps["called"] == []


def test_discarding_unsnapshotted_evidence_must_be_explicit(steps, monkeypatch):
    monkeypatch.setattr(np3, "np3_unsnapshotted", lambda *_a, **_k: ["staff-competency: attestation not in manifest"])

    rebuild_api.rebuild(_args(steps, "--confirm-reset-whistlebird-ltd", "--discard-unsnapshotted-np3"))

    assert "reset" in steps["called"]


def test_invalid_manifest_blocks_the_reset(steps):
    steps["manifest"].write_text(json.dumps({"attestations": [{"control_id": "nope"}]}))

    with pytest.raises(rebuild_api.RebuildRefusedError, match="NP3 manifest invalid"):
        rebuild_api.rebuild(_args(steps, "--confirm-reset-whistlebird-ltd"))

    assert steps["called"] == []


def test_unreachable_app_blocks_the_reset(steps, monkeypatch):
    monkeypatch.setattr(rebuild_api, "server_reachable", lambda *_a, **_k: "app not reachable")

    with pytest.raises(rebuild_api.RebuildRefusedError, match="app not reachable"):
        rebuild_api.rebuild(_args(steps, "--confirm-reset-whistlebird-ltd"))

    assert steps["called"] == []


def test_the_org_is_selected_by_id_never_by_name(steps):
    with pytest.raises(SystemExit):
        _args(steps, "--org-name=Whistlebird Ltd")
    with pytest.raises(SystemExit):
        rebuild_api._arguments(["--target-url=postgresql://target", "--org-id=Whistlebird Ltd"])


def test_a_rebuild_refuses_an_org_that_is_no_longer_the_disposable_tenant(steps, monkeypatch):
    """The reset is destructive: an org renamed to go live must stop the rebuild in preflight."""
    monkeypatch.undo()
    monkeypatch.setenv("WHISTLEBIRD_ADMIN_PASSWORD", "not-a-real-password")
    monkeypatch.setattr(rebuild_api, "server_reachable", lambda *_a, **_k: None)
    monkeypatch.setattr(rebuild_api, "check_replay_plan", lambda *_a, **_k: [])

    def np3_lookup(*_a, **_k):
        pytest.fail("a refused target must not reach NP3 preflight")

    monkeypatch.setattr(np3, "np3_unsnapshotted", np3_lookup)
    seen = []

    def interlock(_conn, org_id, action):
        seen.append((org_id, action))
        raise wm.TargetOrgError("organisation is named 'Whistlebird Distillery'")

    monkeypatch.setattr(wm, "require_disposable_org", interlock)
    monkeypatch.setattr(rebuild_api, "create_engine", lambda _url: _FakeEngine())
    with pytest.raises(rebuild_api.RebuildRefusedError, match="Whistlebird Distillery"):
        rebuild_api.rebuild(_args(steps, "--confirm-reset-whistlebird-ltd"))
    assert seen == [(ORG_ID, "Rebuild")]


def test_default_legacy_source_is_the_committed_snapshot_so_no_database_is_needed(steps):
    args = _args(steps)

    assert Path(args.legacy_source) == legacy.DEFAULT_LEGACY_SNAPSHOT
    assert rebuild_api.preflight(args) == []


def test_unusable_legacy_snapshot_blocks_the_reset(steps, tmp_path):
    broken = tmp_path / "legacy.json"
    broken.write_text('{"version": 1, "tables": {}}')

    with pytest.raises(rebuild_api.RebuildRefusedError, match="legacy source unusable"):
        rebuild_api.rebuild(_args(steps, f"--legacy-source={broken}", "--confirm-reset-whistlebird-ltd"))

    assert steps["called"] == [], "a bad source must be found before anything destructive runs"


def test_unreachable_legacy_database_blocks_the_reset(steps, monkeypatch):
    def _refuse(*_a, **_k):
        raise OperationalError("connect", {}, Exception("could not connect"))

    monkeypatch.setattr(legacy, "open_legacy", _refuse)

    with pytest.raises(rebuild_api.RebuildRefusedError, match="legacy source unusable"):
        rebuild_api.rebuild(_args(steps, "--legacy-url=postgresql://nowhere/db", "--confirm-reset-whistlebird-ltd"))

    assert steps["called"] == []


def test_committed_manifests_pass_the_pre_reset_replay_plan_check(steps):
    assert _REAL_CHECK_REPLAY_PLAN(_args(steps)) == []


def test_a_stale_disposals_manifest_blocks_the_reset_before_anything_is_deleted(steps, monkeypatch, tmp_path):
    stale = json.loads(rebuild_api.disposals.DEFAULT_DISPOSALS_MANIFEST.read_text(encoding="utf-8"))
    stale["disposals"][0]["quantity"] = stale["disposals"][0]["quantity"] + 1
    path = tmp_path / "disposals.json"
    path.write_text(json.dumps(stale), encoding="utf-8")
    monkeypatch.setattr(rebuild_api, "check_replay_plan", _REAL_CHECK_REPLAY_PLAN)

    with pytest.raises(rebuild_api.RebuildRefusedError, match="would hold"):
        rebuild_api.rebuild(_args(steps, f"--disposals-manifest={path}", "--confirm-reset-whistlebird-ltd"))

    assert steps["called"] == [], "found in preflight, not after the tenant has been wiped"


@pytest.mark.parametrize("flag", ["--disposals-manifest", "--crm-manifest"])
def test_a_malformed_curated_manifest_blocks_the_reset(steps, monkeypatch, tmp_path, flag):
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(rebuild_api, "check_replay_plan", _REAL_CHECK_REPLAY_PLAN)

    with pytest.raises(rebuild_api.RebuildRefusedError, match="manifest invalid"):
        rebuild_api.rebuild(_args(steps, f"{flag}={path}", "--confirm-reset-whistlebird-ltd"))

    assert steps["called"] == []


def test_resume_preserves_tenant_workflows_and_unsnapshotted_evidence(steps, monkeypatch):
    monkeypatch.setattr(np3, "np3_unsnapshotted", lambda *_a, **_k: ["existing evidence"])
    report = rebuild_api.rebuild(_args(steps, "--resume"))
    assert report["resumed"] is True
    assert steps["called"][:2] == ["login", "replay"]
    for destructive in ("tenant", "password", "reset", "workflows", "compliant"):
        assert destructive not in steps["called"]
    assert "timestamps" in steps["called"]
    assert "verify" in steps["called"]


def test_resume_cannot_be_combined_with_reset_confirmation(steps):
    with pytest.raises(SystemExit) as error:
        _args(steps, "--resume", "--confirm-reset-whistlebird-ltd")
    assert error.value.code == 2


def test_transport_failure_prints_recovery_message_without_traceback(steps, monkeypatch, capsys):
    def fail(*_a, **_k):
        raise rebuild_api.replay.ReplayTransportError("response lost; use --resume")

    monkeypatch.setattr(rebuild_api.replay, "run_replay", fail)
    assert (
        rebuild_api.main(
            [
                "--target-url=postgresql://target",
                f"--np3-manifest={steps['manifest']}",
                f"--org-id={ORG_ID}",
                "--resume",
            ]
        )
        == 1
    )
    assert "use --resume" in capsys.readouterr().err


def test_rebuild_passes_recent_manifest_into_timestamp_correction(steps, monkeypatch):
    calls = []
    monkeypatch.setattr(rebuild_api.correct, "correct_timestamps", lambda *_a, **kw: calls.append(kw) or {})
    args = _args(steps, "--resume")
    rebuild_api.rebuild(args)
    assert calls[0]["recent_batches_manifest_path"] == args.recent_batches_manifest
