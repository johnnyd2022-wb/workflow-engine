"""stocktake_sites_001: past counts stay counts of the whole business, and a site count is never downgraded away."""

import importlib
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError


def test_a_stocktake_can_name_only_its_own_organisations_site(db, monkeypatch):
    migration = importlib.import_module("app.core.db.migrations.versions.stocktake_sites_001")
    schema = "sts_" + uuid4().hex
    org, other, site = uuid4(), uuid4(), uuid4()
    with db.get_bind().connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(text("CREATE TABLE sites(org_id uuid, id uuid, UNIQUE(org_id, id))"))
            connection.execute(text("CREATE TABLE stocktakes(org_id uuid NOT NULL)"))
            connection.execute(text("CREATE TABLE stocktake_resolutions(org_id uuid)"))
            connection.execute(text("INSERT INTO stocktake_resolutions VALUES (:org)"), {"org": org})
            connection.execute(text("INSERT INTO sites VALUES (:org, :site)"), {"org": org, "site": site})
            connection.execute(text("INSERT INTO stocktakes VALUES (:org)"), {"org": org})
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            def count(org_id):
                with connection.begin_nested():
                    connection.execute(
                        text("INSERT INTO stocktakes(org_id, site_id) VALUES (:org, :site)"),
                        {"org": org_id, "site": site},
                    )

            migration.upgrade()
            assert connection.execute(text("SELECT site_id FROM stocktakes")).all() == [(None,)]
            assert connection.execute(text("SELECT stock_records FROM stocktake_resolutions")).all() == [(None,)]
            with pytest.raises(IntegrityError):
                count(other)
            migration.downgrade()  # nothing counted by site yet
            migration.upgrade()
            count(org)
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(text("DELETE FROM sites"))
            with pytest.raises(RuntimeError, match="single site"):
                migration.downgrade()
        finally:
            transaction.rollback()
