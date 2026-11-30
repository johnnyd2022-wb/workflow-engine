# Migration safety: producer_hub

- Revision: `hub_001` (`app/core/db/migrations/versions/hub_001.py`), down_revision `xero_pending_001`
- Date: 2026-11-28. Grader: claude (migration-safety skill, read-only stage)
- Verdict: **clean**. No blocking findings. Two advisories and one note for the MR description are below.

## What it touches

- Creates 20 new `hub_*` tables, with 49 FKs, 23 named CHECK constraints and their indexes. It does not alter any existing table's schema.
- Data step (`hub_001.py:458-466`): adds `hub.access`, `hub.publish` and `hub.manage` to `org_roles.permissions` (JSONB, NOT NULL) where the role lacks them and `base_role <> 'auditor'`. `base_role` is NOT NULL (`app/core/db/models/org_role.py:26`), so the `<>` never hits a NULL. `'auditor'` matches `UserRole.AUDITOR` (`app/core/db/models/user.py:23`).
- Downgrade (`hub_001.py:469-495`): removes those three strings from every role, then drops the 20 tables in child-before-parent order.
- Destructive on upgrade: **no**, so no permit is needed. Downgrade drops the Hub tables with their rows, which is the normal reversal of a create, and the docstring says so.

## Chain

- `alembic heads` gives a single head, `hub_001`.
- HEAD has 0 commits missing from `origin/main` (fetched 2026-11-28; SSH was refused, so I fetched over HTTPS through the glab credential helper).
- On `origin/main`, `xero_pending_001` is the head; nothing else descends from it.
- The CI `migrations` job (`.gitlab-ci.yml:746-749`) runs downgrade to a point, upgrade head, downgrade base, upgrade head. That run will cover `hub_001`.

## Up / down / up rehearsal

**Deviation from the brief:** a full pytest suite was running against `workflow-engine-test_hub` while I worked. It was started by another stage as `PYTEST_XDIST_WORKER=hub ... pytest tests/`, PID 31930, and had open connections, one of them idle in a transaction. Downgrading that DB would have dropped tables under the running suite and blocked on its locks.

So I did not run alembic on `_hub`. Instead:

1. I cloned `_hub` with `pg_dump` (read-only) into a new private scratch DB, `workflow-engine-test_hubmig`.
2. I ran every alembic command with `PYTEST_XDIST_WORKER=hubmig env -u ENVIRONMENT`. Before the first run I asserted that `config.db_name` resolved to `workflow-engine-test_hubmig`.
3. I dropped the scratch DB afterwards.

The shared `workflow-engine-test` DB was never touched, and `_hub` was only read.

The clone was at `hub_001` and held Hub rows, for example 6 posts, 5 members and 9 notifications, so the downgrade was tested with data present.

| Step | Result |
|---|---|
| `downgrade -1` (with Hub rows present) | OK. 0 `hub_*` tables, 0 `ix_hub*` indexes and 0 hub constraints left |
| Seed 4 custom roles at `xero_pending_001` | `member ["inventory.view"]`, `auditor ["inventory.view"]`, `member ["hub.access","x.y"]` (pre-existing grant), `viewer []` |
| `upgrade head` | OK. 20 tables. Member and viewer gained all three permissions. The pre-existing role gained only the two it lacked, with no duplicate. The auditor role was unchanged |
| `downgrade -1` | OK. 0 tables. No role holds any `hub.*` permission; the other entries (`inventory.view`, `x.y`) are kept |
| `upgrade head` | OK. 20 tables, and the grants were re-applied the same way |

## Models vs migration (hub_* only)

- I ran `alembic.autogenerate.compare_metadata` against the migrated scratch DB with `compare_type` and `compare_server_default`. It found 417 diffs in total and **0 involving `hub_*`**. All 20 `hub_*` tables are in `Base.metadata`. The other 417 are pre-existing drift in unrelated tables and were not assessed.
- `env.py:65` imports `app.features.hub.models`, so autogenerate sees the Hub models.
- Autogenerate does not compare CHECK constraints, so I compared them by hand: 23 named in the models, 23 in the DB, and no name is missing on either side.
- FK `ondelete` actions: 49 in the models, 49 in the DB, and they all match (CASCADE, or SET NULL where the model says so).

## Advisories (non-blocking)

1. **The data step lives in a schema revision** (`hub_001.py:458-466`). The skill's rule is "backfills live in their own revision". I accept it here because:
   - the spec asks for this migration to grant the permissions (`.agents/specs/producer-hub.md:33`, `:365`);
   - it is one UPDATE per permission on the small `org_roles` table;
   - it is idempotent (the `NOT (permissions ? :perm)` guard) and documented in the docstring.

   If the orchestrator wants strict compliance, move lines 458-466 and 470-475 into a `hub_002` that depends on `hub_001`. No other change is needed.
2. **The downgrade is not an exact inverse for roles whose `hub.*` was set outside this migration** (`hub_001.py:470-475`). It strips the three strings from every role, including:
   - a role that held one before `hub_001`. This can't happen in practice, because the strings were not in `PERMISSIONS` before this branch.
   - a role an admin ticked after the upgrade. Losing that is acceptable, because the feature is being rolled back.

## For the MR description

"Downgrading `hub_001` drops all Producer Hub tables and their data (profiles, posts, messages, offers, order requests, stories, audit events) and removes `hub.*` from custom roles. Confirm your restore story before downgrading in a real environment."
