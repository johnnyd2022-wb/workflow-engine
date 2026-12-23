"""`workflow admin-db-role`: the staff admin site's own database login (app/admin_site/db_role.py)."""

import os

import click


@click.group(name="admin-db-role")
def admin_db_role() -> None:
    """Create and check the admin site's restricted database role (scripts/run_admin.sh runs both)."""


def _run(step) -> None:
    import psycopg2

    from app.admin_site.db_role import RoleError
    from app.core.db import engine

    conn = None
    try:
        conn = engine.raw_connection()
        step(conn.driver_connection)
    except RoleError as exc:
        raise click.ClickException(str(exc)) from None
    except Exception as exc:
        # Never the driver's whole text: it can quote the statement, and one of them holds the password hash.
        cause = getattr(exc, "orig", None) or exc
        detail = cause.diag.message_primary if isinstance(cause, psycopg2.Error) else None
        raise click.ClickException(detail or f"Could not sign in to the database ({type(cause).__name__}).") from None
    finally:
        if conn is not None:
            conn.close()


@admin_db_role.command(name="apply")
def apply() -> None:
    """As the database owner: create the role, set its password from ADMIN_DB_PASSWORD, reset its permissions."""
    from app.admin_site.db_role import ROLE, apply_role

    password = os.getenv("ADMIN_DB_PASSWORD", "")
    if not password:
        raise click.ClickException("Set ADMIN_DB_PASSWORD (scripts/run_admin.sh does).")
    _run(lambda conn: apply_role(conn, password))
    click.echo(f"{ROLE} is ready.")


@admin_db_role.command(name="check")
def check() -> None:
    """As the admin site: confirm it signs in as the restricted role with every permission it needs."""
    from app.admin_site.db_role import ROLE, require_restricted_role

    _run(require_restricted_role)
    click.echo(f"Signed in as {ROLE}.")
