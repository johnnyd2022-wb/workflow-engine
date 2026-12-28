"""Database configuration and session management"""

from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

from app.core.db.site_guard import register_site_guard
from app.core.db.tenant_filter import register_tenant_filter
from app.core.db.tenant_flush_guard import register_tenant_flush_guard
from app.core.db.transfer_guard import register_transfer_guard
from app.core.db.web_timeouts import register_web_timeouts
from app.core.domain.inventory_quantity_guard import register_inventory_quantity_guard
from app.utils.backend_transport import postgres_options, postgres_url
from app.utils.config_loader import config

DATABASE_URL = postgres_url(config)

# Connection pool sizing. Each gunicorn worker process gets its own engine + pool
# (gunicorn.conf.py runs with preload_app=False), and with the gthread worker class
# every request thread can hold one connection. So the ceiling on Postgres connections
# from the app is roughly:  workers * (pool_size + max_overflow).
# Keep that comfortably under Postgres `max_connections` (default 100), leaving headroom
# for migrations, psql sessions, and any pgbouncer/replica tooling. Defaults below match
# SQLAlchemy's own (5 + 10), so this is a no-op until a deployment sets them in the
# [database] config section. pool_recycle drops connections older than 30 min to avoid
# handing out ones a load balancer / pgbouncer has already closed.
_pool_size = config.getint("database", "pool_size", fallback=5)
_max_overflow = config.getint("database", "max_overflow", fallback=10)
_pool_recycle = config.getint("database", "pool_recycle", fallback=1800)
_pool_timeout = config.getint("database", "pool_timeout", fallback=30)

# Create engine with SSL/TLS support
engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    echo=False,
    connect_args=postgres_options(config),
    pool_size=_pool_size,
    max_overflow=_max_overflow,
    pool_recycle=_pool_recycle,
    pool_timeout=_pool_timeout,
    # GL-S04: a failed statement's bound values (a recipe note, a customer's email) must not ride
    # into error text, and from there into logs, traces and error reports.
    hide_parameters=True,
)

# Create session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)

# Scoped session for thread safety
db_session = scoped_session(SessionLocal)

register_inventory_quantity_guard(engine)
register_web_timeouts(engine, config)  # 30 s statement / 10 s lock limits in web processes only
register_tenant_filter()
register_tenant_flush_guard()
register_site_guard()

from app.core.db.signin_secrets import register_signin_secrets  # noqa: E402 -- needs models loaded
from app.core.services.lot_holds import register_lot_hold_guard  # noqa: E402 -- needs models loaded

register_lot_hold_guard()
register_signin_secrets()
register_transfer_guard()


def get_db():
    """Get database session (for dependency injection)"""
    db = db_session()
    try:
        yield db
    finally:
        db.close()
