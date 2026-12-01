from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.artifacts.models import Artifact
from app.audit import repository as audit_repository
from app.audit.models import AuditEvent
from app.config_versions.models import ConfigVersion
from app.core.config import get_settings
from app.core.enums import EnterpriseQueueStatus, EventStatus
from app.data_inbox.models import InboxRecord, InboxTemplate
from app.enterprise_runtime.models import DeadLetterQueueItem, IntegrationQueueMessage, QueueAttempt
from app.events.models import EventRun, EventStep, IntegrationEvent
from app.external_errors.models import ExternalErrorRecord
from app.health.models import HealthCheck
from app.incidents.models import IncidentEvent
from app.onec_workbench.models import IntegrationMessage
from app.polling.models import PollingJobRun, SourceEventCursor
from app.production import update_safety
from app.retention.models import RetentionPolicy
from app.retention.schemas import (
    ALL_RETENTION_SCOPES,
    DEFAULT_RETENTION_SCOPES,
    RetentionCleanupMode,
    RetentionCleanupRequest,
    RetentionPolicyRead,
    RetentionPolicyUpdate,
    RetentionScope,
)
from app.test_console.models import SavedTestCase

ACTIVE_QUEUE_STATUSES = (
    EnterpriseQueueStatus.WAITING,
    EnterpriseQueueStatus.PROCESSING,
    EnterpriseQueueStatus.RETRY_WAITING,
    EnterpriseQueueStatus.DLQ,
)
TERMINAL_QUEUE_STATUSES = (
    EnterpriseQueueStatus.COMPLETED,
    EnterpriseQueueStatus.CANCELLED,
    EnterpriseQueueStatus.ARCHIVED,
    EnterpriseQueueStatus.FAILED,
)


@dataclass(slots=True)
class ResolvedRetentionPlan:
    enabled: bool
    cleanup_mode: RetentionCleanupMode
    events_retention_days: float
    artifacts_retention_days: float
    health_checks_retention_days: float
    queue_retention_days: float
    audit_retention_days: float
    scopes: set[RetentionScope]
    event_statuses: list[EventStatus]
    preserve_pinned: bool
    auto_interval_hours: int
    policy_row: RetentionPolicy | None


def _default_scope_flags() -> dict[RetentionScope, bool]:
    return {scope: scope in DEFAULT_RETENTION_SCOPES for scope in ALL_RETENTION_SCOPES}


def _scopes_from_policy(policy: RetentionPolicy) -> set[RetentionScope]:
    if policy.cleanup_mode == "all":
        return set(ALL_RETENTION_SCOPES)
    flags: dict[RetentionScope, bool] = {
        "expired": bool(policy.clean_expired),
        "events": bool(policy.clean_events),
        "artifacts": bool(policy.clean_artifacts),
        "health_checks": bool(policy.clean_health_checks),
        "queue": bool(policy.clean_queue),
        "dlq_archived": bool(policy.clean_dlq_archived),
        "inbox": bool(policy.clean_inbox),
        "audit": bool(policy.clean_audit),
    }
    return {scope for scope, enabled in flags.items() if enabled}


def _normalize_event_statuses(raw_statuses: list[str] | None) -> list[EventStatus]:
    if not raw_statuses:
        return []
    parsed: list[EventStatus] = []
    seen: set[EventStatus] = set()
    for item in raw_statuses:
        cleaned = str(item or "").strip().lower()
        if not cleaned:
            continue
        try:
            enum_val = EventStatus(cleaned)
        except ValueError:
            continue
        if enum_val not in seen:
            seen.add(enum_val)
            parsed.append(enum_val)
    return parsed


def _policy_defaults_from_settings() -> dict[str, Any]:
    settings = get_settings()
    flags = _default_scope_flags()
    return {
        "enabled": False,
        "cleanup_mode": "partial",
        "events_retention_days": max(1, int(round(float(settings.retention_events_days)))),
        "artifacts_retention_days": max(1, int(round(float(settings.retention_artifacts_days)))),
        "health_checks_retention_days": max(1, int(round(float(settings.health_checks_retention_days)))),
        "queue_retention_days": 30,
        "audit_retention_days": max(1, int(settings.audit_retention_days)),
        "clean_expired": flags["expired"],
        "clean_events": flags["events"],
        "clean_artifacts": flags["artifacts"],
        "clean_health_checks": flags["health_checks"],
        "clean_queue": flags["queue"],
        "clean_dlq_archived": flags["dlq_archived"],
        "clean_inbox": flags["inbox"],
        "clean_audit": flags["audit"],
        "event_statuses_json": [],
        "preserve_pinned": True,
        "auto_interval_hours": 24,
    }


def policy_to_read(policy: RetentionPolicy | None) -> RetentionPolicyRead:
    if policy is None:
        defaults = _policy_defaults_from_settings()
        return RetentionPolicyRead(
            enabled=defaults["enabled"],
            cleanup_mode=defaults["cleanup_mode"],
            events_retention_days=defaults["events_retention_days"],
            artifacts_retention_days=defaults["artifacts_retention_days"],
            health_checks_retention_days=defaults["health_checks_retention_days"],
            queue_retention_days=defaults["queue_retention_days"],
            audit_retention_days=defaults["audit_retention_days"],
            clean_expired=defaults["clean_expired"],
            clean_events=defaults["clean_events"],
            clean_artifacts=defaults["clean_artifacts"],
            clean_health_checks=defaults["clean_health_checks"],
            clean_queue=defaults["clean_queue"],
            clean_dlq_archived=defaults["clean_dlq_archived"],
            clean_inbox=defaults["clean_inbox"],
            clean_audit=defaults["clean_audit"],
            event_statuses=[],
            preserve_pinned=defaults["preserve_pinned"],
            auto_interval_hours=defaults["auto_interval_hours"],
            selected_scopes=[s for s in DEFAULT_RETENTION_SCOPES],
        )
    scopes = _scopes_from_policy(policy)
    return RetentionPolicyRead(
        enabled=bool(policy.enabled),
        cleanup_mode="all" if policy.cleanup_mode == "all" else "partial",
        events_retention_days=int(policy.events_retention_days),
        artifacts_retention_days=int(policy.artifacts_retention_days),
        health_checks_retention_days=int(policy.health_checks_retention_days),
        queue_retention_days=int(policy.queue_retention_days),
        audit_retention_days=int(policy.audit_retention_days),
        clean_expired=bool(policy.clean_expired),
        clean_events=bool(policy.clean_events),
        clean_artifacts=bool(policy.clean_artifacts),
        clean_health_checks=bool(policy.clean_health_checks),
        clean_queue=bool(policy.clean_queue),
        clean_dlq_archived=bool(policy.clean_dlq_archived),
        clean_inbox=bool(policy.clean_inbox),
        clean_audit=bool(policy.clean_audit),
        event_statuses=[st.value for st in _normalize_event_statuses(policy.event_statuses_json)],
        preserve_pinned=bool(policy.preserve_pinned),
        auto_interval_hours=int(policy.auto_interval_hours),
        selected_scopes=[scope for scope in ALL_RETENTION_SCOPES if scope in scopes],
        last_run_at=policy.last_run_at,
        next_run_at=policy.next_run_at,
        last_run_status=policy.last_run_status,
        last_run_trigger=policy.last_run_trigger,
        last_run_summary=policy.last_run_summary_json,
        updated_at=policy.updated_at,
    )


async def get_policy(session: AsyncSession) -> RetentionPolicyRead:
    policy = await session.get(RetentionPolicy, "default")
    return policy_to_read(policy)


async def get_or_create_policy(session: AsyncSession) -> RetentionPolicy:
    policy = await session.get(RetentionPolicy, "default")
    if policy is None:
        defaults = _policy_defaults_from_settings()
        policy = RetentionPolicy(id="default", **defaults)
        session.add(policy)
        await session.flush()
    return policy


async def update_policy(session: AsyncSession, payload: RetentionPolicyUpdate) -> RetentionPolicyRead:
    policy = await get_or_create_policy(session)
    data = payload.model_dump(exclude_unset=True)
    was_enabled = bool(policy.enabled)
    for field in (
        "enabled",
        "cleanup_mode",
        "events_retention_days",
        "artifacts_retention_days",
        "health_checks_retention_days",
        "queue_retention_days",
        "audit_retention_days",
        "clean_expired",
        "clean_events",
        "clean_artifacts",
        "clean_health_checks",
        "clean_queue",
        "clean_dlq_archived",
        "clean_inbox",
        "clean_audit",
        "preserve_pinned",
        "auto_interval_hours",
    ):
        if field in data and data[field] is not None:
            setattr(policy, field, data[field])
    if "event_statuses" in data and data["event_statuses"] is not None:
        policy.event_statuses_json = [st.value for st in _normalize_event_statuses(data["event_statuses"])]

    now = datetime.now(timezone.utc)
    if policy.enabled and (not was_enabled or policy.next_run_at is None or "auto_interval_hours" in data):
        policy.next_run_at = now + timedelta(hours=max(1, int(policy.auto_interval_hours)))
    elif not policy.enabled:
        policy.next_run_at = None

    await session.flush()
    return policy_to_read(policy)


async def _resolve_plan(session: AsyncSession, request: RetentionCleanupRequest | None = None) -> ResolvedRetentionPlan:
    settings = get_settings()
    policy = await session.get(RetentionPolicy, "default")
    if policy is not None:
        cleanup_mode: RetentionCleanupMode = "all" if policy.cleanup_mode == "all" else "partial"
        events_days = float(policy.events_retention_days)
        artifacts_days = float(policy.artifacts_retention_days)
        health_days = float(policy.health_checks_retention_days)
        queue_days = float(policy.queue_retention_days)
        audit_days = float(policy.audit_retention_days)
        scopes = _scopes_from_policy(policy)
        statuses = _normalize_event_statuses(policy.event_statuses_json)
        preserve_pinned = bool(policy.preserve_pinned)
        enabled = bool(policy.enabled)
        auto_interval_hours = max(1, int(policy.auto_interval_hours))
    else:
        cleanup_mode = "partial"
        events_days = max(0.0, float(settings.retention_events_days))
        artifacts_days = max(0.0, float(settings.retention_artifacts_days))
        health_days = max(0.0, float(settings.health_checks_retention_days))
        queue_days = 30.0
        audit_days = max(0.0, float(settings.audit_retention_days))
        scopes = set(DEFAULT_RETENTION_SCOPES)
        statuses = []
        preserve_pinned = True
        enabled = False
        auto_interval_hours = 24

    if request is not None:
        if request.cleanup_mode is not None:
            cleanup_mode = request.cleanup_mode
            if request.scopes is None:
                scopes = set(ALL_RETENTION_SCOPES) if cleanup_mode == "all" else scopes
        if request.scopes is not None:
            scopes = set(request.scopes)
        if request.events_retention_days is not None:
            events_days = float(request.events_retention_days)
        if request.artifacts_retention_days is not None:
            artifacts_days = float(request.artifacts_retention_days)
        if request.health_checks_retention_days is not None:
            health_days = float(request.health_checks_retention_days)
        if request.queue_retention_days is not None:
            queue_days = float(request.queue_retention_days)
        if request.audit_retention_days is not None:
            audit_days = float(request.audit_retention_days)
        if request.event_statuses is not None:
            statuses = _normalize_event_statuses(request.event_statuses)
        if request.preserve_pinned is not None:
            preserve_pinned = bool(request.preserve_pinned)

    return ResolvedRetentionPlan(
        enabled=enabled,
        cleanup_mode=cleanup_mode,
        events_retention_days=max(0.0, events_days),
        artifacts_retention_days=max(0.0, artifacts_days),
        health_checks_retention_days=max(0.0, health_days),
        queue_retention_days=max(0.0, queue_days),
        audit_retention_days=max(0.0, audit_days),
        scopes=scopes,
        event_statuses=statuses,
        preserve_pinned=preserve_pinned,
        auto_interval_hours=auto_interval_hours,
        policy_row=policy,
    )


def _batch_size() -> int:
    return max(1, int(get_settings().retention_artifacts_batch))


def _flat_batch_size() -> int:
    return max(2000, _batch_size() * 4)


def _event_not_pinned_filter(preserve_pinned: bool) -> list[Any]:
    return [IntegrationEvent.pinned.is_(False)] if preserve_pinned else []


def _event_eligible_conditions(plan: ResolvedRetentionPlan, cutoff: datetime) -> list[Any]:
    conditions: list[Any] = [
        IntegrationEvent.created_at < cutoff,
        ~exists(
            select(1).where(
                IntegrationQueueMessage.event_id == IntegrationEvent.id,
                IntegrationQueueMessage.status.in_(ACTIVE_QUEUE_STATUSES),
            )
        ),
        ~exists(
            select(1).where(
                DeadLetterQueueItem.event_id == IntegrationEvent.id,
                DeadLetterQueueItem.archived.is_(False),
            )
        ),
    ]
    if plan.preserve_pinned:
        conditions.append(IntegrationEvent.pinned.is_(False))
    if plan.event_statuses:
        conditions.append(IntegrationEvent.status.in_(plan.event_statuses))
    return conditions


def _artifact_eligible_conditions(plan: ResolvedRetentionPlan, cutoff: datetime) -> list[Any]:
    conditions: list[Any] = [
        Artifact.created_at < cutoff,
        ~exists(
            select(1).where(
                IntegrationQueueMessage.event_id == Artifact.event_id,
                IntegrationQueueMessage.status.in_(ACTIVE_QUEUE_STATUSES),
            )
        ),
        ~exists(
            select(1).where(
                DeadLetterQueueItem.event_id == Artifact.event_id,
                DeadLetterQueueItem.archived.is_(False),
            )
        ),
    ]
    if plan.preserve_pinned:
        conditions.append(
            ~exists(
                select(1).where(
                    IntegrationEvent.id == Artifact.event_id,
                    IntegrationEvent.pinned.is_(True),
                )
            )
        )
    if plan.event_statuses:
        conditions.append(
            exists(
                select(1).where(
                    IntegrationEvent.id == Artifact.event_id,
                    IntegrationEvent.status.in_(plan.event_statuses),
                )
            )
        )
    return conditions


def _queue_eligible_conditions(cutoff: datetime) -> list[Any]:
    return [
        IntegrationQueueMessage.created_at < cutoff,
        IntegrationQueueMessage.status.in_(TERMINAL_QUEUE_STATUSES),
        ~exists(
            select(1).where(
                DeadLetterQueueItem.queue_message_id == IntegrationQueueMessage.id,
                DeadLetterQueueItem.archived.is_(False),
            )
        ),
    ]


def _dlq_archived_eligible_conditions(cutoff: datetime) -> list[Any]:
    return [
        DeadLetterQueueItem.archived.is_(True),
        func.coalesce(DeadLetterQueueItem.archived_at, DeadLetterQueueItem.created_at) < cutoff,
    ]


async def _delete_ids_in_batches(
    session: AsyncSession,
    model: Any,
    id_column: Any,
    select_ids_stmt: Any,
    batch_size: int,
    *,
    before_delete: Any | None = None,
) -> int:
    deleted_total = 0
    while True:
        batch_ids = list((await session.execute(select_ids_stmt.limit(batch_size))).scalars().all())
        if not batch_ids:
            break
        if before_delete is not None:
            await before_delete(batch_ids)
        await session.execute(delete(model).where(id_column.in_(batch_ids)))
        await session.flush()
        deleted_total += len(batch_ids)
        if len(batch_ids) < batch_size:
            break
    return deleted_total


async def _clear_artifact_refs(session: AsyncSession, artifact_ids: list[Any]) -> None:
    if not artifact_ids:
        return
    for col in (
        ExternalErrorRecord.request_artifact_id,
        ExternalErrorRecord.response_artifact_id,
        ExternalErrorRecord.error_artifact_id,
    ):
        await session.execute(update(ExternalErrorRecord).where(col.in_(artifact_ids)).values({col.key: None}))


async def _delete_flat_by_subquery(
    session: AsyncSession,
    model: Any,
    id_column: Any,
    select_ids_stmt: Any,
    batch_size: int,
) -> int:
    """Fast single-statement batched deletion for childless log tables."""
    deleted_total = 0
    while True:
        batch_subquery = select_ids_stmt.limit(batch_size)
        result = await session.execute(delete(model).where(id_column.in_(batch_subquery)))
        await session.flush()
        count = int(result.rowcount or 0)
        if count <= 0:
            break
        deleted_total += count
        if count < batch_size:
            break
    return deleted_total


async def _count_preview_metrics(session: AsyncSession, plan: ResolvedRetentionPlan, now: datetime) -> dict[str, Any]:
    health_cutoff = now - timedelta(days=plan.health_checks_retention_days)
    events_cutoff = now - timedelta(days=plan.events_retention_days)
    artifacts_cutoff = now - timedelta(days=plan.artifacts_retention_days)
    queue_cutoff = now - timedelta(days=plan.queue_retention_days)
    audit_cutoff = now - timedelta(days=plan.audit_retention_days)

    expired_artifact_conds: list[Any] = [
        Artifact.expires_at.is_not(None),
        Artifact.expires_at <= now,
    ]
    if plan.preserve_pinned:
        expired_artifact_conds.append(
            ~exists(select(1).where(IntegrationEvent.id == Artifact.event_id, IntegrationEvent.pinned.is_(True)))
        )

    expired_artifacts = int(
        await session.scalar(select(func.count()).select_from(Artifact).where(*expired_artifact_conds)) or 0
    )
    expired_events = int(
        await session.scalar(
            select(func.count())
            .select_from(IntegrationEvent)
            .where(
                IntegrationEvent.expires_at.is_not(None),
                IntegrationEvent.expires_at <= now,
                *_event_not_pinned_filter(plan.preserve_pinned),
            )
        )
        or 0
    )
    pinned_skipped = int(
        await session.scalar(
            select(func.count())
            .select_from(IntegrationEvent)
            .where(
                IntegrationEvent.pinned.is_(True),
                or_(
                    IntegrationEvent.expires_at <= now,
                    IntegrationEvent.created_at < events_cutoff,
                ),
            )
        )
        or 0
    )
    old_health_checks = int(
        await session.scalar(select(func.count()).select_from(HealthCheck).where(HealthCheck.checked_at < health_cutoff))
        or 0
    )
    aged_artifacts = int(
        await session.scalar(select(func.count()).select_from(Artifact).where(*_artifact_eligible_conditions(plan, artifacts_cutoff)))
        or 0
    )
    aged_events = int(
        await session.scalar(select(func.count()).select_from(IntegrationEvent).where(*_event_eligible_conditions(plan, events_cutoff)))
        or 0
    )
    aged_queue = int(
        await session.scalar(
            select(func.count()).select_from(IntegrationQueueMessage).where(*_queue_eligible_conditions(queue_cutoff))
        )
        or 0
    )
    aged_dlq_archived = int(
        await session.scalar(
            select(func.count()).select_from(DeadLetterQueueItem).where(*_dlq_archived_eligible_conditions(queue_cutoff))
        )
        or 0
    )
    aged_audit = int(
        await session.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.timestamp < audit_cutoff))
        or 0
    )

    aged_inbox = 0
    days_templates = (
        await session.execute(
            select(InboxTemplate.id, InboxTemplate.storage_days).where(InboxTemplate.storage_mode == "days")
        )
    ).all()
    for template_id, storage_days in days_templates:
        cutoff = now - timedelta(days=max(1, int(storage_days)))
        aged_inbox += int(
            await session.scalar(
                select(func.count())
                .select_from(InboxRecord)
                .where(InboxRecord.template_id == template_id, InboxRecord.created_at < cutoff)
            )
            or 0
        )

    totals = {
        "events": int(await session.scalar(select(func.count()).select_from(IntegrationEvent)) or 0),
        "artifacts": int(await session.scalar(select(func.count()).select_from(Artifact)) or 0),
        "health_checks": int(await session.scalar(select(func.count()).select_from(HealthCheck)) or 0),
        "queue_messages": int(await session.scalar(select(func.count()).select_from(IntegrationQueueMessage)) or 0),
        "dlq_archived": int(
            await session.scalar(
                select(func.count()).select_from(DeadLetterQueueItem).where(DeadLetterQueueItem.archived.is_(True))
            )
            or 0
        ),
        "inbox_records": int(await session.scalar(select(func.count()).select_from(InboxRecord)) or 0),
        "audit_events": int(await session.scalar(select(func.count()).select_from(AuditEvent)) or 0),
    }

    selected_counts = {
        "expired": (expired_artifacts + expired_events) if "expired" in plan.scopes else 0,
        "events": aged_events if "events" in plan.scopes else 0,
        "artifacts": aged_artifacts if "artifacts" in plan.scopes else 0,
        "health_checks": old_health_checks if "health_checks" in plan.scopes else 0,
        "queue": aged_queue if "queue" in plan.scopes else 0,
        "dlq_archived": aged_dlq_archived if "dlq_archived" in plan.scopes else 0,
        "inbox": aged_inbox if "inbox" in plan.scopes else 0,
        "audit": aged_audit if "audit" in plan.scopes else 0,
    }
    planned_total = sum(selected_counts.values())
    policy_read = policy_to_read(plan.policy_row)

    return {
        "expired_artifacts": expired_artifacts,
        "expired_events": expired_events,
        "pinned_skipped": pinned_skipped,
        "expired_health_checks": old_health_checks,
        "health_checks_retention_days": plan.health_checks_retention_days,
        "aged_artifacts": aged_artifacts,
        "aged_events": aged_events,
        "retention_artifacts_days": plan.artifacts_retention_days,
        "retention_events_days": plan.events_retention_days,
        "aged_inbox_records": aged_inbox,
        "aged_queue_messages": aged_queue,
        "aged_dlq_archived": aged_dlq_archived,
        "aged_audit_events": aged_audit,
        "queue_retention_days": plan.queue_retention_days,
        "audit_retention_days": plan.audit_retention_days,
        "enabled": plan.enabled,
        "cleanup_mode": plan.cleanup_mode,
        "selected_scopes": [scope for scope in ALL_RETENTION_SCOPES if scope in plan.scopes],
        "event_statuses": [st.value for st in plan.event_statuses],
        "preserve_pinned": plan.preserve_pinned,
        "auto_interval_hours": plan.auto_interval_hours,
        "selected_counts": selected_counts,
        "planned_total": planned_total,
        "totals": totals,
        "last_run_at": policy_read.last_run_at.isoformat() if policy_read.last_run_at else None,
        "next_run_at": policy_read.next_run_at.isoformat() if policy_read.next_run_at else None,
        "last_run_status": policy_read.last_run_status,
        "last_run_trigger": policy_read.last_run_trigger,
        "last_run_summary": policy_read.last_run_summary,
    }


async def preview(session: AsyncSession, request: RetentionCleanupRequest | None = None) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    plan = await _resolve_plan(session, request)
    return await _count_preview_metrics(session, plan, now)


async def cleanup_expired(
    session: AsyncSession,
    request: RetentionCleanupRequest | None = None,
    *,
    trigger: str = "manual",
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    plan = await _resolve_plan(session, request)
    stats = await _count_preview_metrics(session, plan, now)
    if request is not None and request.dry_run:
        stats["dry_run"] = True
        stats["deleted"] = {key: 0 for key in (
            "expired_artifacts",
            "expired_events_marked",
            "health_checks",
            "inbox_records",
            "artifacts",
            "events",
            "queue_messages",
            "dlq_archived",
            "audit_events",
            "total",
        )}
        return stats

    batch_size = _batch_size()
    flat_batch = _flat_batch_size()

    deleted = {
        "expired_artifacts": 0,
        "expired_events_marked": 0,
        "health_checks": 0,
        "inbox_records": 0,
        "artifacts": 0,
        "events": 0,
        "queue_messages": 0,
        "dlq_archived": 0,
        "audit_events": 0,
        "total": 0,
    }

    # 1. Expired artifacts & expired status marker
    if "expired" in plan.scopes:
        expired_artifact_conds: list[Any] = [
            Artifact.expires_at.is_not(None),
            Artifact.expires_at <= now,
        ]
        if plan.preserve_pinned:
            expired_artifact_conds.append(
                ~exists(select(1).where(IntegrationEvent.id == Artifact.event_id, IntegrationEvent.pinned.is_(True)))
            )
        deleted["expired_artifacts"] = await _delete_ids_in_batches(
            session,
            Artifact,
            Artifact.id,
            select(Artifact.id).where(*expired_artifact_conds),
            batch_size,
            before_delete=lambda ids: _clear_artifact_refs(session, ids),
        )
        expired_events = (
            await session.execute(
                select(IntegrationEvent).where(
                    IntegrationEvent.expires_at.is_not(None),
                    IntegrationEvent.expires_at <= now,
                    IntegrationEvent.status != EventStatus.EXPIRED,
                    *_event_not_pinned_filter(plan.preserve_pinned),
                )
            )
        ).scalars().all()
        for event in expired_events:
            event.status = EventStatus.EXPIRED
        deleted["expired_events_marked"] = len(expired_events)

    # 2. Health checks (childless log table)
    if "health_checks" in plan.scopes:
        health_cutoff = now - timedelta(days=plan.health_checks_retention_days)
        deleted["health_checks"] = await _delete_flat_by_subquery(
            session,
            HealthCheck,
            HealthCheck.id,
            select(HealthCheck.id).where(HealthCheck.checked_at < health_cutoff),
            flat_batch,
        )

    # 3. Age-based Data Inbox records cleanup (per template storage_days)
    if "inbox" in plan.scopes:
        days_templates = (
            await session.execute(
                select(InboxTemplate.id, InboxTemplate.storage_days).where(InboxTemplate.storage_mode == "days")
            )
        ).all()
        for template_id, storage_days in days_templates:
            cutoff = now - timedelta(days=max(1, int(storage_days)))
            deleted["inbox_records"] += await _delete_flat_by_subquery(
                session,
                InboxRecord,
                InboxRecord.id,
                select(InboxRecord.id).where(InboxRecord.template_id == template_id, InboxRecord.created_at < cutoff),
                flat_batch,
            )

    # 4. Age-based standalone artifact cleanup (preserves pinned & active queue events)
    if "artifacts" in plan.scopes:
        artifacts_cutoff = now - timedelta(days=plan.artifacts_retention_days)
        deleted["artifacts"] = await _delete_ids_in_batches(
            session,
            Artifact,
            Artifact.id,
            select(Artifact.id).where(*_artifact_eligible_conditions(plan, artifacts_cutoff)),
            batch_size,
            before_delete=lambda ids: _clear_artifact_refs(session, ids),
        )

    # 5. Age-based event hierarchy cleanup (safely respects pinned, active queue, unarchived DLQ)
    if "events" in plan.scopes:
        events_cutoff = now - timedelta(days=plan.events_retention_days)
        event_conds = _event_eligible_conditions(plan, events_cutoff)
        while True:
            event_batch = list(
                (await session.execute(select(IntegrationEvent.id).where(*event_conds).limit(batch_size)))
                .scalars()
                .all()
            )
            if not event_batch:
                break
            run_ids_subquery = select(EventRun.id).where(EventRun.event_id.in_(event_batch)).scalar_subquery()
            queue_ids_subquery = (
                select(IntegrationQueueMessage.id)
                .where(IntegrationQueueMessage.event_id.in_(event_batch))
                .scalar_subquery()
            )

            # Detach archival/historical references pointing to events/runs/queue items in this batch
            await session.execute(
                update(DeadLetterQueueItem)
                .where(
                    or_(
                        DeadLetterQueueItem.event_id.in_(event_batch),
                        DeadLetterQueueItem.queue_message_id.in_(queue_ids_subquery),
                    )
                )
                .values(event_id=None, queue_message_id=None)
            )
            await session.execute(
                update(SavedTestCase)
                .where(SavedTestCase.last_run_event_id.in_(event_batch))
                .values(last_run_event_id=None)
            )
            await session.execute(
                update(ConfigVersion)
                .where(ConfigVersion.last_test_event_id.in_(event_batch))
                .values(last_test_event_id=None)
            )
            await session.execute(
                update(PollingJobRun)
                .where(PollingJobRun.event_id.in_(event_batch))
                .values(event_id=None)
            )
            await session.execute(
                update(SourceEventCursor)
                .where(SourceEventCursor.created_event_id.in_(event_batch))
                .values(created_event_id=None)
            )
            await session.execute(
                update(IntegrationMessage)
                .where(IntegrationMessage.event_id.in_(event_batch))
                .values(event_id=None)
            )
            await session.execute(
                update(QueueAttempt)
                .where(QueueAttempt.run_id.in_(run_ids_subquery))
                .values(run_id=None)
            )
            await session.execute(delete(QueueAttempt).where(QueueAttempt.queue_message_id.in_(queue_ids_subquery)))
            await session.execute(delete(IncidentEvent).where(IncidentEvent.event_id.in_(event_batch)))
            await session.execute(delete(ExternalErrorRecord).where(ExternalErrorRecord.event_id.in_(event_batch)))
            await session.execute(delete(EventStep).where(EventStep.run_id.in_(run_ids_subquery)))
            await session.execute(delete(Artifact).where(Artifact.event_id.in_(event_batch)))
            await session.execute(delete(Artifact).where(Artifact.run_id.in_(run_ids_subquery)))
            await session.execute(
                delete(IntegrationQueueMessage).where(IntegrationQueueMessage.event_id.in_(event_batch))
            )
            await session.execute(
                update(EventRun).where(EventRun.event_id.in_(event_batch)).values(parent_run_id=None)
            )
            await session.execute(delete(EventRun).where(EventRun.event_id.in_(event_batch)))
            await session.execute(delete(IntegrationEvent).where(IntegrationEvent.id.in_(event_batch)))
            await session.flush()
            deleted["events"] += len(event_batch)
            if len(event_batch) < batch_size:
                break

    # 6. Terminal queue messages & attempts older than queue_retention_days
    if "queue" in plan.scopes:
        queue_cutoff = now - timedelta(days=plan.queue_retention_days)
        queue_conds = _queue_eligible_conditions(queue_cutoff)
        while True:
            queue_batch = list(
                (await session.execute(select(IntegrationQueueMessage.id).where(*queue_conds).limit(batch_size)))
                .scalars()
                .all()
            )
            if not queue_batch:
                break
            await session.execute(
                update(DeadLetterQueueItem)
                .where(DeadLetterQueueItem.queue_message_id.in_(queue_batch))
                .values(queue_message_id=None)
            )
            await session.execute(delete(QueueAttempt).where(QueueAttempt.queue_message_id.in_(queue_batch)))
            await session.execute(delete(IntegrationQueueMessage).where(IntegrationQueueMessage.id.in_(queue_batch)))
            await session.flush()
            deleted["queue_messages"] += len(queue_batch)
            if len(queue_batch) < batch_size:
                break

    # 7. Archived DLQ items older than queue_retention_days (never deletes archived=False)
    if "dlq_archived" in plan.scopes:
        queue_cutoff = now - timedelta(days=plan.queue_retention_days)
        deleted["dlq_archived"] = await _delete_flat_by_subquery(
            session,
            DeadLetterQueueItem,
            DeadLetterQueueItem.id,
            select(DeadLetterQueueItem.id).where(*_dlq_archived_eligible_conditions(queue_cutoff)),
            flat_batch,
        )

    # 8. Audit events older than audit_retention_days
    if "audit" in plan.scopes:
        audit_cutoff = now - timedelta(days=plan.audit_retention_days)
        deleted["audit_events"] = await audit_repository.cleanup_before(session, audit_cutoff, dry_run=False)

    deleted["total"] = sum(deleted.values())

    if plan.policy_row is not None:
        plan.policy_row.last_run_at = now
        plan.policy_row.last_run_status = "ok"
        plan.policy_row.last_run_trigger = trigger
        plan.policy_row.last_run_summary_json = deleted
        if plan.policy_row.enabled:
            plan.policy_row.next_run_at = now + timedelta(hours=max(1, int(plan.policy_row.auto_interval_hours)))

    await session.flush()
    stats["dry_run"] = False
    stats["deleted"] = deleted
    stats["last_run_at"] = now.isoformat()
    stats["last_run_status"] = "ok"
    stats["last_run_trigger"] = trigger
    stats["last_run_summary"] = deleted
    return stats


async def run_scheduled_cleanup_if_due(session: AsyncSession) -> dict[str, Any] | None:
    """Execute scheduled retention cleanup when enabled and due, skipping update mode."""
    policy = await session.get(RetentionPolicy, "default")
    if policy is None or not policy.enabled:
        return None
    if await update_safety.is_enabled(session):
        return None
    now = datetime.now(timezone.utc)
    if policy.next_run_at is not None:
        next_run = policy.next_run_at if policy.next_run_at.tzinfo else policy.next_run_at.replace(tzinfo=timezone.utc)
        if next_run > now:
            return None
    return await cleanup_expired(session, trigger="worker")
