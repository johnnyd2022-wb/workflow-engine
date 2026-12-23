"""biz-e on a phone's home screen without an app store: its own icon, opening without the browser's bars.

An iPhone reads the manifest and the tags in ``home_screen.html`` from the page someone is on when they
choose Add to Home Screen, so both the app's pages and the signed-out landing page carry them.
"""

from flask import Blueprint, jsonify, url_for

from app.features.phone_app.hand_back import calling_app
from app.utils.config_loader import config

home_screen_bp = Blueprint(
    "home_screen", __name__, template_folder="frontend", static_folder="static", static_url_path="/home-screen"
)


def app_name() -> str:
    """The name under the icon. The test site says so: people may have both on one phone."""
    return "biz-e" if config.environment == "production" else "biz-e test"


@home_screen_bp.app_context_processor
def _names():
    return {"home_screen_name": app_name, "in_phone_app": calling_app}


# Public on purpose: a phone fetches it before anyone signs in, and it holds only the app's name and icons.
@home_screen_bp.route("/manifest.webmanifest")  # nosemgrep: route-missing-requires-auth
def serve_manifest():
    """The web app manifest: name, icons, and that it opens full screen."""

    def icon(filename, size, purpose="any"):
        address = url_for("home_screen.static", filename=filename)
        return {"src": address, "sizes": f"{size}x{size}", "type": "image/png", "purpose": purpose}

    response = jsonify(
        id="/",
        name=app_name(),
        short_name=app_name(),
        start_url="/",
        scope="/",
        display="standalone",
        background_color="#0B1220",
        theme_color="#1E2A3E",
        icons=[
            icon("icon-192.png", 192),
            icon("icon-512.png", 512),
            icon("icon-maskable-512.png", 512, "maskable"),
        ],
    )
    response.mimetype = "application/manifest+json"
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response
