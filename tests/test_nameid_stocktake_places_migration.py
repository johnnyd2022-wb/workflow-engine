"""NAMEID-STOCKTAKE-PLACES migration: marks only the places the stocktake unambiguously made, and reverses."""

import importlib
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

LOSS, REMOVED = "Unaccounted loss", "Removed without a sale record"


def test_backfill_marks_only_unambiguous_system_places_and_round_trips(db, monkeypatch):
    schema_rev = importlib.import_module("app.core.db.migrations.versions.nameid_stocktake_places_001")
    backfill = importlib.import_module("app.core.db.migrations.versions.nameid_stocktake_places_002")
    schema = "nsp_" + uuid4().hex
    with db.get_bind().connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}", public'))
            connection.execute(
                text(
                    "CREATE TABLE stock_locations(id uuid PRIMARY KEY, org_id uuid NOT NULL, name text NOT NULL,"
                    " inside_licensed_area boolean NOT NULL DEFAULT false)"
                )
            )
            connection.execute(
                text(
                    "CREATE TABLE stocktake_resolutions(id uuid PRIMARY KEY, org_id uuid NOT NULL,"
                    " location_id uuid, reason text NOT NULL)"
                )
            )
            connection.execute(
                text("CREATE TABLE stock_transfers(org_id uuid NOT NULL, from_item_id uuid, to_item_id uuid)")
            )
            connection.execute(
                text("CREATE TABLE audit_logs(org_id uuid NOT NULL, entity_id uuid, entity text, action text)")
            )
            connection.execute(text("CREATE TABLE customs_coverage(org_id uuid NOT NULL, location_id uuid)"))
            places = {}

            def place(key, org, name, inside=False, reasons=()):
                places[key] = uuid4()
                connection.execute(
                    text("INSERT INTO stock_locations VALUES (:id, :org, :name, :inside)"),
                    {"id": places[key], "org": org, "name": name, "inside": inside},
                )
                for reason in reasons:
                    connection.execute(
                        text("INSERT INTO stocktake_resolutions VALUES (:id, :org, :loc, :reason)"),
                        {"id": uuid4(), "org": org, "loc": places[key], "reason": reason},
                    )

            a, b, c, d, e = (uuid4() for _ in range(5))
            place("a_loss", a, LOSS, reasons=["unexplained_loss", "unexplained_loss"])  # the stocktake's
            place("a_removed", a, REMOVED, reasons=["removed_unrecorded"])  # the stocktake's
            place("a_car", a, "Sam's car", reasons=["found_elsewhere"])
            place("b_inside", b, LOSS, inside=True, reasons=["unexplained_loss"])  # inside: a person's
            place("c_mixed", c, LOSS, reasons=["unexplained_loss", "found_elsewhere"])  # picked by a person too
            place("d_one", d, LOSS, reasons=["unexplained_loss"])  # two candidates: neither
            place("d_two", d, LOSS, reasons=["unexplained_loss"])
            place("e_unused", e, LOSS)  # never written to by a stocktake
            place("e_wrong", e, REMOVED, reasons=["unexplained_loss"])  # the other kind's reason
            manual, covered = uuid4(), uuid4()
            place("manual", manual, LOSS, reasons=["unexplained_loss"])
            place("covered", covered, REMOVED, reasons=["removed_unrecorded"])
            connection.execute(
                text("INSERT INTO audit_logs VALUES (:org, :loc, 'stock_location', 'create')"),
                [{"org": manual, "loc": places["manual"]}, {"org": manual, "loc": places["a_loss"]}],
            )
            connection.execute(
                text("INSERT INTO customs_coverage VALUES (:org, :loc)"),
                [{"org": covered, "loc": places["covered"]}, {"org": covered, "loc": places["a_removed"]}],
            )

            ops = Operations(MigrationContext.configure(connection))
            monkeypatch.setattr(schema_rev, "op", ops)
            monkeypatch.setattr(backfill, "op", ops)
            schema_rev.upgrade()
            backfill.upgrade()
            backfill.upgrade()  # idempotent: a second run changes nothing

            def kinds():
                rows = connection.execute(text("SELECT id, system_kind FROM stock_locations")).all()
                by_id = dict(rows)
                return {key: by_id[pid] for key, pid in places.items()}

            assert kinds() == {
                "a_loss": "stocktake_loss",
                "a_removed": "stocktake_removed",
                "a_car": None,
                "b_inside": None,
                "c_mixed": None,
                "d_one": None,
                "d_two": None,
                "e_unused": None,
                "e_wrong": None,
                "manual": None,
                "covered": None,
            }
            # One place of each kind per organisation, and never inside the licensed area.
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    text("UPDATE stock_locations SET system_kind = 'stocktake_loss' WHERE id = :id"),
                    {"id": places["a_car"]},
                )
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    text("UPDATE stock_locations SET system_kind = 'stocktake_loss' WHERE id = :id"),
                    {"id": places["b_inside"]},
                )
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    text("UPDATE stock_locations SET system_kind = 'something_else' WHERE id = :id"),
                    {"id": places["e_unused"]},
                )
            # Another organisation may have its own.
            connection.execute(
                text("UPDATE stock_locations SET system_kind = 'stocktake_loss' WHERE id = :id"),
                {"id": places["e_unused"]},
            )

            # The backfill's downgrade clears exactly the rows it marked, not one set since.
            backfill.downgrade()
            after = kinds()
            assert after["a_loss"] is None and after["a_removed"] is None
            assert after["e_unused"] == "stocktake_loss"

            schema_rev.downgrade()
            columns = connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_schema = :schema AND table_name = 'stock_locations'"
                ),
                {"schema": schema},
            ).scalars()
            assert "system_kind" not in set(columns)
            assert connection.execute(text("SELECT COUNT(*) FROM stock_locations")).scalar() == len(places)

            schema_rev.upgrade()  # up again: the same answer
            backfill.upgrade()
            assert kinds()["a_loss"] == "stocktake_loss" and kinds()["e_unused"] is None
        finally:
            transaction.rollback()
