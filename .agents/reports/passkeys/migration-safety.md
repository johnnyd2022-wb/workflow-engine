# Migration safety: passkeys_001

Reviewer: migration-safety, chain stage, read-only. Date: 2026-12-07.
Worktree HEAD `36ba5fd7`, 0 commits behind `origin/main`.
DB: private `workflow-engine-test_passkeys` on :8401 only (`PYTEST_XDIST_WORKER=passkeys`). Left at head (`passkeys_001`).

| Item | Value |
|---|---|
| Revision | `passkeys_001`, down_revision `merge_img_xero_heads_001` |
| Tables touched | creates `user_passkeys` and `webauthn_challenges`. No existing table is altered. |
| Destructive | no. Downgrade drops only the two new tables, so no permit is needed. |
| Backfill | none |

## Checks

| Check | Result |
|---|---|
| Single head | pass. `alembic heads` shows `passkeys_001 (head)` and nothing else. No other revision on `origin/main` uses `merge_img_xero_heads_001` as its down_revision. |
| Up/down/up | pass. downgrade -1 goes to `merge_img_xero_heads_001 (mergepoint)`, then upgrade head returns to `passkeys_001`. |
| Downgrade drops only the new tables | pass. I took a catalogue snapshot (columns, constraints and indexes in `public`) before, after the downgrade, and after the re-upgrade: 3140, 3100 and 3140 rows. The downgrade removed 40 rows, all on `user_passkeys` or `webauthn_challenges`, and added none. The re-upgrade snapshot is byte-identical to the first one. |
| Composite FK target | pass. `users` has `uq_oc_users_org_id_id UNIQUE (org_id, id)` (model `app/core/db/models/user.py:30`), so `FOREIGN KEY (org_id, user_id) REFERENCES users(org_id, id)` is valid. |
| Locking | pass. Creating the tables takes a brief SHARE ROW EXCLUSIVE lock on `users` and `organisations` to add the FKs. That lock blocks writes only for as long as the catalogue change takes, because the new tables are empty. Nothing scans or rewrites an existing table, and no column or constraint is added to one. |
| CI coverage | pass. `migration_reversibility` (`.gitlab-ci.yml:883`) runs downgrade base and upgrade head over the whole chain, so it includes this revision. |
| Model/migration parity: checks, unique, indexes, composite FKs | pass. The DB has `ck_user_passkeys_{device_type,sign_count,name}`, `ck_webauthn_challenges_purpose`, `uq_user_passkeys_credential_id`, `ix_user_passkeys_{org_id,org_user}` and `ix_webauthn_challenges_{org_id,org_user}`. The two composite FKs are `ON DELETE CASCADE` on both sides. All of these match the models. |
| `alembic check` on the new tables | **fail: 4 drift ops (F1)**. Pre-existing drift on other tables is not counted here. |

## Findings

### F1: the `org_id` FK to `organisations` disagrees on `ondelete` (blocking: `alembic check` drift)

`alembic check` reports `remove_fk` followed by `add_fk` for `(org_id)->organisations(id)` on both `user_passkeys` and `webauthn_challenges`:

- The migration declares `sa.ForeignKey("organisations.id", ondelete="CASCADE")`. The DB has `user_passkeys_org_id_fkey` and `webauthn_challenges_org_id_fkey`, both `ON DELETE CASCADE`. → fixed: both models now override `org_id` with `ondelete="CASCADE"` (verified 2026-12-19 by findings-sweep)
- The models take `org_id` from `TenantScoped` (`app/core/db/models/tenant_mixin.py`), which declares `ForeignKey("organisations.id")` with no `ondelete`. → fixed: both models now override `org_id` with `ondelete="CASCADE"` (verified 2026-12-19 by findings-sweep)

`xero_sync_requests` has the same mismatch, but Alembic hides it there. Alembic compares FK options only when the first reflected FK carries an `options` key (`alembic/autogenerate/compare.py:1265`). On these two tables the first reflected FK is the composite CASCADE one, so the comparison is switched on and the mismatch shows up. Left alone, the next person who runs `alembic revision --autogenerate` gets drop/re-create FK ops on these tables in their migration.

**Fix (model side; keep the migration as written).** In both `app/features/passkeys/models/user_passkey.py` (`UserPasskey`) and `app/features/passkeys/models/challenge.py` (`WebAuthnChallenge`), override the mixin column:

```python
from sqlalchemy import ForeignKey  # add to the existing import

    org_id = Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, index=True)
```

Keep `index=True`, so the model still names `ix_<table>_org_id`, which matches the migration. The precedent is `app/features/mcp_oauth/models/mcp_org_settings.py:23,38`, which overrides `org_id` on `TenantScoped` models the same way. The tenant filter binds to the `TenantScoped` class through `with_loader_criteria`, so overriding the column keeps scoping intact.

**Verified.** I set `ondelete="CASCADE"` on these two FK constraints in memory and re-ran `compare_metadata` against the private DB. Drift on the new tables went from 4 ops to 0. I did not edit any file.

The alternative is to drop `ondelete="CASCADE"` from the migration's `org_id` FK. That also clears the drift, because the composite FK still cascades when an org is deleted through `users`. But it breaks with every sibling feature migration (`xero_sync_requests_001`, `planning_commitments_001`, `portal_messages_001`), so I don't recommend it.

### Notes (not findings)

- `created_at` has `server_default now()` in the migration but only a Python `default=utc_now` in the model. `env.py` doesn't set `compare_server_default`, so this causes no drift, and the DB default is the safer superset. Optional: add `server_default=func.now()` to both models for parity.
- `backup_eligible` and `backed_up` use `sa.false()` in the migration and `"false"` in the model. Both produce the same DDL.

## Verdict

findings-open: the schema change itself is safe, additive and reversible. F1 is model drift and needs the two-line model fix above, followed by an `alembic check` re-run filtered to `user_passkeys|webauthn_challenges`.

## passkeys_002 (wb AUTH-PASSKEYS-PASSWORDLESS, 2026-12-08)

- revision: `passkeys_002`, down_revision `nameid_stocktake_places_002` (origin/main's head when cut; one head after).
- tables touched: `user_passkeys` gains nullable `discoverable boolean` (no default, no backfill: null means "not
  reported", which is true of every existing row); new table `webauthn_login_challenges` (id, challenge,
  created_at, expires_at, consumed_at; index on expires_at). No FK, no org_id: it holds no personal data.
- destructive: no. Downgrade drops only the new index, the new table and the new column.
- data edits: none.
- up/down/up on the private DB `workflow-engine-test_pwl1208`: clean (`passkeys_002` → `nameid_stocktake_places_002`
  → `passkeys_002`). `alembic heads`: one head. `alembic check` reports no drift for the new table or column (its
  other output is pre-existing drift unrelated to this branch).
- lock risk: `ADD COLUMN ... NULL` with no default is a metadata-only change in PostgreSQL.
