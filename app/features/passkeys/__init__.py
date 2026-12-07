"""Passkeys (WebAuthn) as a second factor, the recommended one (wb AUTH-PASSKEYS).

Plan: ``.agents/plans/passkeys.md``. Spec: ``.agents/specs/passkeys.md``.

- ``config.py``                  relying party (RP ID, origins) from the ini or environment, validated, fail closed
- ``models/``                    ``UserPasskey`` (many per user) and ``WebAuthnChallenge`` (server-side, single use)
- ``repositories/``              org-scoped queries; the one unscoped read is the credential-uniqueness check
- ``services/passkey_service.py`` the ceremonies, wrapped round py_webauthn; no Flask imports
- ``services/factors.py``        what "two-factor on" means once a passkey can be a factor
- ``routes/manage_routes.py``    ``/api/core/passkeys``: enrol, list, rename, remove (signed in)
- ``routes/login_routes.py``     ``/auth/passkey``: the second factor at sign-in (pending-2FA session)
"""
