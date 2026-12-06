# spec-critic: passkeys

Spec: `.agents/specs/passkeys.md` (plan `.agents/plans/passkeys.md`). Graded 2026-12-07 against the worktree at 7fc2068c.

## What holds up
- Tenant scoping is decided: both tables carry `org_id` with a composite FK to `users(org_id, id)`. The only unscoped query is the yes/no uniqueness check.
- The CSRF reasoning is correct. `app_factory.py:648` exempts every `auth.*` endpoint, so moving the sign-in routes to a `passkey_login` blueprint and the manage routes to `passkeys` keeps them protected (AC10).
- AC9 has the right hooks to reuse: `_pending_2fa_rate_limit_key` and `_reject_2fa_code` with `pending_2fa_failures` (`auth_routes.py:143-158`).
- `session["created_at"]` exists (`auth_service.py:171`), so the 10-minute re-auth window can be built.
- In `reset_two_factor` (`admin_site/operations.py:524`), the "has 2FA" guard already reads `two_factor_enabled`, so a passkey-only user passes it. Only the deletion needs adding (AC17).
- The migration is additive and correctly marked `destructive: no`. The external surface (browser WebAuthn plus the `webauthn==3.0.1` package) is complete. Out of scope is concrete.

## Gaps

GAP (high): **A passkey-only user can't add TOTP.** `/auth/2fa/enroll` (`auth_routes.py:1085`) and `/auth/2fa/enable` (`:1179`) both return 400 "2FA is already enabled" whenever `two_factor_enabled` is true. Under ASSUMPTION 1 that flag is now true for passkey-only users. `enable_2fa` also deletes all backup codes (`:1184-1188`) and issues 10 new ones. The spec implies TOTP can be added later ("made when their first factor is added (passkey or TOTP)"), but no AC covers it.
→ State the intent and add an AC. Either (a) enrol/enable check `totp_secret and two_factor_enabled` instead, and a user who already has a factor keeps their backup codes and gets no new ones (`backup_codes` absent), or (b) TOTP can't be added while a passkey exists. Pin (a) with a test that the old backup codes still work after TOTP is added.

GAP (high): **`/auth/2fa/disable` when passkeys remain is under-specified.** Today it (1) returns 403 to any admin under the policy, unconditionally (`:1267`), (2) deletes backup codes and remembered devices, and (3) calls `UserRepository.disable_two_factor`, which sets `two_factor_enabled=False` (`user_repo.py:185-193`). AC12 says only "removes only TOTP and leaves 2FA on".
→ Say: (1) whether an admin who has a passkey may turn TOTP off. It must be allowed if "leaves 2FA on" is to mean anything for admins. (2) That backup codes and remembered devices are kept when passkeys remain. (3) That the build uses a TOTP-only removal (`totp_secret=None`, flag untouched), not `disable_two_factor`. Also: does turning TOTP off need the password, as removing the last passkey does? Each needs an assertion in AC12.

GAP (medium): **Migration parent isn't on main.** The spec chains `passkeys_001` onto `merge_img_xero_heads_001` and calls it "main's merge revision, MR !798". !798 is still **open** (`glab mr view 798`). `origin/main` (a3beedc8) has two heads, `alcohol_product_workflow_001` and `xero_sync_requests_001`. The worktree has an untracked copy of `merge_img_xero_heads_001.py`.
→ State the dependency: this MR waits for !798 and rebases onto it, and must not ship its own copy of the merge revision. Otherwise there are two files with one revision id, or a third head.

GAP (medium): **Google sign-in second factor isn't covered by any AC.** Plan §4 says Google's challenge page (`/auth/google/challenge`, `google_sign_in/routes.py:186-190, 242`) "gets the same" option. To match `/auth/verify-2fa:916-922, 970`, passkey verify must also run `validate_pending_google` and `record_google_session`. AC2 and AC15 cover only `/auth/login` and the landing modal.
→ Add an AC: a Google sign-in with a passkey-holding user can finish with a passkey on the challenge page, and an identity unlinked mid-sign-in is rejected. Or put Google-path passkeys in out of scope.

GAP (medium): **Re-auth for users who have no password.** Google-only users can have no `password_hash` (`google_sign_in/routes.py:287` sets one later). Per ASSUMPTION 4 and AC12, such a user can't remove their last passkey at all, and can't enrol after the 10-minute window without signing in again.
→ Either accept a fresh sign-in (session `created_at` under 10 minutes) as re-auth for removal too, when there's no password, or state that these users must sign in again or set a password. Add an AC either way.

GAP (medium): **"Remember this device" on the passkey path is unpinned.** Plan §4 says passkey verify runs the same completion as verify-2fa, including the trusted-device cookie. AC2 lists session rotation, `user_id` and `next`, but not `remember_device`.
→ Add to AC2: `remember_device` with a fingerprint sets `trusted_device_token` after a passkey sign-in. Or exclude it.

GAP (medium): **The policy allow-list is named by intent, not by endpoint.** AC13 says "can reach the passkey enrolment endpoints". The forced-enrolment Settings card will probably also call `GET /api/core/passkeys` to render the list. That call gets 403 `two_factor_enrollment_required` unless it is in `two_factor_policy._ALLOWED_ENDPOINTS`.
→ List the exact endpoint names added to `_ALLOWED_ENDPOINTS`: register options, register, and the list if the card uses it. Rename and delete stay out. Also name the `access_policy.POLICY` rules: `passkey_login.*` is PUBLIC and `passkeys.*` is SIGNED_IN. An unmatched endpoint is DENY (`access_policy.py:497-508`).

GAP (low): **`methods` values aren't defined.** AC2 says "`methods` with `passkey` first" but not the full list for a passkey-only user (`["passkey","backup_code"]`?), or whether a TOTP-only user's response carries `methods` at all. The login UI branches on this.
→ Spell out the three cases: passkey+TOTP, passkey only, TOTP only.

GAP (low): **The rate limit on `/auth/passkey/options` has no number.** Plan §5 says "limited per pending account too" but gives no figure, so the builder will guess.
→ State the limit (e.g. the same "5 per minute;20 per hour" key as verify), or say it has none.

GAP (low): **Data export isn't pinned.** Plan §6 adds both tables to the data-export "not exported" list (`data_export/service.py:41`), but no AC covers it.
→ Add one line to AC14 or a new AC. Otherwise the data-export coverage test may fail on the new tables.

## Verdict
Seven gaps would change what gets built. The two high ones are behaviour of existing TOTP routes that ASSUMPTION 1 silently changes.

VERDICT: gaps-found

## Round 2 (re-grade of the revised spec)

### The 10 round-1 gaps
| Gap | Status | Where |
|---|---|---|
| H1 passkey-only user adding TOTP | resolved | ASSUMPTION (H1): the secret stays in the session until confirmed, backup codes are kept, no new codes are returned, and users with no 2FA see no change |
| H2 `/auth/2fa/disable` with passkeys remaining | resolved | ASSUMPTION (H2) and AC12: clears only `totp_secret`, keeps codes and remembered devices, and is allowed for admins |
| M3 migration parent !798 | resolved | ASSUMPTION: merge `origin/main` after !798 lands and never commit a copy of that revision |
| M4 Google challenge page | resolved | AC19 |
| M5 accounts with no password | resolved | ASSUMPTION (M5) and AC12 |
| M6 remember this device | resolved | AC20 |
| M7 endpoint names, allow-list and policy rules | resolved | AC18 |
| L8 `methods` values | resolved | AC19 |
| L9 options rate limit | resolved | AC18: "10 per minute" on the pending account |
| L10 data export | resolved | AC21 |

### New issues from the revisions

GAP (medium): **AC19 breaks the existing tests that the plan promises not to touch.** AC19 adds `methods` to every `requires_2fa` response: `["code"]` even for a user with no passkey. Three existing tests assert the exact body `== {"requires_2fa": True}`:
- `tests/test_admin_2fa_policy.py:130`
- `tests/mcp_oauth/test_authorize.py:148`
- `tests/mcp_oauth/test_oauth_bcp.py:163`

Plan §6 and §8 say `test_admin_2fa_policy.py` "is unchanged" and the existing suites "stay green and unchanged". One of the two has to give.
→ Either leave `methods` out when the user has no passkey, so TOTP-only responses stay byte-identical and the frontend treats a missing `methods` as `["code"]`, or state that those three assertions get `methods` added, which is an extension, not a weakening. Pick one in AC19.

GAP (low): **Two assumptions contradict each other.** ASSUMPTION 4 still says "Removing the last factor always needs the password". ASSUMPTION (M5) and AC12 now let an account with no password use a recent sign-in instead.
→ Remove or reword the old sentence so the MR description doesn't carry both.

Note, not a gap: AC18 says `login_options` is "limited like verify" but gives "10 per minute", while verify is "5 per minute;20 per hour". The number is explicit, so the build won't guess. The wording could just drop "like verify".

### Round 2 verdict
All 10 round-1 gaps are closed. One new medium gap remains: AC19 against the exact-body assertions in existing tests. It changes either the response shape or the test diff, so it blocks.

VERDICT: gaps-found
