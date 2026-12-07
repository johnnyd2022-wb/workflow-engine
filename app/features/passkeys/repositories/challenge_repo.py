"""Queries on ``webauthn_challenges``: issue one, and consume it exactly once."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from app.features.passkeys.models.challenge import WebAuthnChallenge


class ChallengeRepository:
    def __init__(self, db: Session):
        self.db = db

    def issue_challenge(
        self, org_id: UUID, user_id: UUID, purpose: str, challenge: bytes, now: datetime, expires_at: datetime
    ) -> WebAuthnChallenge:
        """Store a new challenge for (user, purpose), dropping that user's older ones for the purpose
        and any of theirs that have expired or been used."""
        self.db.query(WebAuthnChallenge).filter(
            WebAuthnChallenge.org_id == org_id,
            WebAuthnChallenge.user_id == user_id,
            or_(
                WebAuthnChallenge.purpose == purpose,
                WebAuthnChallenge.expires_at <= now,
                WebAuthnChallenge.consumed_at.isnot(None),
            ),
        ).delete(synchronize_session=False)
        row = WebAuthnChallenge(
            org_id=org_id, user_id=user_id, purpose=purpose, challenge=challenge, created_at=now, expires_at=expires_at
        )
        self.db.add(row)
        self.db.flush()
        return row

    def consume(self, org_id: UUID, user_id: UUID, challenge_id: UUID, purpose: str, now: datetime) -> bytes | None:
        """The challenge's bytes if it is this user's, for this purpose, unexpired and unused; it is marked
        used in the same statement, so two requests racing with one challenge cannot both get it."""
        stmt = (
            update(WebAuthnChallenge)
            .where(
                WebAuthnChallenge.id == challenge_id,
                WebAuthnChallenge.org_id == org_id,
                WebAuthnChallenge.user_id == user_id,
                WebAuthnChallenge.purpose == purpose,
                WebAuthnChallenge.consumed_at.is_(None),
                WebAuthnChallenge.expires_at > now,
            )
            .values(consumed_at=now)
            .returning(WebAuthnChallenge.challenge)
            .execution_options(synchronize_session=False)
        )
        return self.db.execute(stmt).scalar_one_or_none()
