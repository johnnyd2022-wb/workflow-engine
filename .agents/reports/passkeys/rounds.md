# passkeys — rounds

- spec-critic round 1: gaps-found (2 high, 5 medium, 3 low). All resolved as ASSUMPTION lines + AC18-AC21.
- spec-critic round 2: all 10 resolved; one new medium (methods key vs exact-body asserts) and one low (stale
  re-auth wording). Fixed by direct edit: `methods` omitted for users without a passkey; wording aligned with M5.
  Not re-run a third time (circuit breaker: two rounds); the edits are mechanical and named in the critic's own report.

## Verification round 1: migration-safety (2026-12-07)
- F1 (blocking): model `org_id` FK lacked `ondelete="CASCADE"` that the migration has, so `alembic check` reported 4 drift ops on the new tables.
  Fixed: both models now override `org_id` with `ForeignKey("organisations.id", ondelete="CASCADE")` (pattern of `mcp_org_settings.py`). `alembic check` on the private DB: no drift on `user_passkeys` / `webauthn_challenges`. Migration unchanged.
