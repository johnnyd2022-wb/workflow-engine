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

## Verification round 1: test-evaluator (2026-12-07) — verdict gamed, patched
- F3 lock test passed without the lock (blocked later on the audit insert): now also asserts both passkeys still exist while blocked. Mutation (drop `.with_for_update()`) → red.
- AC8 used a cross-org user (tenant filter hid the bug): added same-org `test_ac8_a_colleagues_passkey_cannot_finish_your_sign_in`. Mutation (drop user filter in `get_by_credential_for_user`) → red.
- AC4 same flaw: added same-org `test_ac4_a_colleagues_challenge_is_rejected`. Mutation (drop user filter in `ChallengeRepository.consume`) → red.
- AC10 accepted any 400/401: now each signed-in write must be 400 `code == "csrf"`, and the two sign-in routes (with a real pending sign-in) must get Flask-WTF's 400. Mutation (CSRF-exempt `passkey_login.*`) → red on the CSRF assertion.
- Smaller gaps (rate strings for AC9, purpose binding, no-password AC12 path) noted, not blocking.
- OpenAPI ratchet: the six /api/core/passkeys operations are documented in overlay/platform.yaml; register now returns 200 (the documented contract has no 201).

## Verification round 1: ci-gate (2026-12-07)
- F1: no merge-blocking job ran tests/e2e/test_passkeys.py (full-mode selection drops changed e2e files). Added `passkeys_e2e` to .gitlab-ci.yml (extends mr_e2e, in-process opt-in, allow_failure: false).
- N1: three scoped nosemgrep comments listed with reasons in the MR description.
