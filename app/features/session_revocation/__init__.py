"""Server-side revocation of signed-in sessions (wb FLAKE-LOGOUT-E2E).

The session is a signed cookie (Flask's ``SecureCookieSessionInterface``), so clearing it on
logout only deletes the browser's copy. Any copy taken before logout is still a valid
signature. A request that was already in flight when the person signed out writes that copy
back (``update_session_activity`` re-saves the session on every signed-in response), and a
captured cookie would keep working for its full lifetime. Each signed-in session therefore
carries a random id (``sid``); logout records it here, and ``tenant_context`` ends any
session whose id is recorded.
"""
