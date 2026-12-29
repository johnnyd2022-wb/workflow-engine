"""`workflow admin-db-role`: the staff admin site's own database login (app/admin_site/db_role.py)."""

import os

import click

from app.admin_site.db_role import ROLE, ROLES


@click.group(name="admin-db-role")
def admin_db_role() -> None:
    """Create, check and switch off the admin site's restricted database logins (scripts/run_admin.sh runs these)."""


def _run(step):
    import psycopg2

    from app.admin_site.db_role import RoleError
    from app.core.db import engine

    conn = None
    try:
        conn = engine.raw_connection()
        return step(conn.driver_connection)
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
@click.option("--role", type=click.Choice(ROLES), default=ROLE, show_default=True)
def apply(role: str) -> None:
    """As the database owner: create a login, set its password from ADMIN_DB_PASSWORD, reset its permissions."""
    from app.admin_site.db_role import apply_role

    password = os.getenv("ADMIN_DB_PASSWORD", "")
    if not password:
        raise click.ClickException("Set ADMIN_DB_PASSWORD (scripts/run_admin.sh does).")
    _run(lambda conn: apply_role(conn, password, role))
    click.echo(f"{role} is ready.")


@admin_db_role.command(name="check")
def check() -> None:
    """As the admin site: confirm it signs in as the restricted role with every permission it needs."""
    from app.admin_site.db_role import require_restricted_role

    click.echo(f"Signed in as {_run(require_restricted_role)}.")


@admin_db_role.command(name="retire")
@click.option("--role", type=click.Choice(ROLES), required=True)
def retire(role: str) -> None:
    """As the database owner: switch off the login the site has moved away from. The site must not be using it."""
    from app.admin_site.db_role import retire_role

    _run(lambda conn: retire_role(conn, role))
    click.echo(f"{role} is switched off.")
