"""XeroSyncHeartbeat: one row per worker process, refreshed every tick. Operational, not tenant data."""

from sqlalchemy import TIMESTAMP, Boolean, Column, Integer, String

from app.core.db.models.models import Base
from app.core.utils.time import utc_now


class XeroSyncHeartbeat(Base):
    __tablename__ = "xero_sync_heartbeats"

    worker_id = Column(String(64), primary_key=True)
    hostname = Column(String(255), nullable=False)
    pid = Column(Integer, nullable=False)
    enabled = Column(Boolean, nullable=False)
    started_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    beat_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
