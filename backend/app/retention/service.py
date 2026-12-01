from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.artifacts.models import Artifact
from app.core.config import get_settings
from app.core.enums import EventStatus
from app.enterprise_runtime.models import IntegrationQueueMessage
from app.events.models import EventRun, EventStep, IntegrationEvent
from app.external_errors.models import ExternalErrorRecord
from app.health.models import HealthCheck
from app.data_inbox.models import InboxRecord, InboxTemplate


def _health_checks_cutoff(now: datetime) -> datetime:
    days = max(0.0, float(get_settings().health_checks_retention_days))
    return now - timedelta(days=days)


def _events_cutoff(now: datetime) -> datetime:
    days = max(0.0, float(get_settings().retention_events_days))
    return now - timedelta(days=days)


def _artifacts_cutoff(now: datetime) -> datetime:
    days = max(0.0, float(get_settings().retention_artifacts_days))
    return now - timedelta(days=days)


def _batch_size() -> int:
    return max(1, int(get_settings().retention_artifacts_batch))


async def _delete_ids_in_batches(session: AsyncSession, model: Any, id_column: Any, select_ids_stmt: Any, batch_size: int) -> None:
    while True:
        batch_ids = list((await session.execute(select_ids_stmt.limit(batch_size))).scalars().all())
        if not batch_ids:
            break
        await session.execute(delete(model).where(id_column.in_(batch_ids)))
        await session.flush()
        if len(batch_ids) < batch_size:
            break


async def preview(session: AsyncSession) -> dict:
    now = datetime.now(timezone.utc)
    pinned_event_ids = select(IntegrationEvent.id).where(IntegrationEvent.pinned.is_(True)).scalar_subquery()

    expired_artifacts = (
        await session.execute(
            select(func.count())
            .select_from(Artifact)
            .where(
                Artifact.expires_at.is_not(None),
                Artifact.expires_at <= now,
                Artifact.event_id.not_in(pinned_event_ids),
            )
        )
    ).scalar_one()

    expired_events = (
        await session.execute(
            select(func.count())
            .select_from(IntegrationEvent)
            .where(
                IntegrationEvent.expires_at.is_not(None),
                IntegrationEvent.expires_at <= now,
                IntegrationEvent.pinned.is_(False),
            )
        )
    ).scalar_one()

    pinned_skipped = (
        await session.execute(
            select(func.count())
            .select_from(IntegrationEvent)
            .where(
                IntegrationEvent.expires_at.is_not(None),
                IntegrationEvent.expires_at <= now,
                IntegrationEvent.pinned.is_(True),
            )
        )
    ).scalar_one()

    old_health_checks = (
        await session.execute(
            select(func.count())
            .select_from(HealthCheck)
            .where(HealthCheck.checked_at < _health_checks_cutoff(now))
        )
    ).scalar_one()

    aged_artifacts = (
        await session.execute(
            select(func.count())
            .select_from(Artifact)
            .where(
                Artifact.created_at < _artifacts_cutoff(now),
                Artifact.event_id.not_in(pinned_event_ids),
            )
        )
    ).scalar_one()

    aged_events = (
        await session.execute(
            select(func.count())
            .select_from(IntegrationEvent)
            .where(
                IntegrationEvent.created_at < _events_cutoff(now),
                IntegrationEvent.pinned.is_(False),
            )
        )
    ).scalar_one()

    aged_inbox = 0
    days_templates = (
        await session.execute(
            select(InboxTemplate.id, InboxTemplate.storage_days).where(InboxTemplate.storage_mode == "days")
        )
    ).all()
    for template_id, storage_days in days_templates:
        cutoff = now - timedelta(days=max(1, int(storage_days)))
        aged_inbox += (
            await session.execute(
                select(func.count())
                .select_from(InboxRecord)
                .where(InboxRecord.template_id == template_id, InboxRecord.created_at < cutoff)
            )
        ).scalar_one()

    return {
        "expired_artifacts": expired_artifacts,
        "expired_events": expired_events,
        "pinned_skipped": pinned_skipped,
        "expired_health_checks": old_health_checks,
        "health_checks_retention_days": float(get_settings().health_checks_retention_days),
        "aged_artifacts": aged_artifacts,
        "aged_events": aged_events,
        "retention_artifacts_days": float(get_settings().retention_artifacts_days),
        "retention_events_days": float(get_settings().retention_events_days),
        "aged_inbox_records": aged_inbox,
    }


async def cleanup_expired(session: AsyncSession) -> dict:
    stats = await preview(session)
    now = datetime.now(timezone.utc)
    batch_size = _batch_size()
    pinned_event_ids = select(IntegrationEvent.id).where(IntegrationEvent.pinned.is_(True)).scalar_subquery()

    # 1. Expired artifacts (respecting pinned parent events) in batches
    await _delete_ids_in_batches(
        session,
        Artifact,
        Artifact.id,
        select(Artifact.id).where(
            Artifact.expires_at.is_not(None),
            Artifact.expires_at <= now,
            Artifact.event_id.not_in(pinned_event_ids),
        ),
        batch_size,
    )

    # 2. Expired events
    events = (
        await session.execute(
            select(IntegrationEvent).where(
                IntegrationEvent.expires_at.is_not(None),
                IntegrationEvent.expires_at <= now,
                IntegrationEvent.pinned.is_(False),
            )
        )
    ).scalars().all()
    for event in events:
        event.status = EventStatus.EXPIRED

    # 3. Health checks in batches
    await _delete_ids_in_batches(
        session,
        HealthCheck,
        HealthCheck.id,
        select(HealthCheck.id).where(HealthCheck.checked_at < _health_checks_cutoff(now)),
        batch_size,
    )

    # 4. Age-based inbox records cleanup in batches
    days_templates = (
        await session.execute(select(InboxTemplate.id, InboxTemplate.storage_days).where(InboxTemplate.storage_mode == "days"))
    ).all()
    for template_id, storage_days in days_templates:
        cutoff = now - timedelta(days=max(1, int(storage_days)))
        await _delete_ids_in_batches(
            session,
            InboxRecord,
            InboxRecord.id,
            select(InboxRecord.id).where(InboxRecord.template_id == template_id, InboxRecord.created_at < cutoff),
            batch_size,
        )

    # 5. Age-based artifact cleanup (preserving pinned event artifacts) in batches
    await _delete_ids_in_batches(
        session,
        Artifact,
        Artifact.id,
        select(Artifact.id).where(
            Artifact.created_at < _artifacts_cutoff(now),
            Artifact.event_id.not_in(pinned_event_ids),
        ),
        batch_size,
    )

    # 6. Age-based event hierarchy cleanup (only unpinned events) in batches
    events_cutoff = _events_cutoff(now)
    while True:
        event_batch = list(
            (
                await session.execute(
                    select(IntegrationEvent.id)
                    .where(IntegrationEvent.created_at < events_cutoff, IntegrationEvent.pinned.is_(False))
                    .limit(batch_size)
                )
            )
            .scalars()
            .all()
        )
        if not event_batch:
            break
        run_ids_subquery = select(EventRun.id).where(EventRun.event_id.in_(event_batch)).scalar_subquery()
        await session.execute(delete(EventStep).where(EventStep.run_id.in_(run_ids_subquery)))
        await session.execute(delete(Artifact).where(Artifact.event_id.in_(event_batch)))
        await session.execute(delete(Artifact).where(Artifact.run_id.in_(run_ids_subquery)))
        await session.execute(delete(ExternalErrorRecord).where(ExternalErrorRecord.event_id.in_(event_batch)))
        await session.execute(delete(IntegrationQueueMessage).where(IntegrationQueueMessage.event_id.in_(event_batch)))
        await session.execute(delete(EventRun).where(EventRun.event_id.in_(event_batch)))
        await session.execute(delete(IntegrationEvent).where(IntegrationEvent.id.in_(event_batch)))
        await session.flush()
        if len(event_batch) < batch_size:
            break

    await session.flush()
    return stats
