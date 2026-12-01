from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

RetentionScope = Literal[
    "expired",
    "events",
    "artifacts",
    "health_checks",
    "queue",
    "dlq_archived",
    "inbox",
    "audit",
]
RetentionCleanupMode = Literal["all", "partial"]

ALL_RETENTION_SCOPES: tuple[RetentionScope, ...] = (
    "expired",
    "events",
    "artifacts",
    "health_checks",
    "queue",
    "dlq_archived",
    "inbox",
    "audit",
)
DEFAULT_RETENTION_SCOPES: tuple[RetentionScope, ...] = (
    "expired",
    "events",
    "artifacts",
    "health_checks",
    "inbox",
)


class RetentionPolicyRead(BaseModel):
    enabled: bool = False
    cleanup_mode: RetentionCleanupMode = "partial"
    events_retention_days: int = 30
    artifacts_retention_days: int = 30
    health_checks_retention_days: int = 7
    queue_retention_days: int = 30
    audit_retention_days: int = 180
    clean_expired: bool = True
    clean_events: bool = True
    clean_artifacts: bool = True
    clean_health_checks: bool = True
    clean_queue: bool = False
    clean_dlq_archived: bool = False
    clean_inbox: bool = True
    clean_audit: bool = False
    event_statuses: list[str] = Field(default_factory=list)
    preserve_pinned: bool = True
    auto_interval_hours: int = 24
    selected_scopes: list[RetentionScope] = Field(default_factory=list)
    last_run_at: datetime | None = None
    next_run_at: datetime | None = None
    last_run_status: str | None = None
    last_run_trigger: str | None = None
    last_run_summary: dict[str, Any] | None = None
    updated_at: datetime | None = None


class RetentionPolicyUpdate(BaseModel):
    enabled: bool | None = None
    cleanup_mode: RetentionCleanupMode | None = None
    events_retention_days: int | None = Field(default=None, ge=1, le=3650)
    artifacts_retention_days: int | None = Field(default=None, ge=1, le=3650)
    health_checks_retention_days: int | None = Field(default=None, ge=1, le=3650)
    queue_retention_days: int | None = Field(default=None, ge=1, le=3650)
    audit_retention_days: int | None = Field(default=None, ge=1, le=3650)
    clean_expired: bool | None = None
    clean_events: bool | None = None
    clean_artifacts: bool | None = None
    clean_health_checks: bool | None = None
    clean_queue: bool | None = None
    clean_dlq_archived: bool | None = None
    clean_inbox: bool | None = None
    clean_audit: bool | None = None
    event_statuses: list[str] | None = None
    preserve_pinned: bool | None = None
    auto_interval_hours: int | None = Field(default=None, ge=1, le=720)


class RetentionCleanupRequest(BaseModel):
    cleanup_mode: RetentionCleanupMode | None = None
    scopes: list[RetentionScope] | None = None
    events_retention_days: int | None = Field(default=None, ge=1, le=3650)
    artifacts_retention_days: int | None = Field(default=None, ge=1, le=3650)
    health_checks_retention_days: int | None = Field(default=None, ge=1, le=3650)
    queue_retention_days: int | None = Field(default=None, ge=1, le=3650)
    audit_retention_days: int | None = Field(default=None, ge=1, le=3650)
    event_statuses: list[str] | None = None
    preserve_pinned: bool | None = None
    dry_run: bool = False
