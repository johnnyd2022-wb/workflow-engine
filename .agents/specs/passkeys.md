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
  personal data). Rejected: a new random-handle column, because discoverable login is out of scope.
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

## Data model
- changes: new tables `user_passkeys`, `webauthn_challenges` (columns in the plan §3). Migration
  `passkeys_001`, down_revision `merge_img_xero_heads_001`.
- destructive: no (additive; downgrade drops only the two new tables)

## External surfaces
- Browser WebAuthn API (`navigator.credentials.create/get`); no third-party service, no network call from the
  server. New dependency `webauthn==3.0.1` (BSD-3-Clause).

## Out of scope
- Passwordless and username-less (discoverable) passkey sign-in (wb `AUTH-PASSKEYS-PASSWORDLESS`).
- Passkeys on the contract-manufacturing portal (`AUTH-PASSKEYS-PORTAL`) and on the staff admin site's own sign-in
  (`AUTH-PASSKEYS-ADMIN-SITE`).
- Passkey step-up inside the MCP OAuth flows (`AUTH-PASSKEYS-MCP`).
- Attestation verification and authenticator allow-lists (we request `none`).
