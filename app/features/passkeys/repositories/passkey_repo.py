"""Queries on ``user_passkeys``. Every method takes ``org_id`` and filters on it inline (conventions §2)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.security.tenant_scope import unscoped
from app.features.passkeys.models.user_passkey import UserPasskey


class PasskeyRepository:
    def __init__(self, db: Session):
        self.db = db

    def list_for_user(self, org_id: UUID, user_id: UUID) -> list[UserPasskey]:
        return (
            self.db.query(UserPasskey)
            .filter(UserPasskey.org_id == org_id, UserPasskey.user_id == user_id)
            .order_by(UserPasskey.created_at, UserPasskey.id)
            .all()
        )

    def count_for_user(self, org_id: UUID, user_id: UUID) -> int:
        return (
            self.db.query(func.count(UserPasskey.id))
            .filter(UserPasskey.org_id == org_id, UserPasskey.user_id == user_id)
            .scalar()
        )

    def get_for_user(self, org_id: UUID, user_id: UUID, passkey_id: UUID) -> UserPasskey | None:
        return (
            self.db.query(UserPasskey)
            .filter(UserPasskey.id == passkey_id, UserPasskey.org_id == org_id, UserPasskey.user_id == user_id)
            .first()
        )

    def get_by_credential_for_user(self, org_id: UUID, user_id: UUID, credential_id: bytes) -> UserPasskey | None:
        return (
            self.db.query(UserPasskey)
            .filter(
                UserPasskey.credential_id == credential_id,
                UserPasskey.org_id == org_id,
                UserPasskey.user_id == user_id,
            )
            .first()
        )

    def credential_in_use(self, credential_id: bytes) -> bool:
        """Whether any account, in any org, already holds this credential.

        The one unscoped read in this feature: uniqueness is global by design (a credential belongs to
        one account, ever), and the answer is a yes/no that reveals nothing else.
        """
        with unscoped():
            return self.db.query(UserPasskey.id).filter(UserPasskey.credential_id == credential_id).first() is not None

    def find_by_credential(self, credential_id: bytes) -> UserPasskey | None:
        """The passkey holding this credential, in any org: passwordless sign-in, before anyone is known.

        Unscoped by necessity, like a lookup by secret (conventions §8): the caller checks the row against the
        user handle the authenticator signed, then works inside ``tenant_scope(row.org_id)``.
        """
        with unscoped():
            return self.db.query(UserPasskey).filter(UserPasskey.credential_id == credential_id).one_or_none()

    def store_passkey(self, passkey: UserPasskey) -> UserPasskey:
        self.db.add(passkey)
        self.db.flush()
        return passkey

    def delete(self, passkey: UserPasskey) -> None:
        self.db.delete(passkey)
        self.db.flush()

    def delete_all_for_user(self, org_id: UUID, user_id: UUID) -> int:
        return (
            self.db.query(UserPasskey)
            .filter(UserPasskey.org_id == org_id, UserPasskey.user_id == user_id)
            .delete(synchronize_session=False)
        )
