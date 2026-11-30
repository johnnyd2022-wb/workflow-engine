"""Shared column helpers for Hub tables.

Hub tables are cross-organisation by design, so they use plain ``Base`` and never
``TenantScoped`` (the global org filter would hide other businesses' posts from a member).
Every row still records the ``org_id`` of the business that authored or owns it: org admins
manage their own members' rows by it, and the test purge removes a test org's rows by it.
Who may read a row is decided by the Hub repositories, which always take the viewing member.
"""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey
from sqlalchemy.dialects.postgresql import UUID

from app.core.utils.time import utc_now


def pk():
    return Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def org_fk():
    return Column(UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, index=True)


def member_fk(nullable: bool = False, index: bool = True):
    return Column(
        UUID(as_uuid=True),
        ForeignKey("hub_members.id", ondelete="CASCADE"),
        nullable=nullable,
        index=index,
    )


def created_at():
    return Column(DateTime(timezone=True), nullable=False, default=utc_now)


def updated_at():
    return Column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
