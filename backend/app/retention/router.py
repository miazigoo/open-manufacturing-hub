from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import service as audit_service
from app.core.database import get_session
from app.retention import service
from app.retention.schemas import (
    RetentionCleanupMode,
    RetentionCleanupRequest,
    RetentionPolicyRead,
    RetentionPolicyUpdate,
    RetentionScope,
)

router = APIRouter(prefix="/api/retention", tags=["retention"])


@router.get("/policy", response_model=RetentionPolicyRead)
async def get_policy(session: AsyncSession = Depends(get_session)):
    return await service.get_policy(session)


@router.put("/policy", response_model=RetentionPolicyRead)
async def update_policy(
    payload: RetentionPolicyUpdate,
    http_request: Request,
    session: AsyncSession = Depends(get_session),
):
    before = (await service.get_policy(session)).model_dump()
    updated = await service.update_policy(session, payload)
    await audit_service.record_change(
        session,
        request=http_request,
        action="retention.policy_updated",
        category="retention",
        object_type="retention_policy",
        object_id="default",
        object_name="Retention Policy",
        before=before,
        after=updated.model_dump(),
        summary=(
            f"Retention policy updated: enabled={updated.enabled}, mode={updated.cleanup_mode}, "
            f"events={updated.events_retention_days}d, artifacts={updated.artifacts_retention_days}d"
        ),
    )
    await session.commit()
    return updated


@router.get("/preview")
async def preview(
    cleanup_mode: RetentionCleanupMode | None = None,
    scopes: list[RetentionScope] | None = Query(default=None),
    events_retention_days: int | None = Query(default=None, ge=1, le=3650),
    artifacts_retention_days: int | None = Query(default=None, ge=1, le=3650),
    health_checks_retention_days: int | None = Query(default=None, ge=1, le=3650),
    queue_retention_days: int | None = Query(default=None, ge=1, le=3650),
    audit_retention_days: int | None = Query(default=None, ge=1, le=3650),
    event_statuses: list[str] | None = Query(default=None),
    preserve_pinned: bool | None = None,
    session: AsyncSession = Depends(get_session),
):
    has_override = any(
        val is not None
        for val in (
            cleanup_mode,
            scopes,
            events_retention_days,
            artifacts_retention_days,
            health_checks_retention_days,
            queue_retention_days,
            audit_retention_days,
            event_statuses,
            preserve_pinned,
        )
    )
    req = (
        RetentionCleanupRequest(
            cleanup_mode=cleanup_mode,
            scopes=scopes,
            events_retention_days=events_retention_days,
            artifacts_retention_days=artifacts_retention_days,
            health_checks_retention_days=health_checks_retention_days,
            queue_retention_days=queue_retention_days,
            audit_retention_days=audit_retention_days,
            event_statuses=event_statuses,
            preserve_pinned=preserve_pinned,
            dry_run=True,
        )
        if has_override
        else None
    )
    return await service.preview(session, req)


@router.post("/cleanup")
async def cleanup(
    http_request: Request,
    payload: RetentionCleanupRequest | None = Body(default=None),
    session: AsyncSession = Depends(get_session),
):
    result = await service.cleanup_expired(session, payload, trigger="manual")
    if not result.get("dry_run"):
        deleted = result.get("deleted") or {}
        await audit_service.record_action(
            session,
            request=http_request,
            action="retention.cleanup",
            category="retention",
            object_type="retention_policy",
            object_id="default",
            object_name="Retention Cleanup",
            summary=f"Manual retention cleanup removed {deleted.get('total', 0)} records",
            details={
                "cleanup_mode": result.get("cleanup_mode"),
                "selected_scopes": result.get("selected_scopes"),
                "deleted": deleted,
            },
        )
    await session.commit()
    return result
