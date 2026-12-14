# SPEC: passkeys
status: built
name: Passkeys as a second factor (recommended)
slug: passkeys
blueprint: app/features/passkeys/
url_prefix: /api/core/passkeys (manage, enrol) and /auth/passkey (sign-in second factor)

Plan with every design decision and its reasoning: `.agents/plans/passkeys.md`. Brief:
`.agents/tmp/briefs/passkeys-20261207.md` (founder request 2026-12-07).

## Assumptions (unattended run: these lead the MR description)
- ASSUMPTION: `users.two_factor_enabled` means "has at least one second factor (TOTP or a passkey)". We don't
  add a new column, so the admin policy, `/auth/me`, Google sign-in and the staff admin site work unchanged.
  Rejected: a separate `passkey_enabled` flag, which every 2FA check would have to learn about.
- ASSUMPTION: user verification is `preferred`; user presence is always required. Rejected: `required`, because
  as a second factor after a password it adds no assurance and locks out security keys without a PIN.
- ASSUMPTION: challenges live in a server-side table (`webauthn_challenges`), single use, 120 s. Rejected: the
  Flask session alone, which is a signed cookie, so an old cookie could replay a challenge.
- ASSUMPTION: re-auth for enrolment means the current password in the request, or a session signed in under
  10 minutes ago (removing the last factor: see the M5 assumption and AC12). Rejected: always asking for the password,
  which would make an admin sent to enrol straight after sign-in type it twice.
- ASSUMPTION: a passkey-only user's backup codes are made when their first factor is added (passkey or TOTP)
  and shown once. Removing the last factor deletes them and remembered devices (same as `/auth/2fa/disable`).
- ASSUMPTION: the staff admin site's "Reset 2FA" also removes passkeys (they belong to that enrolment).
- ASSUMPTION: the recommendation prompt for TOTP-only users is dismissed per browser (`localStorage`, a key
  without ids). Rejected: a server-side flag, which needs a column for a cosmetic preference.
- ASSUMPTION: the user handle given to authenticators is the user's UUID bytes (opaque, not shown, not
  personal data). Rejected: a new random-handle column. Re-checked for passwordless sign-in (PL-ASSUMPTION 1
  below): the handle still stands.
- ASSUMPTION (spec-critic H1): a passkey-only user may add TOTP. "TOTP on" stays `totp_secret IS NOT NULL AND
  two_factor_enabled`. For a user who already has 2FA, `/auth/2fa/enroll` keeps the unconfirmed secret in the
  session (10 minutes), not on the user row. `/auth/2fa/enable` writes it only once two codes check out, and
  keeps the existing backup codes (none are returned). For a user with no 2FA both routes behave exactly as
  today. Rejected: a new `users.totp_enabled` column, which would change what every existing test and factory
  means by "TOTP on".
- ASSUMPTION (spec-critic H2): `/auth/2fa/disable` with passkeys remaining clears only `totp_secret`. 2FA stays
  on, and backup codes and remembered devices are kept (they belong to the account's 2FA, not to TOTP). It is
  allowed for an admin under the policy, because the passkey still satisfies it. With no passkeys, the route is
  unchanged (admins refused, everything removed).
- ASSUMPTION (spec-critic M5): re-auth means the current password; an account with no password (Google-only
  invite) uses a sign-in within the last 10 minutes instead. Enrolment also accepts a sign-in within 10 minutes
  for anyone.
- ASSUMPTION: the migration chains onto `nameid_fifo_backfill_001` (MR !796, on top of !798's merge revision). The branch merges
  `origin/main` once !798 lands and never commits a copy of that revision.
- ASSUMPTION: passkeys are off (UI hidden, endpoints 404) in any process whose RP ID or origins are missing or
  invalid. Production and test get their values from `prod.ini` / `test.ini`, and other deployments from
  `PASSKEY_RP_ID` / `PASSKEY_ORIGINS`.

## Description
Lets a signed-in person add one or more passkeys (fingerprint, face, screen lock or a security key) as their
second factor, and use one after their password to finish signing in, with an authenticator code or backup code
as "Use another method". Passkeys are the recommended option wherever 2FA is offered. People who only use an
authenticator app get a calm, dismissible prompt to add one.

## Users & permissions
- roles: every signed-in user, for their own passkeys only (no admin can see or change another person's
  passkeys in the app; the staff admin site's "Reset 2FA" removes them)
- tenant_scoped: yes. Both tables carry `org_id`, plus a composite FK to `users(org_id, id)`.

## Acceptance criteria
- AC1 Enrol: a signed-in user who passes re-auth gets registration options (RP ID and name from config,
  `excludeCredentials` = their passkeys, UV `preferred`, `none` attestation). Posting a valid response stores a
  passkey with a default name, and `two_factor_enabled` becomes true. Without re-auth (no or wrong password and
  a session older than 10 minutes) the options request gets 401 `reauth_required`. If this is their first
  factor, the response carries 10 backup codes; otherwise it carries none.
- AC2 Sign in: after `/auth/login` answers `requires_2fa` for a user with a passkey, the response lists
  `methods` with `passkey` first. `POST /auth/passkey/options` (valid pending session) returns options whose
  `allowCredentials` are exactly that user's passkeys. A valid assertion to `/auth/passkey/verify` signs them in
  (session rotated, `user_id` set, `next` returned when an OAuth request is pending), updates `sign_count`,
  `last_used_at` and the backup flags, and writes `passkey_used`.
- AC3 Fallback: a user with a passkey and TOTP can still finish sign-in at `/auth/verify-2fa` with a TOTP code. A
  passkey-only user can finish with a backup code.
- AC4 Challenge: a challenge works once. Replaying a verified assertion, using an expired challenge (over
  120 s), or using a challenge issued for another user is rejected with 401, and no session is created.
  Verifying without a pending session is 401.
- AC5 Origin and RP ID: an assertion or registration whose `clientDataJSON.origin` isn't in the configured
  origins, or whose RP ID hash doesn't match the configured RP ID, is rejected. The request `Host` header never
  changes the RP ID or origins.
- AC6 Sign count: an assertion whose count is non-zero and not above the stored count is rejected. Synced passkeys
  reporting 0 against a stored 0 are accepted.
- AC7 Uniqueness: a credential id already stored (on this account, another account or another org) can't be
  enrolled again (409), and the DB has a UNIQUE constraint on `credential_id`.
- AC8 Another user's credential: an assertion made with user B's passkey can't complete user A's pending sign-in
  (401), including across orgs.
- AC9 Rate limit: `/auth/passkey/verify` uses the same limiter, rate and key as `/auth/verify-2fa` (each route keeps its own counter). Five failed second-factor
  attempts in one pending session, counting passkey and code failures together, end the pending session (the
  next attempt is 401 "sign in again").
- AC10 CSRF: every passkey POST, PATCH and DELETE without a valid `X-CSRFToken` is refused (400) when CSRF is on.
- AC11 Manage: `GET /api/core/passkeys` lists the caller's passkeys (id, name, device type, created, last used),
  never credential ids or public keys. `PATCH` renames (1-64 characters, trimmed). `DELETE` removes one.
  Another user's or another org's passkey id answers 404 for all three.
- AC12 Last factor: deleting the last remaining factor (no TOTP, last passkey) needs re-auth (the password, or for an account with no password a sign-in within 10 minutes). An
  admin under the 2FA policy is refused with 403 `two_factor_required`. Otherwise it turns 2FA off and deletes
  backup codes and remembered devices. Turning TOTP off (`/auth/2fa/disable`) while passkeys remain removes only
  TOTP and leaves 2FA on.
- AC13 Admin policy: an admin who must enrol can reach the passkey enrolment endpoints, and once a passkey is
  added `enrollment_required` is false and the rest of the app opens.
- AC14 Audit: add, rename, remove, use and failure write `log_action` rows (`passkey_added`, `passkey_renamed`,
  `passkey_removed`, `passkey_used`, `2fa_failure`), without credential ids, keys or challenges in the details.
- AC15 Recommended UI: the Settings 2FA card for a user with no 2FA shows "Passkey (recommended)" before
  "Authenticator app". For a TOTP-only user it shows a dismissible "Add a passkey" prompt that stays dismissed
  after a reload. The login modal for a user with a passkey offers "Use your passkey" first and "Use another
  method" second. No UUID or credential id appears in the rendered text.
- AC16 Config: RP ID and origins come from `[passkeys]` or `PASSKEY_RP_ID` / `PASSKEY_ORIGINS`. An origin that
  isn't https (other than `http://localhost`), whose host isn't the RP ID or a subdomain of it, or an IP-address
  RP ID, disables passkeys (`PASSKEYS_ENABLED` false), and the endpoints then answer 404.
- AC18 Endpoints and policy: blueprint `passkeys` (`list_passkeys` GET, `registration_options` POST,
  `register_passkey` POST, `rename_passkey` PATCH, `remove_passkey` DELETE under `/api/core/passkeys`) and
  blueprint `passkey_login` (`login_options` POST, `login_verify` POST under `/auth/passkey`). `access_policy`:
  `passkey_login.*` PUBLIC (they check the pending session themselves) and `passkeys.*` SIGNED_IN.
  `two_factor_policy._ALLOWED_ENDPOINTS` gains `passkeys.list_passkeys`, `passkeys.registration_options` and
  `passkeys.register_passkey`. `login_options` is limited to "10 per minute" on the pending account.
- AC19 Methods offered: `/auth/login`'s `requires_2fa` response carries `methods`: `["passkey", "code"]` when the
  user has a passkey (`code` = authenticator or backup code). With no passkey the key is left out, so the body stays
  exactly `{"requires_2fa": true}` (pinned by `test_admin_2fa_policy.py:130` and two MCP OAuth tests), and the
  page treats a missing `methods` as `["code"]`. Google sign-in's challenge
  page offers "Use your passkey" first when the user has one. A passkey completing a Google-started sign-in runs
  `validate_pending_google` and `record_google_session`, as `/auth/verify-2fa` does.
- AC20 Remember this device: `/auth/passkey/verify` with `remember_device` and a fingerprint sets the
  trusted-device cookie, as `/auth/verify-2fa` does.
- AC21 Data export: `user_passkeys` and `webauthn_challenges` are listed as security internals that are not
  exported (same treatment as `trusted_devices`).
- AC17 Staff admin site: "Reset 2FA" deletes the user's passkeys as well, and a passkey-only user counts as
  having 2FA.

## Passwordless sign-in (wb `AUTH-PASSKEYS-PASSWORDLESS`)

Brief: `.agents/tmp/briefs/passkeys-passwordless-20261208.md` in the main checkout (`.agents/tmp/` is gitignored, so
worktrees don't have it). Everything it asks for is restated in this section. Spec-critic:
`.agents/reports/passkeys/spec-critic-passwordless.md`.

Someone with a discoverable passkey signs in from `/auth/login`'s sign-in modal with no email and no password:
a "Sign in with a passkey" button, and the browser's own passkey suggestion on the email field (conditional
UI) where the browser supports it. A user-verified passkey is both factors, so the sign-in is complete.

### Assumptions
- PL-ASSUMPTION 1 (user handle): the handle stays `users.id` as 16 raw bytes. It isn't personal data, it never
  appears in the UI, and it maps to exactly one user by primary key with no scan. Every passkey registered so
  far already carries it, so no handle column and no re-keying. Rejected: a random-handle column. It would add
  a lookup table and a backfill, and an existing passkey still couldn't change its handle without
  re-registering.
- PL-ASSUMPTION 2 (no per-org switch): passwordless sign-in is open to every user who has a discoverable
  passkey, on every site with passkeys on (`PASSKEYS_ENABLED`). There is no per-org switch. Flagged in the MR.
- PL-ASSUMPTION 3 (discoverable flag): `user_passkeys.discoverable` is a new nullable boolean, filled from the
  browser's `credProps.rk` at registration (`true`/`false`; `null` when the browser doesn't report it, and for
  every passkey registered before this change). A successful passwordless sign-in proves that the passkey is
  discoverable, so it sets `true`. `credProps` is reported by the browser and isn't signed, so it only drives
  the Settings label, never an access decision. Migration `passkeys_002`, additive.
- PL-ASSUMPTION 4 (challenge table): passwordless challenges live in a new table, `webauthn_login_challenges`
  (id, challenge, created_at, expires_at, consumed_at). It has no `org_id` and no user, because no one is known
  yet. It isn't `TenantScoped`, and it holds no personal data. Rejected: making `webauthn_challenges.org_id` /
  `user_id` nullable. That would weaken the composite FK and the tenant filter on the second-factor table.
- PL-ASSUMPTION 5 (account checks): a passwordless sign-in is refused, with one generic message, unless the user
  is active (so a pending invite, which is inactive until accepted, can't sign in), the account isn't locked,
  access hasn't expired (`access_expired`), their organisation is `active`, and `two_factor_enabled` is true.
  These are the password login's checks plus Google sign-in's `assert_account_available` org-status check.
- PL-ASSUMPTION 6 (lockout): a failed assertion counts against the account (`failed_login_attempts`, a 1-minute
  lock at 5, `login_failure` audit, the same as a wrong password) only when the credential is registered to the
  user its handle names. An unknown credential, or a handle that doesn't match, counts nowhere, because the
  sender hasn't shown they hold anything of that account's. Otherwise anyone who knew a user id could lock that
  account.
- PL-ASSUMPTION 7 (re-register): a passkey with `discoverable = false` can't be used without the email and
  password. Settings offers "Set up again". This registers a replacement with `residentKey: "required"`,
  leaves the old passkey out of `excludeCredentials` so the same security key can be used, and deletes the old
  passkey in the same transaction once the new one is stored. `discoverable = null` is labelled neutrally
  ("Passwordless sign-in not confirmed yet") with no prompt.
- PL-ASSUMPTION 9 (lookup order, spec-critic G2/G6): the verify step runs in this order:
  1. Consume the challenge atomically, with one `UPDATE … WHERE consumed_at IS NULL AND expires_at > now()
     RETURNING`, so two racing requests can't both get it.
  2. Parse the assertion. Require a 16-byte user handle.
  3. Look the credential up with one `unscoped()` read by `credential_id` (`PasskeyRepository.find_by_credential`,
     the second unscoped read in the feature, after `credential_in_use`). Its `user_id` must equal the handle.
  4. Load the user by `(id, org_id)` of that passkey row, locked `FOR KEY SHARE`.
  5. Run the account checks (PL-ASSUMPTION 5). A failure here is rejected without verifying the signature, and
     it doesn't count towards lockout. A locked account stays locked, and an inactive, expired or suspended one
     can't sign in anyway.
  6. Let py_webauthn verify the assertion with `require_user_verification=True`. A failure here counts
     (PL-ASSUMPTION 6).
  7. Sign in. Clear `failed_login_attempts` and `account_locked_until`.

  Every account read and write after step 3 runs inside `tenant_scope(passkey.org_id)`.
- PL-ASSUMPTION 10 (pending sign-ins, spec-critic G7): a password sign-in waiting for its second factor in the
  same browser is revoked only after a passwordless sign-in succeeds, never on options or on a failed verify. So
  a failed passwordless attempt leaves the password+2FA fallback intact. A pending OAuth authorization request
  survives every path: `rotate_session` carries it over.
- PL-ASSUMPTION 11 (replacement binding, spec-critic G3/G4): `register/options` with `replace_passkey_id`
  validates that the id is one of the caller's passkeys. It then stores that id in the session next to the
  registration challenge id. Both are set together, in the signed session cookie, and `/register` pops both.
  `/register` re-reads the old passkey by `(org_id, user_id, id)` under the user-row lock. If it has gone (removed
  meanwhile), the new passkey is stored and nothing is deleted. Authenticators make a new credential id for every
  `create()`. If one ever returned the old id, the existing uniqueness check answers 409 `already_registered` and
  the old passkey is kept. Options without `replace_passkey_id` clear any earlier replacement binding.
- PL-ASSUMPTION 8 (rate limits): `/auth/passkey/passwordless/options` is "30 per minute" (every opening of the
  sign-in modal asks for one, and an office shares one address) and `/auth/passkey/passwordless/verify` is
  `SECOND_FACTOR_RATE_LIMIT` ("5 per minute;20 per hour") counting failed requests only, both keyed on the client
  IP. An assertion that answers a different challenge from the one consumed (a second tab) is refused without
  counting towards any account's lockout (security audit passwordless F1). No account is known before verification. Relaxed in CI/test like the other auth limits.

### Acceptance criteria
- PL1 Options: `POST /auth/passkey/passwordless/options` (no session needed, CSRF on) returns options with an
  empty `allowCredentials`, `userVerification: "required"` and the configured RP ID. It stores a challenge in
  `webauthn_login_challenges` that expires 120 s after issue, and keeps only the row id in the session. With
  passkeys off it answers 404.
- PL2 Sign in: a valid, user-verified assertion from a discoverable passkey, whose user handle is its owner's id,
  signs that user in. The session is rotated and holds `user_id`, `org_id` and `auth_stamp`, as
  `complete_two_factor_login` sets them. The request returns `next` when an OAuth request is pending. The
  passkey's `sign_count`, `last_used_at` and backup flags are updated, and `discoverable` becomes true. The
  account's `failed_login_attempts` resets to 0. It writes `passkey_used` (`passwordless: true`),
  `2fa_success` (`method: passkey`, `passwordless: true`) and `login`, and emits `user.login`. A pending
  second-factor sign-in in the same browser is revoked once the sign-in has succeeded (PL-ASSUMPTION 10).
- PL3 Single use: the same challenge can't be verified twice. A second client replaying the first client's
  session cookie and assertion gets 401 and no session. An expired challenge, or a verify with no options call
  in this session, is 401 `challenge_invalid`. A rejected assertion still uses up its challenge.
- PL4 User verification: an assertion without the UV flag is rejected (401), even with a valid signature.
- PL5 Handle and credential: each of these is rejected with 401 and the same generic message, and creates no
  session:
  - a missing user handle;
  - a handle that isn't 16 bytes or names no user;
  - a credential id that isn't registered;
  - a credential registered to a user other than the one the handle names, whether in the same org or another
    org.
- PL6 Sign count: the existing sign-in path's rule (AC6) holds. A regression is rejected and logged as
  `passkey_sign_count_regression`.
- PL7 Account state: a correct assertion is refused (401, generic message, no session) when the user is
  inactive (including a pending invite), when their access has expired, when their account is locked, when
  their organisation is suspended, or when `two_factor_enabled` is false. None of these changes
  `failed_login_attempts`. A failed passwordless attempt leaves a pending password sign-in in the same browser
  in place.
- PL8 Lockout: a rejected assertion whose credential belongs to the handle's user (bad signature, missing UV,
  sign-count regression) adds 1 to that user's `failed_login_attempts` and writes `login_failure` with
  `method: passkey`. The fifth such failure locks the account for 1 minute (`account_locked`), and a password
  login is then refused too. A rejected assertion with an unknown credential, or a credential owned by someone
  other than the handle's user, changes no account's counter.
- PL9 Policy: an administrator under the 2FA policy who signs in passwordless gets a full session
  (`/auth/me` reports `two_factor_enrollment_required` false) and isn't sent to enrolment.
- PL10 Rate limit and CSRF: the options route is limited to "30 per minute" and the verify route to
  `SECOND_FACTOR_RATE_LIMIT` (failed requests only), both keyed on the client IP. Both refuse a POST without `X-CSRFToken` (400) when
  CSRF is on. Both are `PUBLIC` in `access_policy.POLICY` and in `tenant_context.PUBLIC_ENDPOINTS`.
- PL11 Registration: new passkeys are requested with `credProps: true`. A registration whose
  `clientExtensionResults.credProps.rk` is true or false stores that in `discoverable`, and one without it
  stores null. `GET /api/core/passkeys` returns `passwordless` for each passkey: `"yes"`, `"no"` or
  `"unknown"`.
- PL12 Re-register: `POST /api/core/passkeys/register/options` with `replace_passkey_id` (one of the caller's
  own passkeys, and the same re-auth as AC1) returns options with `residentKey: "required"` and leaves that
  passkey out of `excludeCredentials`. Finishing `/register` stores the new passkey and deletes the old one in
  one transaction, and writes `passkey_added` and `passkey_removed`. Backup codes and 2FA are unchanged.
  Another user's or org's passkey id answers 404 and issues no challenge.
- PL13 Second-factor path unchanged: passkeys registered before this change (`discoverable` null) still finish
  the password-then-passkey sign-in (AC2). The second-factor options still list `allowCredentials` and use UV
  `preferred`.
- PL14 Sign-in page: when passkeys are on and the browser has WebAuthn, the sign-in modal shows "Sign in with a
  passkey" under the email and password form. The email field has `autocomplete="username webauthn"`. When
  `PublicKeyCredential.isConditionalMediationAvailable()` resolves true, the page starts a
  `mediation: "conditional"` request when the modal opens. It cancels that request before the button's own
  request, and when the modal closes. Without WebAuthn the button isn't shown and the password form works as
  before. A passkey picked from the browser's autofill and one picked through the button both go to
  `/auth/passkey/passwordless/verify`. Success closes the modal and goes to `next` or `/dashboard`, the same as
  the password path. The page's own aborts are silent: the conditional request cancelled for the button, or for
  the modal closing. A cancel by the person, a timeout or a rejected assertion shows a plain-English message in
  the modal's error box. The modal causes no sideways scroll at 375 px.
- PL15 Settings: each passkey row says "Works for passwordless sign-in" (`yes`), "Passwordless sign-in not
  confirmed yet" (`unknown`) or "No passwordless sign-in yet" (`no`), the last with a
  "Set up again" button. Re-registering happens in the existing bottom sheet. No ids appear in rendered text.
- PL16 Policy and API docs: `passkey_login.passwordless_options` and `passkey_login.passwordless_verify` are
  PUBLIC in `access_policy.POLICY` (the existing `passkey_login.*` rule) and "blocked" on the staff admin site
  (`staff_site_endpoint_registry`). They live under `/auth/`, which `docs/openapi.json` doesn't cover (it covers
  `/api/` only). The `Passkey` schema in the OpenAPI overlay gains `passwordless`. Data export lists `webauthn_login_challenges` in `NON_TENANT_TABLES` (it has no `org_id` and holds no
  business's records), so it is never exported.

## Data model
- changes: new tables `user_passkeys`, `webauthn_challenges` (columns in the plan §3). Migration
  `passkeys_001`, down_revision `merge_img_xero_heads_001`.
- destructive: no (additive; downgrade drops only the two new tables)
- passwordless (migration `passkeys_002`, chained onto main's head at build time): new nullable column
  `user_passkeys.discoverable` (boolean), and a new table `webauthn_login_challenges` (`id` uuid pk,
  `challenge` bytea, `created_at`, `expires_at`, `consumed_at`; index on `expires_at`). Additive; downgrade
  drops the table and the column. Expired rows are pruned whenever a new challenge is issued.

## External surfaces
- Browser WebAuthn API (`navigator.credentials.create/get`); no third-party service, no network call from the
  server. New dependency `webauthn==3.0.1` (BSD-3-Clause).

## Out of scope
- A separate MCP identity store or an extra step-up at consent.
- Attestation verification and authenticator allow-lists (we request `none`).

## Staff and customer portal passkeys (!827)

`AUTH-PASSKEYS-ADMIN-SITE` and `AUTH-PASSKEYS-PORTAL` use discoverable passkeys
with user verification required at both enrolment and sign-in. Both issue 120-second
database challenges, with separate signed-session keys per realm and purpose.
Registration binds to the current authenticated session. Every verification consumes
the challenge once, including on rejection. Credential counters are updated under
a row lock. Management requires the primary sign-in method within ten minutes.

- Staff enrol or remove credentials at `/passkeys` after Google sign-in. The exact
  origin and RP ID come from the configured admin Google callback. Each key belongs
  to a verified Google subject and email. A changed pairing at Google sign-in
  deletes credentials and ends sessions for the former pairing. Passkey sign-in checks
  the current email allow-list and issues an admin session with normal expiry and revocation.
  For offboarding, remove the address from the allow-list and run
  `workflow revoke-admin-credentials --email <staff-address>` to delete that address's
  keys and end its sessions before reusing the address. A passkey sign-in makes no call
  to Google to check current Workspace membership.
- Customers manage passkeys on the portal home page after password sign-in or
  invitation acceptance. Portal passkeys use the existing app RP configuration.
  Sign-in requires the producer's customer link and an exact principal, customer
  and organisation match. The portal applies its normal lockout, eligibility and
  session rules, audits enrolment and removal, and deletes keys on access revocation.
  Password sign-in remains available.
- Removing a key on either site ends the identity's other sessions and keeps the
  freshly authenticated session that performed the removal.
- Migration `site_passkeys_001` adds `admin_identities`, `admin_passkeys` and
  `contract_portal_passkeys`. Tenant data exports exclude all three tables.
  Downgrading drops both credential stores and requires re-enrolment.
- Verification lives in `tests/test_site_passkeys.py` and `tests/e2e/test_passkeys.py`.
  Chromium uses a virtual authenticator over TLS with the site's CSP enforced.

`AUTH-PASSKEYS-MCP` uses the app sign-in redirect. Passwordless and second-factor
passkeys restore the validated OAuth request with state and PKCE intact. Consent
still precedes any grant or code. See `tests/mcp_oauth/test_passkey_consent.py`.
