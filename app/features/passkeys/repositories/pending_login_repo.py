"""Persistence for the second-factor attempt shared by codes and passkeys."""

from app.features.passkeys.models.pending_login import PendingTwoFactorLogin


class PendingLoginRepository:
    def __init__(self, db):
        self.db = db

    def issue(self, org_id, user_id, now, expires_at):
        self.db.query(PendingTwoFactorLogin).filter(
            PendingTwoFactorLogin.org_id == org_id,
            PendingTwoFactorLogin.expires_at <= now,
        ).delete(synchronize_session=False)
        pending = PendingTwoFactorLogin(org_id=org_id, user_id=user_id, expires_at=expires_at)
        self.db.add(pending)
        self.db.flush()
        return pending

    def for_verification(self, org_id, user_id, login_id):
        return (
            self.db.query(PendingTwoFactorLogin)
            .filter(
                PendingTwoFactorLogin.id == login_id,
                PendingTwoFactorLogin.org_id == org_id,
                PendingTwoFactorLogin.user_id == user_id,
            )
            .populate_existing()
            .with_for_update()
            .one_or_none()
        )

    def revoke(self, org_id, user_id, login_id):
        self.db.query(PendingTwoFactorLogin).filter(
            PendingTwoFactorLogin.id == login_id,
            PendingTwoFactorLogin.org_id == org_id,
            PendingTwoFactorLogin.user_id == user_id,
        ).delete(synchronize_session=False)
