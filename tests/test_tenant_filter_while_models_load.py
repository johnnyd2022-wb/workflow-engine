"""The tenant check must work while another request is importing a model for the first time.

SQLAlchemy registers a class before it maps it. A request that listed the registry's mappers in between got
UnmappedClassError, so an ordinary page answered 500 (passkeys_e2e on !945, 2026-12-23)."""

import gc

from sqlalchemy import Column, Integer, select
from sqlalchemy.orm import declarative_base, declared_attr

from app.core.db import tenant_filter
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped


def test_a_model_that_is_still_loading_does_not_break_the_check(monkeypatch):
    seen = []
    loading = declarative_base()
    monkeypatch.setattr(tenant_filter, "Base", loading, raising=False)  # the registry the first version listed

    class StillLoading(loading, TenantScoped):
        __tablename__ = "still_loading"
        id = Column(Integer, primary_key=True)

        @declared_attr.directive
        @classmethod
        def __table_args__(cls):  # runs once the class is registered, before it is mapped
            seen.append(tenant_filter._tenant_tables(select(InventoryItem.__table__)))
            return ()

    try:
        assert seen == [["inventory_items"]]
        assert tenant_filter._tenant_tables(select(StillLoading)) == ["still_loading"]
    finally:
        loading.registry.dispose()
        del StillLoading
        gc.collect()


def test_every_tenants_table_is_known():
    owned = {m.local_table for m in Base.registry.mappers if issubclass(m.class_, TenantScoped)}
    assert len(owned) > 50
    for table in owned:
        assert tenant_filter._tenant_tables(select(table)) == [table.name]
