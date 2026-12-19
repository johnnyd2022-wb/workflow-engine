# Plan: passkeys as a second factor, and the recommended one

Task: wb `AUTH-PASSKEYS` (brief `.agents/tmp/briefs/passkeys-20261207.md`, founder request 2026-12-07:
"build passkeys as a 2fa option and recommended option in app"). One MR to `main`. Spec:
`.agents/specs/passkeys.md`. This plan records the decisions; the spec carries the acceptance criteria.

## 1. Library

- **Server:** `webauthn` (py_webauthn, Duo Labs), **pinned `==3.0.1`** (released 2026-09-25, more than two
  weeks old). Licence BSD-3-Clause (PyPI `license_expression`). Maintained: releases 2.7.1 (2026-02),
  2.8.0 (2026-06), 3.0.0 (2026-06), 3.0.1 (2026-09). New transitive deps: `cbor2`, `pyasn1`, `pyasn1-modules`,
  `pyopenssl`; `cryptography` was already a dependency. `uv audit` on the new lock: "Found no known
  vulnerabilities and no adverse project statuses in 127 packages".
  It does the full WebAuthn ceremony checks (challenge, origin, RP ID hash, user presence and verification flags,
  signature, sign-count regression) so we never hand-roll CBOR or signature checks in app code.
- **Browser:** the native WebAuthn API (`navigator.credentials.create/get`) in a small vanilla JS module,
  `app/features/passkeys/frontend/static/passkeys.js`. No framework, no CDN. It's served from our own origin,
  so the strict CSP stays intact, and any inline bootstrap carries `csp_nonce()`. The base64url ↔ ArrayBuffer
  conversion is ~20 lines in that module (we don't rely on `PublicKeyCredential.parseCreationOptionsFromJSON`,
  which Safari < 18 lacks).

## 2. Relying party per environment

The RP ID and allowed origins come from configuration, **never from the request `Host`**, so they hold behind the
Cloudflare tunnel (where the app sees an internal host) and nobody can forge them with a `Host` header.

| Environment | `ENVIRONMENT` | RP ID | Allowed origins |
|---|---|---|---|
| Production | `prod` | `biz-e.app` | `https://biz-e.app` |
| Test (`test.biz-e.app`) | `test` | `test.biz-e.app` | `https://test.biz-e.app` |
| Other deployments (`test-glass` and the like) | any | set `PASSKEY_RP_ID` | set `PASSKEY_ORIGINS` |
| Local dev | `local` | `localhost` | `https://localhost:8005`, `http://localhost:8005` |

- Source: ini section `[passkeys]` (`rp_id`, `rp_name`, `origins`, comma-separated). The env vars
  `PASSKEY_RP_ID` / `PASSKEY_ORIGINS` override the ini, for a deployment that shares an ini but has its own
  hostname. The test deployment gets its own RP ID (`test.biz-e.app`, not `biz-e.app`), so test and live
  credentials never cross.
- **Validated at start-up, fail closed:** every origin must be `https://` (or `http://localhost`), and its host
  must be the RP ID or a subdomain of it. An IP address is never a valid RP ID. If the config is missing or
  invalid, passkeys are switched **off** for that process (`PASSKEYS_ENABLED=False`, logged loudly). The UI
  then hides the option, and the endpoints answer 404. TOTP keeps working.
- Tests and the e2e server set the config directly (`app.config`), because the e2e port is ephemeral.

## 3. Model

Two tables, both `TenantScoped` (`org_id` NOT NULL), and an additive, reversible migration
`passkeys_001` chained onto `merge_img_xero_heads_001` (main's merge revision, MR !798).

**`user_passkeys`**: many per user.

| column | type | notes |
|---|---|---|
| `id` | uuid pk | API only, never shown |
| `org_id` | uuid, FK organisations | tenant |
| `user_id` | uuid | composite FK `(org_id, user_id) → users(org_id, id)` (`uq_oc_users_org_id_id`), `ON DELETE CASCADE`, so a passkey can't point at a user in another org |
| `credential_id` | bytea, **UNIQUE** (global) | a credential belongs to one account, ever |
| `public_key` | bytea | COSE key |
| `sign_count` | bigint, default 0 | |
| `transports` | jsonb list of strings | hints for `allowCredentials` |
| `aaguid` | varchar(36) | authenticator model |
| `name` | varchar(64) | the user's own name for it; default from the device type, e.g. "Passkey (synced)" |
| `device_type` | varchar(16) | `single_device` / `multi_device` (py_webauthn's value) |
| `backup_eligible`, `backed_up` | bool | BE/BS flags; refreshed on each use |
| `created_at`, `last_used_at` | timestamptz | |

**`webauthn_challenges`** holds challenges server-side. Flask sessions here are signed cookies, so a challenge
kept only in the session could be replayed by resending an old cookie.

| column | notes |
|---|---|
| `id` uuid pk, `org_id`, `user_id` (same composite FK, cascade) | |
| `purpose` | `register` / `authenticate` |
| `challenge` bytea (32 random bytes) | |
| `expires_at` | issued + **120 s** |
| `consumed_at` | set exactly once by `UPDATE … WHERE consumed_at IS NULL AND expires_at > now() RETURNING` |

Issuing a new challenge for (user, purpose) deletes that user's older rows for the purpose. Expired rows are
pruned on issue. The session holds only the challenge row's id.

**How it's reached:** through `g.current_user`, `g.current_org_id` and the pending-login session, like TOTP.
Repositories (`app/features/passkeys/repositories/`) take `org_id` explicitly and filter inline (conventions §2).
The one lookup without an org is the credential-uniqueness check at enrolment. It runs `unscoped()` and returns
only a yes/no.

**`users.two_factor_enabled`** now means "has at least one second factor", whether TOTP or a passkey. So the admin
policy (`two_factor_policy.enrollment_required`), `/auth/me`, Google sign-in's challenge and the staff admin
site's views all keep working unchanged. TOTP is "on" when `totp_secret` is set and `two_factor_enabled`.
Removing TOTP while passkeys remain keeps 2FA on. Removing the last factor turns it off.

## 4. Flows

Feature slice `app/features/passkeys/{routes,services,repositories,models,frontend}`. Routes live on their own
blueprint (`passkeys`), never in `backend.py`, and are **not** under `auth.*`: every `auth.*` endpoint is CSRF-exempt
(`app_factory.py`), and these must not be.

| Flow | Endpoints | Notes |
|---|---|---|
| **Enrol** | `POST /api/core/passkeys/register/options` → `POST /api/core/passkeys/register` | Signed in. Re-auth: the current password in the options request, **or** a session signed in within the last 10 minutes (`session["created_at"]`), so an admin sent to enrol right after signing in isn't asked twice. `excludeCredentials` lists the user's existing passkeys. If this is the user's first factor, backup codes are generated and shown once, the same as TOTP enrolment. |
| **Sign in (2nd factor)** | `POST /auth/passkey/options` → `POST /auth/passkey/verify` (blueprint `passkey_login`, so its endpoints are not `auth.*`) | Only with a valid pending-2FA session (`pending_2fa_user_id`, under 5 minutes old, same as `/auth/verify-2fa`). `allowCredentials` = that user's passkeys. Success runs the same completion as `/auth/verify-2fa`: session rotation, `generate_session`, Google sign-in revalidation, the OAuth return target, "remember this device". |
| **Login UI** | `/auth/login` returns `requires_2fa` plus `methods: ["passkey", "totp"]` (passkey first when the user has one) | The landing modal opens with "Use your passkey". "Use another method" shows the code box (TOTP or a backup code). Google sign-in's challenge page gets the same. |
| **Manage** | `GET /api/core/passkeys`, `PATCH /api/core/passkeys/<id>` (rename), `DELETE /api/core/passkeys/<id>` | The list shows name, device type ("Synced passkey" / "This device only"), created date and last used. No ids or AAGUIDs appear on screen. Removing the **last** factor needs re-auth (password), is refused for an admin while the 2FA policy applies (403 `two_factor_required`, the same rule as `/auth/2fa/disable`), and otherwise turns 2FA off with backup codes and remembered devices, exactly as `/auth/2fa/disable` does. |
| **Recommended** | Settings, "Two-factor authentication" card | With no 2FA, "Passkey (recommended)" is the primary button and "Authenticator app" the secondary. A user with TOTP only gets a calm, dismissible prompt "Add a passkey: sign in with your fingerprint, face or screen lock", stored per user in `localStorage` (dismiss key holds no ids). Admin forced enrolment (`?enroll2fa=1`) offers both, passkey first. |

Copy is plain English (no "WebAuthn", "authenticator attestation" or "RP"). Dialogs are bottom sheets
(founder rule), shot at desktop, laptop and phone in light and dark (`scripts/ui_shots.py`).

**Policy endpoint allow-list:** the passkey enrol endpoints join `two_factor_policy._ALLOWED_ENDPOINTS`, so an admin
without 2FA can enrol a passkey instead of TOTP.

## 5. Security decisions (each pinned by a test)

| Item | Decision |
|---|---|
| Challenge | 32 random bytes, a server-side row, **single use** (atomic consume), **120 s** lifetime, bound to the user the pending session names; the session holds the row id. A replayed or expired challenge, or one issued to another user, is rejected. |
| User verification | **`preferred`**, with user presence always required. Why: this is a *second* factor after the password, so the passkey supplies possession. Requiring UV would lock out security keys without a PIN and some platform setups, for no gain at AAL2. We record `user_verified` in the audit event. Passwordless login (out of scope) would need `required`. |
| Origin / RP ID | py_webauthn checks the `clientDataJSON` origin against the configured list and `rpIdHash` against the configured RP ID. A wrong origin is rejected (test). |
| Sign count | py_webauthn rejects a count that doesn't increase when either side is non-zero. Synced passkeys report 0 and 0, which is accepted. A regression is logged as `passkey_sign_count_regression` and rejected. |
| Credential uniqueness | `credential_id` has a global UNIQUE constraint. Enrolment refuses a credential already on any account (including another org's), and the DB backs it up. Sign-in only accepts credentials of the pending user in their org; another user's credential is rejected. |
| Rate limiting | `/auth/passkey/verify` uses the same limiter and key as `/auth/verify-2fa` (`_pending_2fa_rate_limit_key`, "5 per minute;20 per hour"), and shares the **same** per-pending-session failure counter (`pending_2fa_failures`): five failures across passkey and code attempts end the pending session (F6). `options` is limited per pending account too. |
| CSRF | All passkey JSON endpoints are CSRF-protected (`X-CSRFToken`). The landing page and Google challenge page already render `csrf_token()`. |
| Audit | `log_action` events `passkey_added`, `passkey_renamed`, `passkey_removed`, `passkey_used` (login), `2fa_failure` on a failed passkey, plus `emit_event` `user.passkey_added/removed`. Never logged: credential ids, public keys, challenges. |
| No ids in UI | The UI shows the user's name for the passkey, its created date and the device type. The API carries the row id (not the credential id) for rename and delete. Pinned by a test over the rendered list. |
| Tenancy | Every repo method takes `org_id`. Cross-tenant tests: org B can't list, rename or delete org A's passkey (404), and A's credential can't complete B's login. |

## 6. Policy interplay

- The admin 2FA requirement is satisfied by a passkey alone (`two_factor_enabled` true). Test in a new file,
  `tests/test_passkeys_policy.py`; `tests/test_admin_2fa_policy.py` is unchanged.
- Backup codes keep working at sign-in for a passkey-only user ("Use another method" → code box).
- Account recovery is unchanged. The staff admin site's "Reset 2FA" (`admin_site/operations.reset_two_factor`)
  now also removes passkeys, because they belong to that enrolment. Its "user has no 2FA" guard also counts
  passkeys.
- `/auth/2fa/disable` (TOTP off): if passkeys remain, only TOTP goes and 2FA stays on. Otherwise its behaviour is
  unchanged.
- Data export lists both new tables as security internals that aren't exported (same as `trusted_devices`).

## 7. Out of scope (wb follow-ups, status `todo`)

- `AUTH-PASSKEYS-PASSWORDLESS`: passwordless and username-less (discoverable) passkey sign-in. Built later; see the
  "Passwordless sign-in" section of the spec. → shipped in `b86f9759`, tests in `tests/test_passkeys_passwordless.py` (verified 2026-12-18 by findings-sweep)
- `AUTH-PASSKEYS-PORTAL`: passkeys on the contract-manufacturing customer portal. → shipped in !827 (`4806956c`), tests in `tests/test_site_passkeys.py` (verified 2026-12-18 by findings-sweep)
- `AUTH-PASSKEYS-ADMIN-SITE`: passkeys for the staff admin site's own sign-in. → shipped in !827 (`4806956c`, `a6c053de`), tests in `tests/test_site_passkeys.py` (verified 2026-12-18 by findings-sweep)
- `AUTH-PASSKEYS-MCP`: passkey step-up inside the MCP OAuth consent flow. → shipped in `ed7b855e` as passkey sign-in that returns to the original consent request (both the second-factor and passwordless paths); an extra step-up at the consent screen stays out of scope per `.agents/specs/passkeys.md`; tests in `tests/mcp_oauth/test_passkey_consent.py` (verified 2026-12-18 by findings-sweep)

None of these break. The portal and admin site don't touch `users.two_factor_enabled` or these routes. The MCP
OAuth flow signs in through `/auth/login` plus a second factor and resumes via `_add_return_target`, which the
passkey path calls too (test: sign-in with a passkey returns `next`).

## 8. Tests

- **Unit/integration** (`tests/test_passkeys_*.py`): a software authenticator (`tests/passkey_authenticator.py`,
  P-256 / ES256, `none` attestation, built with `cryptography` and `cbor2`) produces real registration and
  assertion responses, which the real py_webauthn verifies. Covers enrol, sign in, TOTP and backup-code fallback,
  replayed, expired and other-user challenges, wrong origin, wrong RP ID, sign-count regression, duplicate
  credential (same and other org), another user's credential, rename, remove, last-factor rules, admin policy,
  the five-failure limit, CSRF, audit rows, ids not in the UI, cross-tenant, and the config validation.
- **e2e** (`tests/e2e/test_passkeys.py`): Playwright Chromium with a CDP virtual authenticator
  (`WebAuthn.addVirtualAuthenticator`, internal transport, UV). Covers enrol from Settings, sign out, sign in
  with the passkey, "Use another method", the recommended ordering, and removal.
- The existing suites (`test_admin_2fa_policy.py`, the auth and 2FA tests, Google sign-in) stay green and
  unchanged.

## 9. Order of work

1. This plan (first commit). 2. Spec + spec-critic. 3. Dependency pin. 4. Models + migration (private DB
`workflow-engine-test_passkeys`, up/down/up). 5. Services + routes + tests. 6. Front end (login, Settings) +
screenshots. 7. e2e. 8. security-audit, ci-gate, OpenAPI regen. 9. MR.
