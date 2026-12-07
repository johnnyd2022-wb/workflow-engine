"""Queries on ``webauthn_login_challenges``: the passwordless sign-in's challenge. Issue one, consume it once.

The table has no ``org_id`` (nobody is known when a challenge is issued), so these are the feature's only queries
without one. They read and write nothing but the challenge row itself.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.features.passkeys.models.login_challenge import WebAuthnLoginChallenge


class LoginChallengeRepository:
    def __init__(self, db: Session):
        self.db = db

    def issue_challenge(self, challenge: bytes, now: datetime, expires_at: datetime) -> WebAuthnLoginChallenge:
        """Store a new challenge, pruning every expired one (the table only ever holds a couple of minutes' worth)."""
        self.db.query(WebAuthnLoginChallenge).filter(WebAuthnLoginChallenge.expires_at <= now).delete(
            synchronize_session=False
        )
        row = WebAuthnLoginChallenge(challenge=challenge, created_at=now, expires_at=expires_at)
        self.db.add(row)
        self.db.flush()
        return row

    def consume(self, challenge_id: UUID, now: datetime) -> bytes | None:
        """The challenge's bytes if it is unexpired and unused; marked used in the same statement, so two requests
        racing with one challenge cannot both get it."""
        stmt = (
            update(WebAuthnLoginChallenge)
            .where(
                WebAuthnLoginChallenge.id == challenge_id,
                WebAuthnLoginChallenge.consumed_at.is_(None),
                WebAuthnLoginChallenge.expires_at > now,
            )
            .values(consumed_at=now)
            .returning(WebAuthnLoginChallenge.challenge)
            .execution_options(synchronize_session=False)
        )
        return self.db.execute(stmt).scalar_one_or_none()
