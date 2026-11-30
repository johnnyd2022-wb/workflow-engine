"""be-cache: generation triggers for UPDATE/DELETE/TRUNCATE (not INSERT) on entity_events.

``entity_events`` is the token source for caches over the activity log: its per-org ``seq`` already moves
on every insert (app/core/cache/generations.py, ``SEQUENCE_TOKEN_TABLES``), so inserts, the hot path, pay
nothing. Rows are rewritten only by maintenance scripts (the Whistlebird timestamp replays, found by
scripts/cache_graph.py); those statements now bump the org's generation at commit like any covered table,
through the deferred row trigger from cache_generations_001.

Reversible and additive.
"""

from alembic import op

revision = "cache_generations_002"
down_revision = "cache_generations_001"
branch_labels = None
depends_on = None

# scripts/cache_graph.py reads this name: tables whose UPDATE/DELETE writers are covered by triggers while
# their inserts are covered by a sequence token.
CACHE_GENERATION_UPDATE_DELETE_TABLES_ADDED = ("entity_events",)


def upgrade():
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER cache_gen AFTER UPDATE OR DELETE ON entity_events
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION cache_generation_bump_row();
        CREATE TRIGGER cache_gen_trunc AFTER TRUNCATE ON entity_events
            FOR EACH STATEMENT EXECUTE FUNCTION cache_generation_bump_all();
        """
    )


def downgrade():
    op.execute(
        "DROP TRIGGER IF EXISTS cache_gen ON entity_events; DROP TRIGGER IF EXISTS cache_gen_trunc ON entity_events;"
    )
