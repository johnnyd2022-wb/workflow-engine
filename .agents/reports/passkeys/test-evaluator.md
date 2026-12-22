# TEST EVALUATION — 2026-12-07 (passkeys)

batch: tests/test_passkeys.py (60 collected, all new), tests/passkey_authenticator.py (helper, new),
tests/e2e/test_passkeys.py (2 tests, new). `git diff origin/main...HEAD -- tests/` touches only these three new
files: no existing test was edited, loosened, skipped or deleted.

Baseline: `tests/test_passkeys.py` 60 passed on the private DB (`PYTEST_XDIST_WORKER=passkeys`).

## Static

- The helper (`passkey_authenticator.py`) builds real P-256 keys, real CBOR and real ES256 signatures, and the real
  py_webauthn verifies them. It is not a mock of the code under test, so there is no tautology. Its forging
  options (origin, rp_id, sign_count, challenge, credential) are used as negative inputs.
- Every test asserts concrete status codes, codes, DB rows or audit rows. None are smoke-only, and none recompute
  the expected value with the code under test.
- **test_ac10_passkey_writes_need_a_csrf_token** has catch-all asserts: `status_code in (400, 401)` and
  `b"CSRF" in data or code in ("csrf", None)`. Without CSRF, `/auth/passkey/options` and `/auth/passkey/verify`
  already answer 401 (no pending sign-in), `register` answers 401 (`challenge_invalid`) and `PATCH` answers 400
  (validation), so those entries pass with or without CSRF. AC10 says the answer is 400. The test should assert
  `status_code == 400 and code == "csrf"` for each path.
- **test_ac9_passkey_routes_are_limited_on_the_pending_account** checks the key function but not the rate. AC9
  says "same limiter, rate and key" and AC18 says `login_options` gets "10 per minute"; neither rate string is
  asserted. This is a minor gap, not a false claim.
- Coverage gaps (not validity faults): AC18 (blueprint/endpoint names, policy rows, `_ALLOWED_ENDPOINTS`) has no
  named test. AC12's "no-password account may use a recent sign-in" branch is untested. The challenge `purpose`
  binding is untested: `test_ac1_register_without_options_is_rejected` sends no challenge id at all.
- e2e (`tests/e2e/test_passkeys.py`) was graded statically only, because the caller said not to run e2e. It
  drives Chromium's CDP virtual authenticator against the real server, and its assertions are specific: 10 backup
  codes, item text, no UUID in the card, URL waits, `assert_clean_page`. Nothing in it looks gamed.

## Mutations (each applied in place, test run, file restored with `git checkout HEAD -- <file>`)

| Mutation | Test | Result |
|---|---|---|
| consume: drop `consumed_at IS NULL` | test_ac4_a_replayed_assertion_is_rejected | RED |
| consume: drop `expires_at > now` | test_ac4_an_expired_challenge_is_rejected | RED |
| consume: drop `user_id ==` | test_ac4_a_challenge_issued_to_someone_else_is_rejected | **GREEN** |
| consume: drop `user_id` + `org_id` (tenant_scope intact) | same | **GREEN** (RED only once `tenant_scope` is also removed) |
| consume: drop `purpose ==` | test_ac1_register_without_options_is_rejected | GREEN (test doesn't target purpose) |
| auth `expected_origin` + evil origin | ac5 sign-in, ac9 five-wrong, ac14 audit | RED ×3 |
| register `expected_origin` + evil origin | test_ac5_the_wrong_origin_is_rejected_at_enrolment | RED |
| `credential_current_sign_count=0` | test_ac6_a_device_bound_key… | RED |
| `credential_in_use` → False | test_ac7_a_credential_already_on_another_account… | GREEN (the UNIQUE/IntegrityError backstop still returns 409; the behaviour is protected) |
| `get_for_user`: drop user_id | test_ac11_someone_elses_passkey_is_not_found | RED |
| `get_for_user`: drop org_id only | same | GREEN (equivalent mutant: user ids are global) |
| `list_for_user`: drop user_id | ac11 | RED |
| `get_by_credential_for_user`: drop org+user | test_ac8_another_users_passkey_cannot_finish_your_sign_in | **GREEN** (RED only once `tenant_scope` is also removed) |
| remove_passkey: drop `.with_for_update()` | test_audit_f3_removing_a_passkey_waits_for_the_person_row_lock | **GREEN** |
| pending TOTP secret stored in clear | test_audit_f2_…not_readable_from_the_cookie | RED |
| Fernet decrypt without `ttl` | test_audit_f2_a_pending_authenticator_secret_expires | RED |
| enroll_2fa: drop `signed_in_recently()` gate | test_audit_f4_…needs_reauth | RED |
| registration_options: drop reauth | test_ac1_adding_a_passkey_needs_reauth… | RED |
| remove: skip last-factor password | test_ac12_removing_the_last_factor… | RED |
| remove: skip admin policy | test_ac12_an_admin_cannot_remove… | RED |
| login_verify: don't count failures (F6) | test_ac9_five_wrong_second_factors… | RED |
| first_factor_added keeps unconfirmed totp_secret | test_ac1_an_unconfirmed_authenticator_secret… | RED |
| CSRF-exempt all `passkey*` endpoints | test_ac10 | RED |
| CSRF-exempt only `passkey_login.*` | test_ac10 | **GREEN** |
| CSRF-exempt only register + rename | test_ac10 | **GREEN** |
| `methods` always present | test_ac19_login_body_is_unchanged… | RED |
| reset_two_factor keeps passkeys | test_ac17 | RED |
| /2fa/disable ignores passkeys | test_ac12_turning_the_authenticator_app_off… | RED |
| enroll writes secret to the row | test_ac3_authenticator_code_still_works… | RED |
| skip `validate_pending_google` | test_ac19_a_passkey_finishes_a_google_started… | RED |

## Findings

1. **test_audit_f3_removing_a_passkey_waits_for_the_person_row_lock**: green with the F3 lock removed. With
   `.with_for_update()` gone, the request still blocks. The block is on the post-commit
   `INSERT INTO audit_logs` (confirmed in `pg_stat_activity`): its FK check on `users` takes `FOR KEY SHARE`,
   which conflicts with the test's `FOR UPDATE`. By then the passkey is already deleted and committed. So the
   test proves nothing about F3. Two possible fixes: hold the user row with `FOR NO KEY UPDATE`, which still
   conflicts with the route's `FOR UPDATE` but not with the FK check; or assert, while the worker is blocked, that
   both passkeys still exist. → the test now asserts both passkeys still exist while the removal is blocked (`still_there == 2`) (verified 2026-12-19 by findings-sweep)
2. **test_ac8_another_users_passkey_cannot_finish_your_sign_in**: uses only bob in the other org. Removing the
   `org_id`/`user_id` filters from `PasskeyRepository.get_by_credential_for_user` stays green, because the
   ambient `tenant_scope(user_org_id)` hides bob's row. Nothing protects the explicit `user_id` binding: a
   same-org colleague's passkey completing your pending sign-in goes undetected. AC8 is primarily that case
   ("…including across orgs"). Fix: add a same-org case (alice's pending sign-in, admin's passkey → 401). → `test_ac8_a_colleagues_passkey_cannot_finish_your_sign_in` covers the same-org case (verified 2026-12-19 by findings-sweep)
3. **test_ac4_a_challenge_issued_to_someone_else_is_rejected**: the same shape as finding 2. It swaps in bob's
   (other-org) challenge, so dropping `user_id ==` (and even `org_id ==`) from `ChallengeRepository.consume`
   stays green. Fix: swap a same-org user's challenge (alice ↔ admin). → `test_ac4_a_colleagues_challenge_is_rejected` covers the same-org case (verified 2026-12-19 by findings-sweep)
4. **test_ac10_passkey_writes_need_a_csrf_token**: the catch-all asserts above. CSRF-exempting the two sign-in
   routes, or register and rename, stays green. Only register/options (and delete) actually pin CSRF. Fix:
   assert `== 400` and `code == "csrf"` per path. → each path now asserts `400` and code `csrf` (the sign-in routes: `400`) (verified 2026-12-19 by findings-sweep)
5. Minor: the AC9/AC18 rate strings are not asserted, and challenge `purpose` binding is untested (see Static). → fixed by findings-sweep 2026-12-15 (`test_ac9_passkey_routes_are_limited_on_the_pending_account`, `test_ac4_a_register_challenge_cannot_finish_a_sign_in`, `test_ac4_a_sign_in_challenge_cannot_register_a_passkey`).

Not findings: the `credential_in_use` and `get_for_user` org-only mutants survive because the behaviour is held
by the DB UNIQUE constraint or is an equivalent mutant.

## Tree hygiene

Every mutation was restored. The diff of the files that were dirty before I started (`.agents/specs/passkeys.md`,
`docs/openapi.json`) has the same md5 before and after (acdfee83…). During the run,
`app/features/passkeys/frontend/static/passkeys-settings.js` became modified (a TOTP status-text change). I did
not make that change. The coordinator has since confirmed it was theirs (status copy).

verdict (round 1): gamed. Superseded by round 2 below.

---

# ROUND 2 — 2026-12-07 (commit eb426ec5)

batch: the changed and new tests in `tests/test_passkeys.py` (62 collected, 62 passed).

## Assertion-diff review

- Six `status_code == 201` asserts became `== 200`. This matches the deliberate change to `register_passkey` in
  `manage_routes.py`, which now answers with Flask's default 200. The spec pins no status code for register. Each
  assert is still an exact value, so nothing was widened.
- test_ac10: `in (400, 401)` and `code in ("csrf", None)` were replaced by `== 400` and `code == "csrf"` for every
  signed-in write; `/reauth` was added to that list. The two sign-in routes are now checked with a real pending
  sign-in, as `== 400` plus `b"CSRF" in data`. Every change is stricter.
- test_audit_f3 gained `still_there == 2`. The holder connection reads it while the worker is blocked. Under READ
  COMMITTED it would see a delete that had committed ahead of a later block.
- New: test_ac4_a_colleagues_challenge_is_rejected and test_ac8_a_colleagues_passkey_cannot_finish_your_sign_in,
  both alice against the admin in the same org. Neither is a tautology; both assert 401, and AC8 also asserts no
  `user_id` in the session.
- Nothing was removed or skipped.

## Mutations (applied in place, test run, restored with `git checkout HEAD -- <file>`)

| Mutation | Test | Result |
|---|---|---|
| remove_passkey: drop `.with_for_update()` | test_audit_f3_removing_a_passkey_waits_for_the_person_row_lock | RED |
| `get_by_credential_for_user`: drop `user_id ==` only | test_ac8_a_colleagues_passkey_cannot_finish_your_sign_in | RED |
| (same mutation) | test_ac8_another_users_passkey… (cross-org) | GREEN, as expected: tenant scope covers it |
| `ChallengeRepository.consume`: drop `user_id ==` only | test_ac4_a_colleagues_challenge_is_rejected | RED |
| CSRF-exempt `passkey_login.*` | test_ac10 | RED |
| CSRF-exempt register + rename | test_ac10 | RED |
| CSRF-exempt `/reauth` only | test_ac10 | RED |
| CSRF-exempt DELETE only | test_ac10 | RED |
| CSRF-exempt `login_verify` only | test_ac10 | RED |

All four round-1 findings are closed: each mutation that slipped past in round 1 now turns its test red.

Still open from round 1 (minor gaps, not validity faults; they don't block):
- the AC9/AC18 rate strings are not asserted; → fixed by findings-sweep 2026-12-15
- binding a challenge to its purpose is untested; → fixed by findings-sweep 2026-12-15
- AC18 has no test of its own;
- the AC12 recent-sign-in branch for an account with no password is untested.

e2e was again graded statically only, at the caller's instruction.

Tree hygiene: the worktree was clean (`git status --porcelain` empty) before the probes and is clean after them.

verdict (round 2): valid
