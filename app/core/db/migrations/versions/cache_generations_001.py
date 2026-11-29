"""Generation tokens for be-cache (wb PERF-CACHE): a table, a sequence and statement-level triggers.

Every write statement on a table a cached result reads bumps that org's generation for the table, in
the writer's own transaction. The cache keys values by the generation it read first, so a committed
write makes the next read miss and a rolled-back write changes nothing. Triggers, not ORM hooks: they
also see bulk ``update()``/``delete()``, raw SQL, scripts, cascades and writers outside Python.

Spec: .agents/specs/be-cache.md ("Invalidation design"). Adding a table to a cache's dependencies means a
new migration that installs these triggers on it (``generation_triggers_sql``) and lists it in
``CACHE_GENERATION_TABLES_ADDED``; scripts/cache_graph.py reads those tuples to know which tables are
covered.

Reversible and additive: no existing table or row changes. Downgrade drops the triggers, the functions,
the table and the sequence; the cache then computes every read (and must be off: the app's generation
read fails closed to the uncached path).
"""

from alembic import op

revision = "cache_generations_001"
down_revision = "product_image_version_001"
branch_labels = None
depends_on = None

# Tables whose writes invalidate a cached result. scripts/cache_graph.py reads this name.
CACHE_GENERATION_TABLES_ADDED = ("xero_invoices", "xero_credit_notes", "costing_settings")

NIL_ORG = "00000000-0000-0000-0000-000000000000"

_FUNCTIONS = f"""
CREATE OR REPLACE FUNCTION cache_generation_bump_new() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO cache_generations (org_id, table_name, generation)
    SELECT t.org_id, TG_TABLE_NAME, nextval('cache_generation_seq')
    FROM (SELECT DISTINCT org_id FROM new_rows WHERE org_id IS NOT NULL) t
    ON CONFLICT (org_id, table_name) DO UPDATE SET generation = EXCLUDED.generation, changed_at = now();
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION cache_generation_bump_old() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO cache_generations (org_id, table_name, generation)
    SELECT t.org_id, TG_TABLE_NAME, nextval('cache_generation_seq')
    FROM (SELECT DISTINCT org_id FROM old_rows WHERE org_id IS NOT NULL) t
    ON CONFLICT (org_id, table_name) DO UPDATE SET generation = EXCLUDED.generation, changed_at = now();
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION cache_generation_bump_both() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO cache_generations (org_id, table_name, generation)
    SELECT t.org_id, TG_TABLE_NAME, nextval('cache_generation_seq')
    FROM (SELECT org_id FROM old_rows UNION SELECT org_id FROM new_rows) t WHERE t.org_id IS NOT NULL
    ON CONFLICT (org_id, table_name) DO UPDATE SET generation = EXCLUDED.generation, changed_at = now();
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION cache_generation_bump_all() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO cache_generations (org_id, table_name, generation)
    VALUES ('{NIL_ORG}', TG_TABLE_NAME, nextval('cache_generation_seq'))
    ON CONFLICT (org_id, table_name) DO UPDATE SET generation = EXCLUDED.generation, changed_at = now();
    RETURN NULL;
END $$;
"""


def generation_triggers_sql(tables) -> str:
    """Four statement-level triggers per table (Postgres allows one event per trigger with transition tables)."""
    return "\n".join(
        f"""
        CREATE TRIGGER cache_gen_ins AFTER INSERT ON {table}
            REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION cache_generation_bump_new();
        CREATE TRIGGER cache_gen_upd AFTER UPDATE ON {table}
            REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT
            EXECUTE FUNCTION cache_generation_bump_both();
        CREATE TRIGGER cache_gen_del AFTER DELETE ON {table}
            REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION cache_generation_bump_old();
        CREATE TRIGGER cache_gen_trunc AFTER TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION cache_generation_bump_all();
        """
        for table in tables
    )


def drop_generation_triggers_sql(tables) -> str:
    return "\n".join(
        f"DROP TRIGGER IF EXISTS {name} ON {table};"
        for table in tables
        for name in ("cache_gen_ins", "cache_gen_upd", "cache_gen_del", "cache_gen_trunc")
    )


def upgrade():
    # Start above anything a previous install could have handed out, so a downgrade then upgrade never
    # reuses a generation that a value still in Valkey was keyed by.
    op.execute(
        "DO $$ BEGIN EXECUTE format('CREATE SEQUENCE cache_generation_seq AS bigint START WITH %s', "
        "(extract(epoch FROM clock_timestamp()) * 1000)::bigint); END $$"
    )
    op.execute(
        """
        CREATE TABLE cache_generations (
            org_id uuid NOT NULL,
            table_name varchar(63) NOT NULL,
            generation bigint NOT NULL,
            changed_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (org_id, table_name)
        )
        """
    )
    op.execute(
        "COMMENT ON TABLE cache_generations IS "
        "'be-cache generation tokens, bumped by triggers on cached dependency tables. Disposable: losing a "
        "row only makes the next read miss. Spec .agents/specs/be-cache.md'"
    )
    op.execute(_FUNCTIONS)
    op.execute(generation_triggers_sql(CACHE_GENERATION_TABLES_ADDED))


def downgrade():
    op.execute(drop_generation_triggers_sql(CACHE_GENERATION_TABLES_ADDED))
    op.execute(
        "DROP FUNCTION IF EXISTS cache_generation_bump_new(), cache_generation_bump_old(), "
        "cache_generation_bump_both(), cache_generation_bump_all()"
    )
    op.execute("DROP TABLE IF EXISTS cache_generations")
    op.execute("DROP SEQUENCE IF EXISTS cache_generation_seq")
