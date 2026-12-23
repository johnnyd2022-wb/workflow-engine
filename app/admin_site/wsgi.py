"""Gunicorn entry point: `gunicorn --config gunicorn.admin.conf.py app.admin_site.wsgi:app`."""

from app.admin_site.app_factory import create_admin_app
from app.admin_site.db_role import require_restricted_role
from app.core.db import engine
from app.utils.config_loader import config

if config.environment != "local":
    # Never serve staff pages with the customer app's database access (WB ADMIN-DB-ROLE).
    # scripts/run_admin.sh has already checked this image before it stopped the previous site.
    _connection = engine.raw_connection()
    try:
        require_restricted_role(_connection.driver_connection)
    finally:
        _connection.close()

app = create_admin_app()
