# SECURITY: passkeys
date: 2026-12-07
invoked_as: chain stage (read-only grader; nothing patched)
diff: `git diff origin/main...HEAD` (HEAD 36ba5fd7)
verdict: findings-open
scanned: semgrep(p/python + p/flask + p/owasp-top-ten + .semgrep/ on the 35 changed .py/.js/.html files: 5 findings, all false positives, 4 of them in the BLOCKING `.semgrep/rules/` CI set), gitleaks(0, 4 commits origin/main..HEAD), uv-audit(0 vulnerabilities, 127 packages incl. webauthn 3.0.1, cbor2, pyasn1, pyopenssl)
manual_checklist: 7/7 completed
raw outputs: semgrep.json, gitleaks.json, uv-audit.json in this folder

## Findings

### F1 [fix, HIGH for the pipeline / no runtime risk] the blocking `semgrep` CI job will fail
- `app/features/passkeys/routes/login_routes.py:50` and `:83` — `route-missing-requires-auth` on `login_options` / `login_verify` → resolved in the passkeys MR: scoped `nosemgrep` with a reason on each public second-factor route (`login_routes.py:65`, `:101`, plus the passwordless pair at `:160`, `:189`) (verified 2026-12-18 by findings-sweep)
- `app/features/passkeys/frontend/static/passkeys.js:81` — `raw-fetch-post` → resolved in the passkeys MR: scoped `nosemgrep` at `passkeys.js:81` (verified 2026-12-18 by findings-sweep)
- `app/features/passkeys/frontend/static/passkeys-settings.js:75` — `innerhtml-string-concat` → resolved in the passkeys MR by the "or" fix below: the key icon is built with `createElementNS`, no `innerHTML` and no suppression (verified 2026-12-18 by findings-sweep)

Evidence: the CI job (`.gitlab-ci.yml:700`, `semgrep --config .semgrep/rules/ app/ bize_mcp/ --include="*.py" --include="*.js" --error`, `allow_failure: false`) reproduced locally on the changed files exits 1 with exactly these 4 results.
All four are false positives on reading:
- the two login routes are deliberately PUBLIC (`passkey_login.*` in `access_policy.POLICY`, both endpoints in `tenant_context.PUBLIC_ENDPOINTS`) and each one calls `load_pending_two_factor_user` before anything else; (resolved in the passkeys MR: the suppressions are in place) (verified 2026-12-18 by findings-sweep)
- `passkeys.js:81` sends `X-CSRFToken` explicitly; (resolved in the passkeys MR: still true at `passkeys.js:87`) (verified 2026-12-18 by findings-sweep)
- `passkeys-settings.js:75` concatenates only the module constant `KEY_ICON`. (resolved in the passkeys MR: the code builds the icon with `createElementNS`) (verified 2026-12-18 by findings-sweep)

Fix: add scoped suppressions with a justification, as the existing code does (`app/features/google_sign_in/routes.py:93`, `app/features/inventory/frontend/js/inventory-adjust.js:170`):
`# Deliberately public second-factor step; classified PUBLIC in POLICY, gated by load_pending_two_factor_user.` plus `# nosemgrep: route-missing-requires-auth` above each route; `// nosemgrep: raw-fetch-post -- X-CSRFToken sent in headers below`; `// nosemgrep: innerhtml-string-concat -- KEY_ICON is a module constant`. (Or build the SVG with `createElementNS` and drop the last suppression.)
rule_added: none (an existing rule fired correctly)

### F2 [fix, MEDIUM] an authenticator-app seed is written to the client-readable session cookie
`app/api/routes/auth_routes.py:1246` (`enroll_2fa`, passkey-only branch) keeps `pending_totp_secret` in `session`. Production uses Flask's default `SecureCookieSessionInterface` (only the `test` environment swaps it, `app/api/app_factory.py:99`), which **signs but does not encrypt**: the cookie is base64(zlib(JSON)), so anyone who reads it can decode it without the key. Once `/auth/2fa/enable` confirms the secret, the same value becomes the account's live, long-lived TOTP seed (`_enable_totp_alongside_passkey`, `user.totp_secret = secret`).
Exploit scenario: any copy of the cookie taken during the up-to-10-minute enrolment window (a TLS-terminating proxy or debug log that records Cookie headers, a browser profile or cookie-export on a shared machine, a HAR file attached to a support ticket) yields the seed. Unlike the session itself, the seed does not die at logout or session expiry: the holder can generate valid codes for this account indefinitely, so they only need the password (phished or reused) to sign in with full 2FA.
Every other path in the app keeps the unconfirmed seed server-side (on the user row); this is the only one that puts a long-lived credential into the cookie.
Fix: store the pending seed server-side, e.g. a `pending_totp_secret` + `pending_totp_secret_at` column pair on `users` (not read by `totp_active`), or a short-lived row in a server table like `webauthn_challenges`, keeping only an id in the session. The interim alternative is to encrypt it with a server-held key before putting it in the session.
rule_added: none. A rule like "`session[...] = ...` where the value comes from `pyotp.random_base32()`" is mechanically detectable; recommend adding it to `.semgrep/rules/learned.yml` alongside the fix (bize-totp-secret-in-session), with vulnerable/fixed fixtures.

### F3 [fix, LOW] the "remove the last factor" guard can be raced (check, then delete, with no lock)
`app/features/passkeys/routes/manage_routes.py:265` (`last_factor = factors.is_last_factor(db, user)`) → `:282` (delete); `app/features/passkeys/services/factors.py:55`. Nothing locks the user row or re-checks the count after the delete.
Scenario A: a user with two passkeys and no TOTP sends two concurrent `DELETE /api/core/passkeys/<id>` requests, one for each passkey. Both see `count = 2`, so neither is the "last factor". Both delete and commit (READ COMMITTED), and neither asks for the password.
Scenario B: a user with TOTP and one passkey sends `DELETE` for the passkey alongside `POST /auth/2fa/disable`. The DELETE sees TOTP still active; `/2fa/disable` sees a passkey still there (`auth_routes.py:1439`) and takes `_disable_totp_keep_passkeys`.
Either way the account ends with `two_factor_enabled = true`, no passkey and no TOTP, and only the backup codes left. The password re-auth (AC12) and the administrator refusal (`two_factor_required`, 403) were never applied.
Impact: this is not a 2FA bypass, because sign-in still demands a second factor. But someone holding a stolen session can, with no password, strand the victim on backup codes alone (a lock-out). An administrator can also end up in a state the policy was meant to refuse.
Fix: take `SELECT ... FOR UPDATE` on the user row (`db.query(User).filter_by(id=user.id).with_for_update().one()`) at the start of `remove_passkey` and `_disable_totp_keep_passkeys`, before counting factors. Or re-count after the delete, inside the same transaction, and roll back if no factor remains and the re-auth or policy checks were skipped.
rule_added: none (a check-then-act race is not pattern-detectable)

### F4 [fix, LOW] adding an authenticator app to a passkey-protected account needs no re-auth, but adding a passkey does
`app/api/routes/auth_routes.py:1226`/`1243-1250` (`enroll_2fa` passkey-only branch) and `_enable_totp_alongside_passkey`. Adding a passkey requires the password or a sign-in within the last 10 minutes (`manage_routes.py:151`, AC1). Adding a TOTP factor to the same account, which already has 2FA, only requires a session.
Scenario: an attacker with a stolen session (outside the 10-minute window) cannot plant a passkey, but can plant their own authenticator app. With the password learned later (phish or reuse), they sign in through their own second factor indefinitely, and the victim's passkey is never challenged.
Related (spec-accepted, noted for the record): removing a non-last passkey (`manage_routes.py:265-282`) and `/auth/2fa/disable` when passkeys remain (`auth_routes.py:1439`) need no re-auth, so a session holder can strip all but one factor.
Fix: apply `_password_ok(...) or _signed_in_recently()` to the passkey-only branch of `/auth/2fa/enroll` (or `/enable`), the same rule as passkey enrolment.

### F5 [fix, LOW] the comment and spec claim a shared rate-limit counter that does not exist
`app/api/routes/auth_routes.py:148` ("same key, same counter") and the `login_routes.py` docstring. Spec AC9 says "uses the `/auth/verify-2fa` limiter and key". Flask-Limiter's per-route `limit()` buckets by endpoint (`flask_limiter/wrappers.py:126 scope_for` → `scope = endpoint` unless `shared`). So `/auth/verify-2fa` and `/auth/passkey/verify` each allow 5/min and 20/h per pending account, and the counters are independent.
Security impact today: nil for TOTP brute force, because passkey attempts cannot guess a code. The F6 session counter (`pending_2fa_failures`) *is* shared, and `test_ac9_five_wrong_second_factors_of_either_kind_end_the_pending_sign_in` proves that. The risk is that the next person reads the comment as a guarantee.
Fix: either wrap both in `limiter.shared_limit(SECOND_FACTOR_RATE_LIMIT, scope="second-factor", key_func=_pending_2fa_rate_limit_key)`, or correct the comment and AC9 to "same limit and key, separate per-route counters; the F6 counter is shared". `test_ac9_passkey_routes_are_limited_on_the_pending_account` checks only `key_func`, so it would pass either way.

### F6 [fix, LOW] the re-auth password check is a low-rate password oracle for a session holder
`manage_routes.py:140/151` (`register/options`) and `:250/275` (`DELETE`): a wrong password returns 401 `reauth_required`, limited only by `10 per minute` per user on each route, which comes to about 1,200 guesses an hour across the two. That is softer than the `5 per minute` that `google_auth.unlink` and `set_password` use for the same "confirm your password" act. It is audited (`passkey_reauth_failed`), but nothing locks or alerts.
Fix: lower these to `5 per minute;20 per hour`, keyed on the user, and share the bucket (`shared_limit`) across both password-confirming passkey routes.

## Informational (no action needed in this MR)
- I1 (pre-existing, not introduced here): F6 keeps `pending_2fa_failures` in the client-side signed cookie. Replaying an earlier cookie resets the counter. The server-side limiter (5/min, 20/h per pending account) remains the real bound. This diff extends F6 to passkeys correctly, but it inherits that weakness.
- I2: `rename_passkey` (`manage_routes.py:224`) has no rate limit. It is a cheap authenticated write limited to the caller's own rows, so this is harmless.
- I3: a sign-count regression (`passkey_service.py`, `passkey_sign_count_regression`) only goes to the structured log and the generic `2fa_failure` audit row. A possible cloned authenticator would be easier to act on as its own `log_action`/`emit_event` (e.g. `passkey_sign_count_regression`) visible to org admins.
- I4: a second `/auth/passkey/options` for the same user deletes the first pending challenge (`ChallengeRepository.replace` by purpose). Someone who already has the password can therefore keep cancelling the victim's own in-flight passkey step. They cannot complete it, so this is a nuisance only.

## Attempted but clean
- **Tenant isolation**: every `PasskeyRepository`/`ChallengeRepository` method takes `org_id` and filters inline. The only exception is `credential_in_use`, which is deliberately global under `unscoped()` and returns a bare bool. `consume()` binds id, org, user, purpose, unconsumed and unexpired in one `UPDATE ... RETURNING`, so a challenge is single-use and race-safe. Assertion lookup is `get_by_credential_for_user(org, user, raw_id)`, so another account's or another org's credential never matches (AC8). The pending-login phase runs under `tenant_scope(user.org_id)`. Manage routes use `g.current_org_id` plus `user.id`, and a foreign id returns 404, never 403. The composite FK `(user_id, org_id)` and the `UNIQUE(credential_id)` backstop are both present. `data_export` excludes both tables. `admin_site.reset_two_factor` deletes passkeys with `org.id`. `_pending_user_has_passkey` filters by the pending user's org.
- **Auth on routes**: `passkeys.*` is SIGNED_IN and every route has `@requires_auth`. `passkey_login.*` is PUBLIC, but both views gate on `load_pending_two_factor_user`, which checks expiry, a vanished user, 2FA off, and a revoked Google link. `two_factor_policy._ALLOWED_ENDPOINTS` adds only list, registration options and register, not delete or rename. Bearer (`bza_`) tokens cannot reach any passkey route: they are write methods, or the routes are not in the MCP overlay catalogue.
- **CSRF**: neither blueprint starts with `auth.`, so the `app_factory.py:657` exemption loop skips them. `test_ac10` proves 400 without a token. Both JS clients send `X-CSRFToken`, and `referrerPolicy: 'same-origin'` satisfies Flask-WTF's strict Referer check on HTTPS.
- **RP ID and origins**: these come only from the ini or `PASSKEY_RP_ID`/`PASSKEY_ORIGINS` (`config.py`), validated (https only, except `http://localhost`; each origin must sit on the RP ID; no IPs) and fail-closed. `request.host` is never read. prod.ini sets `biz-e.app`, matching the other prod URLs.
- **Ceremony checks**: py_webauthn verifies the challenge, origin, RP ID hash, UP and signature. A sign count that does not go up is refused, except 0/0. Credential JSON is size-capped and rebuilt from a closed pydantic shape. A rejected assertion still burns its challenge (commit before `reject_second_factor`), and the challenge id is popped from the session before verification.
- **Session handling**: `complete_two_factor_login` rotates the session before establishing it (fixation). A trusted device is never minted after a backup code. Passkey login writes the `2fa_success` record with method passkey, plus `passkey_used`.
- **auth_routes refactor**: `verify_two_factor` behaviour is unchanged: the same expiry, user and 2FA-enabled checks, the Google re-validation, and the trusted-device rules all moved into shared helpers. `disable_2fa` with passkeys left removes only TOTP and leaves backup codes and devices. Without passkeys the original path, with the admin-policy check, still runs.
- **Admin 2FA policy**: a first passkey sets `two_factor_enabled`, clears any unconfirmed TOTP secret and issues backup codes. Removing the last factor is refused with 403 for a policy-bound admin (apart from the F3 race).
- **Audit and leakage**: the `log_action` rows for added, renamed, removed, used, reauth_failed and 2fa_failure{method} hold no credential id, key or challenge. `serialize()` returns only id, name, device type, label and dates. The passkey row id lives in `data-passkey-id`, never in visible text.
- **XSS**: `passkeys.js`, `passkeys-settings.js`, and the `landing.html` and `google_sign_in.html` additions set server or user strings only with `textContent`. The only `innerHTML` is a constant SVG. The CSRF token goes through `|tojson`, and the redirect targets are limited to the relative `/oauth/authorize?` prefix or `/dashboard`. `passkeys_card.html` interpolates no data.
- **Secrets and dependencies**: gitleaks found nothing in the 4 branch commits. uv audit reports 0 vulnerabilities, with webauthn 3.0.1 and its transitive cbor2, pyasn1 and pyopenssl locked.

## Scanner triage (false positives, need scoped suppression; see F1)
- `route-missing-requires-auth` ×2 (login_routes.py:50, :83): public by design, gated on the pending session
- `raw-fetch-post` (passkeys.js:81): sends `X-CSRFToken`
- `innerhtml-string-concat` (passkeys-settings.js:75): constant SVG
- `sqlalchemy-query-in-for-loop` (tests/test_passkeys.py:79): test helper, not in the CI rule path (`app/ bize_mcp/` only)
- semgrep parse errors: `google_sign_in/routes.py:46` (a PEP 695 / subscript syntax the bundled parser rejects) and partial Jinja parsing of `settings.html`, so those two files were only partly scanned by the registry packs. The manual pass covered them.

## not_verified
- The F3 race is from code reading (no row lock; separate count and delete statements under READ COMMITTED). I did not reproduce it with concurrent requests.
- The F2 cookie decoding is from Flask's documented `SecureCookieSessionInterface` (signed, not encrypted) and the absence of any other session interface outside `test`. I did not decode a live production cookie.
- `finding_history.py record` was not run: as a read-only stage I left the history store for the caller.
- Baseline: `PYTEST_XDIST_WORKER=passkeys TZ=UTC env -u ENVIRONMENT uv run pytest tests/test_passkeys.py` gave 54 passed on the private DB. None of F2 to F6 is covered by an existing test.
