"""``workflow rotate-encryption-keys``: re-seal stored Xero tokens and 2FA backup codes under the current keys."""

from __future__ import annotations

import click

from app.core.db import db_session
from app.core.security.key_rotation import rotate_stored_secrets


@click.command("rotate-encryption-keys")
@click.option("--dry-run", is_flag=True, help="Count what would change and write nothing.")
def rotate_encryption_keys(dry_run: bool) -> None:
    """Re-seal stored Xero tokens and 2FA backup codes under the current keys.

    Run it after deploying a new XERO_TOKEN_ENCRYPTION_KEY or BACKUP_CODE_ENCRYPTION_KEY with the old
    value set as XERO_TOKEN_ENCRYPTION_KEY_PREVIOUS / BACKUP_CODE_ENCRYPTION_KEY_PREVIOUS. When a run
    reports nothing left to rotate, remove the _PREVIOUS variables. Values no configured key opens are
    counted as unreadable and left alone. It never prints a key or a stored value.
    """
    db = db_session()
    try:
        counts = rotate_stored_secrets(db, dry_run=dry_run)
    finally:
        db.close()
    verb = "would re-seal" if dry_run else "re-sealed"
    for name, count in counts.items():
        click.echo(
            f"{name:<48} current {count.current:>6}  {verb} {count.rotated:>6}  unreadable {count.unreadable:>6}"
        )
    if any(count.unreadable for count in counts.values()):
        click.echo("Unreadable values were left as they are (in the shared test database: rows test runs wrote).")
