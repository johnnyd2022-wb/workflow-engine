"""main_watch says something once when main goes red, repeats while it stays red, and once when it recovers."""

from scripts import main_watch as watch

RED = {"id": 1, "status": "failed", "web_url": "https://x/1"}
GREEN = {"id": 2, "status": "success", "web_url": "https://x/2"}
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
