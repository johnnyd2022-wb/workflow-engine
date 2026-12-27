"""Someone limited to some sites takes the same stocktake locks as everyone else (AUDIT-COUNT-ONCE)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db.models.stocktake import StocktakeLine
from app.features.inventory import stocktake
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_custom_roles import org  # noqa: F401
from tests.test_staff_site_stock import _staff, switched_on, two_sites  # noqa: F401
from tests.test_staff_site_stocktakes import API, _count, _line, _resolve, counts  # noqa: F401


@pytest.mark.parametrize("action", ["resolve", "complete"])
def test_their_request_waits_for_a_recount_still_being_saved(counts, db, flask_app, switched_on, action):
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    line = _line(staff, counts.here, counts.mine)
    counted = {ln["id"]: ln["expected"] for ln in staff.get(f"{API}/{counts.here}").get_json()["lines"]}
    if action == "resolve":
        counted[line] = str(float(counted[line]) - 3)
    for each, quantity in counted.items():
        assert _count(staff, counts.here, each, quantity).status_code == 200
    whole = str(float(counted[line]) + (3 if action == "resolve" else -3))
    send = {
        "resolve": lambda: _resolve(staff, counts.here, line, "broken"),
        "complete": lambda: staff.post(f"{API}/{counts.here}/complete"),
    }[action]
    with Session(db.bind) as first, ThreadPoolExecutor(1) as pool:
        stocktake.record_count(first, first.get(StocktakeLine, UUID(line)), whole)
        future = pool.submit(send)
        waiting = text(
            "SELECT count(*) FROM pg_locks WHERE NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid))"
        )
        deadline = monotonic() + 10
        while not first.scalar(waiting) and not future.done() and monotonic() < deadline:
            sleep(0.02)
        assert not future.done(), "the request didn't wait"
        first.commit()
        answer = future.result(timeout=10)
    # The recount decides: nothing is missing any more, or something now is.
    assert answer.status_code == (400 if action == "resolve" else 409), answer.get_json()
