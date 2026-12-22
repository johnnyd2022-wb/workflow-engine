"""main_watch says something once when main goes red, repeats while it stays red, and once when it recovers."""

import pytest

from scripts import main_watch as watch

RED = {"id": 1, "status": "failed", "web_url": "https://x/1"}
GREEN = {"id": 7, "status": "success", "web_url": "https://x/2"}
HOUR = 3600


def test_a_red_spell_is_told_once_repeated_while_red_and_closed():
    state, first = watch.decide({}, RED, ["unit_tests"], 1000 * HOUR)
    assert "Main is red: unit_tests failed" in first
    state, quiet = watch.decide(state, RED, ["unit_tests"], 1001 * HOUR)
    assert quiet is None
    # Another failing pipeline is the same spell.
    state, again = watch.decide(state, RED | {"id": 3}, ["ruff"], 1005 * HOUR)
    assert "red for 5 hours: ruff failed" in again
    state, over = watch.decide(state, GREEN, [], 1006 * HOUR)
    assert over == "Main is green again."
    assert watch.decide(state, GREEN, [], 1007 * HOUR) == ({}, None)


def test_retrying_a_red_pipeline_is_not_a_recovery():
    state, _ = watch.decide({}, GREEN | {"id": 5, "status": "failed"}, ["ruff"], 1000 * HOUR)
    older_pass = GREEN | {"id": 4}
    assert watch.decide(state, older_pass, [], 1001 * HOUR) == (state, None)
    assert watch.decide(state, GREEN | {"id": 5}, [], 1002 * HOUR) == ({}, "Main is green again.")


def test_a_red_main_is_told_even_when_the_board_is_down(monkeypatch, tmp_path):
    monkeypatch.setattr(watch, "STATE", tmp_path / "s.json")
    monkeypatch.setattr(watch, "newest_finished", lambda: RED)
    jobs = [{"id": 9, "name": "uv_audit", "allow_failure": True}, {"id": 8, "name": "ruff", "allow_failure": False}]
    monkeypatch.setattr(watch, "failed_jobs", lambda _id: jobs)
    monkeypatch.setattr(watch, "glab", lambda *_, **__: "UNFIXED  pillow: GHSA-1  (no fixed version yet)\n")
    sent = []
    monkeypatch.setattr(watch, "notify", sent.append)

    def down(*_):
        raise OSError("board is down")

    monkeypatch.setattr(watch, "file_advisory", down)
    for _ in range(3):
        with pytest.raises(OSError, match="board is down"):
            watch.main([])
    assert len(sent) == 1
    filed = []
    monkeypatch.setattr(watch, "file_advisory", lambda *found: filed.append(found))
    watch.main([])
    assert filed == [("pillow", "GHSA-1")] and len(sent) == 1


def test_only_advisories_without_a_fix_are_filed():
    trace = "NEW      jwt: GHSA-2\nUNFIXED  pillow: GHSA-rr9w  (no fixed version yet)\nUNFIXED  x'; drop: GHSA-3\n"
    assert watch.unfixed_advisories(trace) == [("pillow", "GHSA-rr9w")]


def test_a_failed_notification_is_retried(monkeypatch, tmp_path):
    monkeypatch.setattr(watch, "STATE", tmp_path / "s.json")
    monkeypatch.setattr(watch, "newest_finished", lambda: RED)
    monkeypatch.setattr(watch, "failed_jobs", lambda _id: [{"id": 9, "name": "ruff", "allow_failure": False}])
    sent = []

    def fail(message):
        sent.append(message)
        raise OSError("no session")

    monkeypatch.setattr(watch, "notify", fail)
    for _ in range(2):
        try:
            watch.main([])
        except OSError:
            pass
    assert len(sent) == 2 and not watch.STATE.exists()
    monkeypatch.setattr(watch, "notify", sent.append)
    watch.main([])
    watch.main([])
    assert len(sent) == 3
