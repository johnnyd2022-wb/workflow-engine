"""API-related CLI commands"""

import os
import sys
from pathlib import Path

import click

# Add the parent directory to the path so we can import app modules
# This must be done before importing app modules
current_dir = os.path.dirname(os.path.abspath(__file__))
app_dir = os.path.dirname(current_dir)
parent_dir = os.path.dirname(app_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)
if app_dir not in sys.path:
    sys.path.insert(0, app_dir)


def get_ssl_context():
    """Get SSL context paths relative to app directory"""
    app_dir_path = Path(__file__).parent.parent
    cert_file = app_dir_path / "tls" / "app_cert.pem"
    key_file = app_dir_path / "tls" / "app_cert.key"
    return (str(cert_file), str(key_file))


@click.command()
def start():
    """Start the Flask application"""
    from app.core.db.web_timeouts import mark_web_process

    mark_web_process()
    # Import lazily so unrelated admin commands do not construct a Flask app.
    from app.app import app
    from app.utils.config_loader import config

    # Run the app using the same configuration as app.py.
    # See app/app.py's identical app.run() for why threaded=True matters here.
    app.run(host=config.host, port=config.port, debug=config.debug, ssl_context=get_ssl_context(), threaded=True)


@click.command()
@click.option("--host", default=None, help="Host to bind to (overrides config)")
@click.option("--port", default=None, type=int, help="Port to bind to (overrides config)")
@click.option("--debug/--no-debug", default=None, help="Enable/disable debug mode (overrides config)")
def serve(host, port, debug):
    """Start the Flask application with optional overrides"""
    from app.core.db.web_timeouts import mark_web_process

    mark_web_process()
    # Import lazily so unrelated admin commands do not construct a Flask app.
    from app.app import app
    from app.utils.config_loader import config

    # Use provided options or fall back to config
    host = host or config.host
    port = port or config.port
    debug = debug if debug is not None else config.debug

    app.run(host=host, port=port, debug=debug, ssl_context=get_ssl_context(), threaded=True)
