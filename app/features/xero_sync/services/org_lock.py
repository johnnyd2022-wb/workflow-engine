"""The per-org Xero sync lock's keys, and a transaction-level way to take it.

Kept apart from ``runner`` (which imports the sync code) so request handlers can take the lock
without being able to reach ``XeroSyncService`` (spec xero_sync AC1, tests/test_xero_sync_import_guard.py).
"""

from __future__ import annotations

import zlib
from uuid import UUID

from sqlalchemy import text

# Lock namespace: the first key of a two-key advisory lock, so it can't collide with other features' locks.
_LOCK_NAMESPACE = 0x58534E43  # "XSNC"


def org_lock_key(org_id: UUID) -> int:
    """The second advisory-lock key for an org: a stable signed 32-bit number."""
    return zlib.crc32(org_id.bytes) - (1 << 31)


def take_org_transaction_lock(session, org_id: UUID, wait_ms: int) -> bool:
    """Take the same per-org lock a sync run holds, as a transaction lock on ``session``'s
    connection, waiting up to ``wait_ms``. False when a sync (or another holder) kept it longer.

    For request-time work that moves sales stock (authorising or voiding a Biz-E invoice, spec
    sales_without_xero G1): it can't interleave with a sync's ``reconcile_org`` and consume twice.
    Released at the end of the caller's transaction. The wait is set only inside a savepoint, so the
    caller's ``lock_timeout`` is unchanged afterwards and a timeout leaves its transaction usable.
    """
    from sqlalchemy.exc import OperationalError

    params = {"ns": _LOCK_NAMESPACE, "key": org_lock_key(org_id), "wait": f"{max(1, int(wait_ms))}ms"}
    try:
        with session.begin_nested():
            previous = session.execute(text("SELECT current_setting('lock_timeout')")).scalar()
            session.execute(text("SELECT set_config('lock_timeout', :wait, true)"), params)
            session.execute(text("SELECT pg_advisory_xact_lock(:ns, :key)"), params)
            session.execute(text("SELECT set_config('lock_timeout', :previous, true)"), {"previous": previous})
    except OperationalError as exc:
        if getattr(getattr(exc, "orig", None), "pgcode", None) == "55P03":  # lock_not_available
            return False
        raise
    return True
