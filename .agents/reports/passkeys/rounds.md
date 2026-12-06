# passkeys — rounds

- spec-critic round 1: gaps-found (2 high, 5 medium, 3 low). All resolved as ASSUMPTION lines + AC18-AC21.
- spec-critic round 2: all 10 resolved; one new medium (methods key vs exact-body asserts) and one low (stale
  re-auth wording). Fixed by direct edit: `methods` omitted for users without a passkey; wording aligned with M5.
  Not re-run a third time (circuit breaker: two rounds); the edits are mechanical and named in the critic's own report.

## Verification round 1: migration-safety (2026-12-07)
- F1 (blocking): model `org_id` FK lacked `ondelete="CASCADE"` that the migration has, so `alembic check` reported 4 drift ops on the new tables.
  Fixed: both models now override `org_id` with `ForeignKey("organisations.id", ondelete="CASCADE")` (pattern of `mcp_org_settings.py`). `alembic check` on the private DB: no drift on `user_passkeys` / `webauthn_challenges`. Migration unchanged.

## Verification round 1: security-audit (2026-12-07)
- F1 (CI blocker): icon built with DOM calls (no innerHTML); reasoned nosemgrep on the two public login routes and the CSRF-carrying fetch; test teardown loop removed. Repo semgrep rules: exit 0.
- F2 (Medium): pending TOTP secret now Fernet-encrypted in the session (key derived from SECRET_KEY, 10-minute TTL). Tests: secret absent from decoded cookie; expiry.
- F3 (Low): remove_passkey and disable_2fa lock the user row before counting factors. Test: removal blocks on a held row lock.
- F4 (Low): adding TOTP to a passkey account needs reauth; new POST /api/core/passkeys/reauth; Settings JS confirms first. Tests added.
- F5 (Low): comment corrected (per-route counters; F6 five-failure cap is the shared limit). Spec AC9 wording still to correct.
- F6 (Low): one shared 5/min;20/hour bucket for reauth, register/options, remove; rename limited 30/min. Test added.
