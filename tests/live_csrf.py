"""CSRF tokens for live-server tests that drive session-authenticated, CSRF-protected routes.

Most of `/auth/*` is CSRF-exempt (app/api/app_factory.py), but 2FA management
(`auth.enroll_2fa`, `auth.enable_2fa`, `auth.disable_2fa`) is not: since the passkeys change
(3fa14dbc) a POST there without `X-CSRFToken` gets 400 "The CSRF token is missing.". Tests send
the token the way the SPA does: read the session's token, send it in the `X-CSRFToken` header.

Over HTTPS Flask-WTF also checks the Referer is same-origin (WTF_CSRF_SSL_STRICT). A browser
sends one on every same-origin fetch, so the helper sends one too: `<base_url>/settings`, the page
that drives 2FA enrolment.
"""

import requests


def csrf_headers(session: requests.Session, base_url: str) -> dict[str, str]:
    """`X-CSRFToken` and a same-origin `Referer` for a signed-in session, `{}` when not signed in.

    `GET /auth/csrf-token` needs a session, so a signed-out client gets no token and the
    protected POST is refused as signed out (401), as it would be in the browser. Fetch it right
    before each POST: signing in or completing 2FA rotates the session and its CSRF secret.
    """
    response = session.get(f"{base_url}/auth/csrf-token")
    if response.status_code != 200:
        return {}
    return {"X-CSRFToken": response.json()["csrf_token"], "Referer": f"{base_url}/settings"}
