"""The browser accepts the test server's own certificate, so no request restarts over it.

A context without ``ignore_https_errors`` shows that: without the launch flag it can't open the app.
"""

import os
import threading
from pathlib import Path

import pytest
from playwright.sync_api import Error
from werkzeug.serving import make_server

pytestmark = pytest.mark.e2e


@pytest.mark.skipif(bool(os.environ.get("E2E_BASE_URL")), reason="another deployment has its own certificate")
def test_the_browser_trusts_the_test_server(browser, app_url):
    with browser.new_context(base_url=app_url) as context:
        response = context.new_page().goto("/healthcheck")
        assert response is not None and response.ok


def test_no_other_certificate_is_trusted(browser):
    """The flag names one key: a different self-signed certificate is still refused."""

    def hello(_environ, start_response):
        start_response("200 OK", [])
        return [b"hello"]

    server = make_server("127.0.0.1", 0, hello, ssl_context="adhoc")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with browser.new_context() as context, pytest.raises(Error, match="ERR_CERT"):
            context.new_page().goto(f"https://127.0.0.1:{server.server_port}/")
    finally:
        server.shutdown()


def test_every_browser_test_server_uses_the_trusted_certificate():
    """A server with a certificate of its own brings the restarts back (see ``trust_test_certificate``)."""
    here = Path(__file__)
    own = [p.name for p in here.parent.rglob("*.py") if p != here and "adhoc" in p.read_text(encoding="utf-8")]
    assert own == []
