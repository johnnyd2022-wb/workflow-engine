"""Re-seal stored secrets under the current encryption keys (``workflow rotate-encryption-keys``).

Xero OAuth tokens, pending Xero connections and 2FA backup codes are stored encrypted. To change a
key, deploy the new key with the old one as ``<NAME>_PREVIOUS`` (it still opens stored values but never
seals new ones), run this, then remove the ``_PREVIOUS`` variable.

Each stored value ends up in one of three counts:

- ``current``: the current key already opens it; it is left alone.
- ``rotated``: only a previous key opens it; it is re-sealed under the current key.
- ``unreadable``: no configured key opens it; it is left as it is. In the shared test database these
  are rows that test runs wrote under throwaway keys.

Rows are read and written as plain table rows, across every organisation (this is an operator
command), and each write is conditional on the stored value being unchanged since it was read, so a
token the Xero worker refreshes meanwhile is never overwritten.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from cryptography.fernet import InvalidToken
from sqlalchemy import Table, and_, select, update
from sqlalchemy.orm import Session

from app.core.db.models.two_factor_backup_code import TwoFactorBackupCode
from app.core.security.backup_code_encryption import BackupCodeEncryption
from app.core.security.tenant_scope import unscoped
from app.features.crm.models.xero_oauth_token import XeroOAuthToken
from app.features.crm.models.xero_pending_connection import XeroPendingConnection
from app.features.crm.services.xero_oauth_service import XeroOAuthService
from app.utils.config_loader import config


@dataclass
class RotationCount:
    current: int = 0
    rotated: int = 0
    unreadable: int = 0


@dataclass(frozen=True)
class _Sealer:
    opens_with_current_key: Callable[[str], bool]
    rotate: Callable[[str], str]  # raises InvalidToken when no configured key opens the value


def _opens(fernet) -> Callable[[str], bool]:
    def check(value: str) -> bool:
        try:
            fernet.decrypt(value.encode())
        except InvalidToken:
            return False
        return True

    return check


def _sealers() -> dict[str, _Sealer]:
    backup = BackupCodeEncryption()
    return {
        "xero": _Sealer(_opens(XeroOAuthService.fernet_for(config.xero_token_secret)), XeroOAuthService.rotate),
        "backup": _Sealer(_opens(BackupCodeEncryption.fernet_for(config.backup_code_encryption_key)), backup.rotate),
    }


# (table, encrypted columns, which key seals them)
_STORED_SECRETS: tuple[tuple[Table, tuple[str, ...], str], ...] = (
    (XeroOAuthToken.__table__, ("access_token_encrypted", "refresh_token_encrypted"), "xero"),
    (XeroPendingConnection.__table__, ("credentials_encrypted",), "xero"),
    (TwoFactorBackupCode.__table__, ("encrypted_code",), "backup"),
)


def rotate_stored_secrets(db: Session, *, dry_run: bool = False, batch_size: int = 500) -> dict[str, RotationCount]:
    """Re-seal every stored secret a previous key opens; return counts per ``table.column``."""
    sealers = _sealers()
    counts: dict[str, RotationCount] = {}
    with unscoped():
        for table, columns, kind in _STORED_SECRETS:
            sealer = sealers[kind]
            for column_name in columns:
                count = counts.setdefault(f"{table.name}.{column_name}", RotationCount())
                column = table.c[column_name]
                # nosemgrep: sqlalchemy-query-in-for-loop — one read per fixed encrypted column (four in all).
                rows = db.execute(select(table.c.id, column).order_by(table.c.id)).all()
                for start in range(0, len(rows), batch_size):
                    for row_id, value in rows[start : start + batch_size]:
                        if sealer.opens_with_current_key(value):
                            count.current += 1
                            continue
                        try:
                            resealed = sealer.rotate(value)
                        except InvalidToken:
                            count.unreadable += 1
                            continue
                        count.rotated += 1
                        if not dry_run:
                            # A per-row compare-and-set: a value changed since it was read is left alone.
                            # nosemgrep: sqlalchemy-query-in-for-loop
                            db.execute(
                                update(table)
                                .where(and_(table.c.id == row_id, column == value))
                                .values({column_name: resealed})
                            )
                    if not dry_run:
                        db.commit()
    return counts
