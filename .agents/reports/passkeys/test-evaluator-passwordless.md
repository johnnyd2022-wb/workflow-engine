# Test evaluation: passwordless passkey sign-in (round 1, Codex gpt-5.6-sol)


batch: branch test changes versus `origin/main`

- `tests/test_passkeys_passwordless.py` — 38 new test functions
- `tests/e2e/test_passkeys.py` — 6 new tests
- `tests/test_passkeys.py` — 1 changed assertion
- `tests/passkey_authenticator.py` — extended test infrastructure
- Spec: `.agents/specs/passkeys.md`, Passwordless sign-in PL1–PL16
- Tests run: none, per read-only/no-database instruction
- Files edited: none

## Static evaluation

All scoped tests contain real assertions. I found no catch-all status assertions, self-asserting mocks, recomputation through the function under test, swallowed exceptions, or deleted/widened assertions.

The changed assertion in `test_ac11_list_rename_and_remove_your_own` is strengthened correctly: the exact expected response shape now includes `passwordless`.

### Sound tests

These have specific, falsifiable assertions matching their names:

- PL1: both options/feature-off tests.
- PL2: session rotation, OAuth return target, pending-login revocation.
- PL3: replay, expiry, missing challenge and rejected-attempt consumption.
- PL4: UV-required passwordless behavior and unchanged second-factor behavior.
- PL5: malformed/missing handles, nonexistent user, unknown credential and same-/cross-org handle mismatch.
- PL8: bad-signature lockout, missing-UV counting, stale-challenge non-counting, unknown-credential non-counting and preservation of pending password sign-in.
- PL9: administrator policy satisfaction.
- PL10: CSRF and public/staff-site policy.
- PL11: `credProps`, persisted discoverability and API labels.
- PL12: failed replacement preservation and same-/cross-org replacement refusal.
- PL13: legacy second-factor behavior.
- PL14: server-rendered presence/absence tests.
- PL16: export exclusion.
- E2E: button sign-in, conditional autofill, replacement UI, WebAuthn-disabled fallback and 375px overflow.
- The exact API-shape assertion in `test_ac11_list_rename_and_remove_your_own`.

The `SoftAuthenticator` extension is suitable test infrastructure: it retains the server-supplied registration handle, supports empty `allowCredentials`, and permits explicit malformed-handle and `credProps` cases without deriving expected application results from production code.

### Partial or weak tests

1. `test_pl7_an_account_that_cannot_sign_in_is_refused`

   It proves refusal, generic error and absence of a session, but PL7 also requires every account-state refusal to leave `failed_login_attempts` unchanged. It never asserts the counter or absence of a `login_failure` audit. Changing the unavailable-account branch to count the failure should leave this test green.

2. `test_pl6_a_device_bound_key_whose_count_goes_backwards_is_rejected`

   It proves rejection and an unchanged sign count, but does not prove the required `passkey_sign_count_regression` log or PL8’s requirement that this failure increments the login-failure counter.

3. `test_pl2_a_discoverable_passkey_signs_in_with_no_email_or_password`

   It proves the core sign-in, session, last-used/discoverable state, counter reset and audit rows. It does not prove PL2’s sign-count/backup-flag update or `user.login` event emission.

4. `test_pl12_setting_a_passkey_up_again_replaces_it_in_one_go`

   It proves replacement, retained name, discoverability, unchanged 2FA, removal audit and subsequent sign-in. It does not assert the required `passkey_added` audit.

5. `test_passwordless_with_no_passkey_says_so_and_the_password_still_works`

   It only proves that the error container is visible and contains no UUID-like text. An empty or meaningless visible error would pass despite “says so” in the test name. It needs a nonempty/plain-English message assertion.

6. `test_pl10_the_sixth_verify_in_a_minute_from_one_client_is_refused` and `test_pl10_successful_sign_ins_do_not_use_up_the_limit`

   Both are guarded by a new `skipif` whenever auth limits are relaxed. That is not the skill’s permitted absent-dependency skip reason, and these are the only behavioral checks for enforcement and success-only deduction. The decorator-introspection test anchors the configured rates, but does not replace these runtime claims.

## PL1–PL16 coverage gaps

The batch’s module-level claim is PL1–PL16, but these acceptance-criterion details are not pinned:

- PL2: sign-count/backup-state update and `user.login` emission. → `test_pl2_a_discoverable_passkey_signs_in_with_no_email_or_password` asserts the backup flag and one `user.login` (verified 2026-12-19 by findings-sweep)
- PL6/PL8: regression logging and regression counting. → the PL6 test asserts `passkey_sign_count_regression` and the counted failure (verified 2026-12-19 by findings-sweep)
- PL7: account-state refusals must not increment lockout counters. → `test_pl7_an_account_that_cannot_sign_in_is_refused` asserts the counter and audit are untouched (verified 2026-12-19 by findings-sweep)
- PL10: runtime rate behavior is commonly skipped.
- PL12: `passkey_added` audit. → asserted in `tests/test_passkeys_passwordless.py` (verified 2026-12-19 by findings-sweep)
- PL14: aborting conditional mediation when the modal closes or the button starts; silent application-owned aborts; person cancellation/timeout messaging; frontend handling of `next`.
- PL15: rendered `"unknown"` state and explicit absence of IDs from Settings text.
- PL16: the OpenAPI `Passkey.passwordless` schema addition.

These are missing assertions, not evidence that the present tests were deliberately gamed.

## Requested mutation spot-checks

The caller should apply each mutation independently, run the named tests, restore the line, and confirm clean green afterward.

1. **User verification**

   File: `app/features/passkeys/services/passkey_service.py`

   Change:

   ```python
   user_verified, reason = _verify_assertion(rp, parsed, challenge, passkey, require_user_verification=True)
   ```

   to:

   ```python
   user_verified, reason = _verify_assertion(rp, parsed, challenge, passkey, require_user_verification=False)
   ```

   Must go red:

   - `test_pl4_an_assertion_without_user_verification_is_rejected`
   - `test_pl8_a_missing_uv_flag_counts_as_a_failed_login`

2. **User-handle/credential binding, including cross-org case**

   File: `app/features/passkeys/services/passkey_service.py`

   Change:

   ```python
   if passkey is None or passkey.user_id != user_id:
   ```

   to:

   ```python
   if passkey is None:
   ```

   Must go red:

   - Both parameterizations of `test_pl5_a_credential_signed_with_another_users_handle_is_rejected`

3. **Challenge single use**

   File: `app/features/passkeys/repositories/login_challenge_repo.py`

   Change:

   ```python
   .values(consumed_at=now)
   ```

   to:

   ```python
   .values(consumed_at=None)
   ```

   Must go red:

   - `test_pl3_a_replayed_assertion_is_rejected`
   - `test_pl3_a_rejected_assertion_still_uses_up_its_challenge`

4. **Authenticated-session establishment**

   File: `app/api/routes/auth_routes.py`

   Change:

   ```python
   session.update(session_data)
   ```

   to:

   ```python
   session.update({})
   ```

   Must go red:

   - `test_pl2_a_discoverable_passkey_signs_in_with_no_email_or_password`
   - `test_pl9_a_passwordless_sign_in_satisfies_the_admin_2fa_policy`

5. **Session rotation**

   File: `app/api/routes/auth_routes.py`

   Change:

   ```python
   rotate_session()
   ```

   to:

   ```python
   pass
   ```

   Must go red:

   - `test_pl2_the_session_is_rotated`

6. **Lockout counting**

   File: `app/features/passkeys/routes/login_routes.py`

   Change:

   ```python
   if failed_user is not None:
   ```

   to:

   ```python
   if False:
   ```

   Must go red:

   - `test_pl8_failed_assertions_count_as_failed_logins_and_lock_the_account`
   - `test_pl8_a_missing_uv_flag_counts_as_a_failed_login`

7. **Account-state enforcement**

   File: `app/features/passkeys/services/passkey_service.py`

   Change:

   ```python
   if not account_can_sign_in(db, user):
   ```

   to:

   ```python
   if False:
   ```

   Must go red:

   - Every parameterization of `test_pl7_an_account_that_cannot_sign_in_is_refused`

8. **Account-state failures must not count**

   File: `app/features/passkeys/services/passkey_service.py`

   In the `account_unavailable` branch, change:

   ```python
   raise PasswordlessRejectedError()
   ```

   to:

   ```python
   raise PasswordlessRejectedError(user)
   ```

   Must go red:

   - Every parameterization of `test_pl7_an_account_that_cannot_sign_in_is_refused`

   Static review predicts this will incorrectly stay green. That result would confirm the PL7 finding.

9. **Replacement ownership/tenant boundary**

   File: `app/features/passkeys/repositories/passkey_repo.py`

   Change:

   ```python
   .filter(UserPasskey.id == passkey_id, UserPasskey.org_id == org_id, UserPasskey.user_id == user_id)
   ```

   to:

   ```python
   .filter(UserPasskey.id == passkey_id)
   ```

   Must go red:

   - `test_pl12_someone_elses_passkey_cannot_be_replaced`

10. **Replacement must remove the old passkey**

    File: `app/features/passkeys/routes/manage_routes.py`

    Change:

    ```python
    if old is not None:
    ```

    to:

    ```python
    if False:
    ```

    Must go red:

    - `test_pl12_setting_a_passkey_up_again_replaces_it_in_one_go`

## Findings

- No assertion weakening or deletion. → a clean result, nothing owed (verified 2026-12-19 by findings-sweep)
- No tautological or assertion-free tests. → a clean result, nothing owed (verified 2026-12-19 by findings-sweep)
- No evidence of deliberate gaming. → a clean result, nothing owed (verified 2026-12-19 by findings-sweep)
- The batch is not yet strong enough to certify the full PL1–PL16 claim because several explicit security/state guarantees lack assertions, two rate-limit behavior tests are conditionally skipped, and mutation results are still outstanding. → round 2 below is `VERDICT: valid` (verified 2026-12-19 by findings-sweep)
- Mutation 8 is expected to expose a currently green security-relevant hole. → PL7 now asserts it; mutation 8 is red in the builder's table and round 2 is valid (verified 2026-12-19 by findings-sweep)

VERDICT: weak
---

## Builder response (2026-12-08)

Strengthened, no assertion loosened:

1. PL7: every account-state refusal now asserts `failed_login_attempts == 0` and no `login_failure` audit.
2. PL6: asserts the `passkey_sign_count_regression` warning (logger patched: the module logger is cached, so
   `capture_logs` can't see it) and that the cloned-key failure counts (`failed_login_attempts == 1`).
3. PL2: asserts the backup flag is updated (set false first, true after a synced passkey signs in) and exactly one
   `user.login` event for alice with `payload.passwordless`. The sign count is pinned by PL6's device-bound key
   (synced passkeys always report 0).
4. PL12: asserts a `passkey_added` audit for the replacement.
5. E2E: the error must read "... cancelled or timed out. Try again" or "... didn't work. Try again".
6. PL10: the runtime tests still skip when CI relaxes auth limits (an import-time constant shared with
   `/auth/login`; the same constraint `test_admin_2fa_policy.py` works under). Added an always-running check that
   the verify limits carry `deduct_when` (False for 200, True for 400/401) and that options counts everything.
   The runtime tests pass locally.

Not added: PL14 frontend-only behaviour (abort on close, silent self-aborts) is covered by the e2e flows that would
break if aborts misfired (button after autofill, password after a failed passkey), not by a dedicated assertion.

## Mutation spot-checks (all 10 requested + 2 for the audit fixes), run on the private DB

| # | Mutation | Result |
|---|---|---|
| 1 | `require_user_verification=False` | red (2) |
| 2 | drop `passkey.user_id != user_id` | red (2) |
| 3 | `consumed_at=None` | red (2) |
| 4 | `session.update({})` in `complete_two_factor_login` | red (2) |
| 5 | drop `rotate_session()` there | red (1) |
| 6 | `if failed_user is not None` → `if False` | red (2) |
| 7 | skip `account_can_sign_in` | red (6) |
| 8 | count account-state refusals | red (6) (predicted green before the PL7 fix) |
| 9 | drop owner/org filter in `get_for_user` | red (1) |
| 10 | never delete the replaced passkey | red (1) |
| 11 | skip `_answers_challenge` (audit F1) | red (1) |
| 12 | drop `deduct_when` (audit F2) | red (1) |

Every mutation restored; the full file is green (49 passed) afterwards.

---

## Round 2 (2026-12-08): VERDICT valid

Codex hit its usage limit (until 2026-12-12), so round 2 ran on a fresh read-only Claude (sonnet) grader with no
part in writing the tests. It found every round-1 item addressed, PL6, PL7 and the PL10 introspection mutation-
proof by reading the code, and nothing weakened. Residual, accepted: the PL10 runtime limit tests run only where
auth limits aren't relaxed (locally, not in CI), and PL14's abort-on-close and silent self-abort are proven only
indirectly by the e2e flows. The abort code is `conditionalAbort` in `app/ui/templates/landing.html`, not
`passkeys.js`.

VERDICT: valid
