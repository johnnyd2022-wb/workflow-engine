"""stocktake_site_places_001: one write-off place of each kind per site, and a downgrade that never loses one."""

import importlib
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError


def test_one_place_of_each_kind_per_site_and_a_refused_downgrade(db, monkeypatch):
    migration = importlib.import_module("app.core.db.migrations.versions.stocktake_site_places_001")
    schema = "ssp_" + uuid4().hex
    with db.get_bind().connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(
                text("CREATE TABLE stock_locations(org_id uuid NOT NULL, site_id uuid, system_kind varchar(32))")
            )
            connection.execute(
                text(
                    f"CREATE UNIQUE INDEX {migration.OLD} ON stock_locations(org_id, system_kind) "
                    "WHERE system_kind IS NOT NULL"
                )  # fmt: skip
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            def place(org, site):
                with connection.begin_nested():
                    connection.execute(
                        text("INSERT INTO stock_locations VALUES (:org, :site, 'stocktake_loss')"),
                        {"org": org, "site": site},
                    )

            org, no_sites, main, bond = (uuid4() for _ in range(4))
            place(org, main)
            place(no_sites, None)
            migration.upgrade()
            for same in ((org, main), (no_sites, None)):
                with pytest.raises(IntegrityError):
                    place(*same)
            migration.downgrade()  # nothing at a second site yet: the old rule comes back
            with pytest.raises(IntegrityError):
                place(org, bond)
            migration.upgrade()
            place(org, bond)
            with pytest.raises(RuntimeError, match="more than one site"):
                migration.downgrade()
        finally:
            transaction.rollback()
