"""Finish a Google or Xero sign-in inside the phone app that started it.

Google won't sign anyone in inside an app's embedded browser, so the phone app opens Google and Xero
in the phone's own browser. They come back to a Biz-E address in that browser, which has no session:
the state, nonce and PKCE verifier are in the app's. So the app's flows mark their OAuth ``state``,
and the browser answers a marked return with a page that opens the same address in the app, where the
ordinary callback route checks everything as usual.

The browser already holds the one-time code, as in any OAuth return. Google's is useless without the
app's session (PKCE, nonce). Xero's flow has only ``state``, which stops someone else's answer being
accepted here but does not tie the code to the app, so the page is never cached and sends no referrer. The address names the app's package, so another app can't claim it.
"""

import re
from urllib.parse import urlencode

from flask import Blueprint, make_response, render_template, request

# Registered before the session and access hooks (app_factory): the browser that comes back is signed out.
hand_back_bp = Blueprint("phone_app", __name__, template_folder="frontend")

# The mark on the state => the app it belongs to (applicationId, android/app/build.gradle).
APPS = {"app": "nz.bize.app", "test": "nz.bize.app.staging", "lab": "nz.bize.app.lab"}
RETURN_PATHS = frozenset({"/auth/google/callback", "/crm/xero/callback"})
_AGENT = re.compile(r" BizEApp/[0-9.]+ \(([a-z.]+)\)$")
_STATE = re.compile(r"[A-Za-z0-9_-]{43}(?:\.(" + "|".join(APPS) + r"))?")


def _calling_app() -> str | None:
    found = _AGENT.search(request.headers.get("User-Agent", ""))
    return found[1] if found else None


def mark_state(state: str) -> str:
    """The state to send to the provider: marked when the phone app is asking, else unchanged."""
    package = _calling_app()
    return next((f"{state}.{mark}" for mark, name in APPS.items() if name == package), state)


def is_state(value: str) -> bool:
    """A state made by ``token_urlsafe(32)``, marked or not."""
    return _STATE.fullmatch(value) is not None


@hand_back_bp.before_app_request
def _hand_back():
    if request.method != "GET" or request.path not in RETURN_PATHS or _calling_app():
        return None
    found = _STATE.fullmatch(request.args.get("state", ""))
    if not found or not found[1]:
        return None
    # urlencode also escapes '#' and ';', which would end the address or add to its Intent part.
    address = f"intent://finish{request.path}?{urlencode(list(request.args.items(multi=True)))}"
    page = render_template(
        "phone_app/hand_back.html", address=f"{address}#Intent;scheme=bize;package={APPS[found[1]]};end"
    )
    response = make_response(page)
    response.headers["Cache-Control"] = "no-store"
    return response
