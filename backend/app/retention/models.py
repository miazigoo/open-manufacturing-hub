from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Boolean, DateTime, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from app.core.database import Base, TimestampMixin

JSON_TYPE = JSONB().with_variant(JSON(), "sqlite")


class RetentionPolicy(TimestampMixin, Base):
    """Persistent retention & cleanup schedule configuration."""

    __tablename__ = "retention_policies"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default="default")
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    cleanup_mode: Mapped[str] = mapped_column(String(32), default="partial", nullable=False)
    events_retention_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    artifacts_retention_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    health_checks_retention_days: Mapped[int] = mapped_column(Integer, default=7, nullable=False)
    queue_retention_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    audit_retention_days: Mapped[int] = mapped_column(Integer, default=180, nullable=False)
    clean_expired: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    clean_events: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    clean_artifacts: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    clean_health_checks: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    clean_queue: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    clean_dlq_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    clean_inbox: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    clean_audit: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    event_statuses_json: Mapped[list[str]] = mapped_column(JSON_TYPE, default=list, nullable=False)
    preserve_pinned: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    auto_interval_hours: Mapped[int] = mapped_column(Integer, default=24, nullable=False)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_run_trigger: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_run_summary_json: Mapped[dict[str, Any] | None] = mapped_column(JSON_TYPE, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
