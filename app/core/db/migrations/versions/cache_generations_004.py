"""be-cache: generation triggers on Xero credit-note lines (wb DR-A3-CUSTOMER-REVENUE).

``sales_overview_analytics`` now takes credit-note lines off its product rankings and product summary
(ex GST, the X1 rule), so it reads ``xero_credit_note_lines``. Its writers are the Xero credit-note sync
(``XeroCreditNoteRepository.upsert_lines``), the "no return" decision and seed scripts (all listed by
scripts/cache_graph.py); the deferred row trigger from cache_generations_001 covers every one of them at
commit, including raw SQL and COPY. Reversible and additive: triggers only, no data touched. Both
directions rotate ``cache_meta.incarnation``, so no key survives a partial downgrade and re-upgrade.
"""

from alembic import op

revision = "cache_generations_004"
down_revision = "session_generation_001"
branch_labels = None
depends_on = None

# scripts/cache_graph.py reads this name.
CACHE_GENERATION_TABLES_ADDED = ("xero_credit_note_lines",)

# As cache_generations_003 (review M2 of MR !782): retire every key whenever this revision is crossed.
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
