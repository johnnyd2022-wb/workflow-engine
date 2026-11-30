"""Generation tokens for be-cache (wb PERF-CACHE): one counter per org, bumped at commit.

Every committed write to a table a cached result reads bumps that org's generation, in the writer's own
transaction, **at commit time**: a row-level constraint trigger ``DEFERRABLE INITIALLY DEFERRED`` runs once
per transaction per org (a transaction-local flag skips the rest). So:

- no lock is taken while the writer works: two writers of different rows in one org never deadlock on the
  counter (review B1 of MR !779). The counter row is locked only while each writer commits;
- the counter is bumped under that row lock, so per org its values grow in commit order and the
  ``max`` a reader takes reflects every commit before it (review B2);
- one row per org, not per table: per-table rows bumped at commit could still deadlock between two
  transactions touching two tables in opposite orders. The price is coarser invalidation (any covered
  write invalidates all of the org's trigger-based caches), cheap because covered writes are rare;
- ``cache_meta.incarnation`` is a fresh random id per install, part of every token, so a downgrade and
  upgrade can never revive keys from an earlier install (review M3).

``TRUNCATE`` cannot have a row trigger: a statement trigger bumps the nil-org row every token includes.

Triggers, not ORM hooks: they also see bulk ``update()``/``delete()``, raw SQL, ``COPY``, scripts, cascades
and writers outside Python. Spec: .agents/specs/be-cache.md. Adding a table: a new migration that runs
``generation_triggers_sql`` for it and lists it in ``CACHE_GENERATION_TABLES_ADDED`` (scripts/cache_graph.py
reads that name; tests/test_be_cache.py checks the catalogue).

Reversible and additive: no existing table or row changes.
"""

from alembic import op

revision = "cache_generations_001"
down_revision = "product_image_version_001"
branch_labels = None
depends_on = None

# Tables whose writes invalidate a cached result. scripts/cache_graph.py reads this name.
CACHE_GENERATION_TABLES_ADDED = ("xero_invoices", "xero_credit_notes", "costing_settings")

NIL_ORG = "00000000-0000-0000-0000-000000000000"

_SCHEMA = """
CREATE SEQUENCE cache_generation_seq AS bigint;
CREATE TABLE cache_meta (
    id smallint PRIMARY KEY CHECK (id = 1),
    incarnation uuid NOT NULL
);
INSERT INTO cache_meta (id, incarnation) VALUES (1, gen_random_uuid());
CREATE TABLE cache_generations (
    org_id uuid PRIMARY KEY,
    generation bigint NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE cache_generations IS
    'be-cache generation per org, bumped at commit by triggers on cached dependency tables. Disposable: '
    'losing a row only makes the next read miss. Spec .agents/specs/be-cache.md';
"""

_FUNCTIONS = f"""
CREATE OR REPLACE FUNCTION cache_generation_bump_row() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    touched uuid;
    flag text;
BEGIN
    FOR touched IN
        SELECT DISTINCT v.o FROM (VALUES
            (CASE WHEN TG_OP <> 'INSERT' THEN OLD.org_id END),
            (CASE WHEN TG_OP <> 'DELETE' THEN NEW.org_id END)
        ) AS v(o) WHERE v.o IS NOT NULL
    LOOP
        flag := 'be_cache.bumped_' || replace(touched::text, '-', '');
        IF current_setting(flag, true) IS DISTINCT FROM '1'
           -- An org deleted in this transaction (a purge) has nothing left to invalidate: don't leave an
           -- orphan counter behind it.
           AND EXISTS (SELECT 1 FROM organisations WHERE id = touched) THEN
            -- nextval under the row lock (the UPDATE arm): values grow in commit order per org.
            INSERT INTO cache_generations (org_id, generation) VALUES (touched, nextval('cache_generation_seq'))
            ON CONFLICT (org_id) DO UPDATE SET generation = nextval('cache_generation_seq'), changed_at = now();
            PERFORM set_config(flag, '1', true);
        END IF;
    END LOOP;
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION cache_generation_bump_all() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO cache_generations (org_id, generation) VALUES ('{NIL_ORG}', nextval('cache_generation_seq'))
    ON CONFLICT (org_id) DO UPDATE SET generation = nextval('cache_generation_seq'), changed_at = now();
    RETURN NULL;
END $$;
"""


def generation_triggers_sql(tables) -> str:
    """A deferred row trigger (insert/update/delete, run at commit) and a TRUNCATE trigger per table."""
    return "\n".join(
        f"""
        CREATE CONSTRAINT TRIGGER cache_gen AFTER INSERT OR UPDATE OR DELETE ON {table}
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION cache_generation_bump_row();
        CREATE TRIGGER cache_gen_trunc AFTER TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION cache_generation_bump_all();
        """
        for table in tables
    )


def drop_generation_triggers_sql(tables) -> str:
    return "\n".join(
        f"DROP TRIGGER IF EXISTS cache_gen ON {table}; DROP TRIGGER IF EXISTS cache_gen_trunc ON {table};"
        for table in tables
    )


def upgrade():
    op.execute(_SCHEMA)
    op.execute(_FUNCTIONS)
    op.execute(generation_triggers_sql(CACHE_GENERATION_TABLES_ADDED))


def downgrade():
    op.execute(drop_generation_triggers_sql(CACHE_GENERATION_TABLES_ADDED))
    op.execute("DROP FUNCTION IF EXISTS cache_generation_bump_row(), cache_generation_bump_all()")
    op.execute("DROP TABLE IF EXISTS cache_generations")
    op.execute("DROP TABLE IF EXISTS cache_meta")
    op.execute("DROP SEQUENCE IF EXISTS cache_generation_seq")
