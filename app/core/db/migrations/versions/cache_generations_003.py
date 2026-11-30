"""be-cache: generation triggers on the Sales overview's other tables (cache audit 2026-11, item 3).

``sales_overview_analytics`` also reads Xero invoice lines, product mappings, Xero contacts and the sales
traceability settings. Their writers are the Xero sync, mapping and contact edits, the settings page and
seed/maintenance scripts (all listed by scripts/cache_graph.py); the deferred row trigger from
cache_generations_001 covers every one of them at commit, including raw SQL and COPY. Reversible and
additive. Both directions rotate ``cache_meta.incarnation``, so no key survives a partial downgrade and
re-upgrade.
"""

from alembic import op

revision = "cache_generations_003"
down_revision = "cache_generations_002"
branch_labels = None
depends_on = None

# scripts/cache_graph.py reads this name.
CACHE_GENERATION_TABLES_ADDED = (
    "xero_invoice_line_items",
    "product_mappings",
    "xero_contacts",
    "crm_sales_traceability_config",
)

# Review M2 of MR !782: while this migration's triggers are absent, writes to its tables bump nothing, so a
# token from before a downgrade would equal the token after the re-upgrade and serve a value cached before
# the downgrade. A new incarnation on every crossing of this revision (either way) retires every key.
_ROTATE_INCARNATION = "UPDATE cache_meta SET incarnation = gen_random_uuid() WHERE id = 1"


def _create_sql(tables) -> str:
    return "\n".join(
        f"""
        CREATE CONSTRAINT TRIGGER cache_gen AFTER INSERT OR UPDATE OR DELETE ON {table}
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION cache_generation_bump_row();
        CREATE TRIGGER cache_gen_trunc AFTER TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION cache_generation_bump_all();
        """
        for table in tables
    )


def _drop_sql(tables) -> str:
    return "\n".join(
        f"DROP TRIGGER IF EXISTS cache_gen ON {table}; DROP TRIGGER IF EXISTS cache_gen_trunc ON {table};"
        for table in tables
    )


def upgrade():
    op.execute(_create_sql(CACHE_GENERATION_TABLES_ADDED))
    op.execute(_ROTATE_INCARNATION)


def downgrade():
    op.execute(_drop_sql(CACHE_GENERATION_TABLES_ADDED))
    op.execute(_ROTATE_INCARNATION)
