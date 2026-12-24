from __future__ import annotations

import json
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chz_aggregations import service
from app.chz_aggregations.models import ChzAggregationRegistration
from app.chz_aggregations.schemas import (
    ChzAggregationHealthResponse,
    ChzAggregationPreviewResponse,
    ChzAggregationReconcileResponse,
    ChzAggregationRegistrationRead,
    ChzAggregationRegistrationRequest,
    ChzAggregationRegistrationResponse,
    ChzAggregationSettingsPatch,
    ChzAggregationSettingsRead,
    ChzDnpPullRequest,
    ChzDnpPullResponse,
)
from app.core.database import get_session
from app.core.errors import NotFoundError

router = APIRouter(prefix="/api/chz-aggregations", tags=["chz-aggregations"])


@router.post("/register", response_model=ChzAggregationRegistrationResponse)
async def register_aggregation_json(request: ChzAggregationRegistrationRequest, session: AsyncSession = Depends(get_session)):
    record, onec_response, warnings = await service.register_request(session, request)
    await session.commit()
    return ChzAggregationRegistrationResponse(
        success=record.status == "forwarded",
        status=record.status,
        message=_message(record),
        registration=record,
        onec_response=onec_response,
        warnings=warnings,
    )


@router.post("/register/preview", response_model=ChzAggregationPreviewResponse)
async def preview_aggregation_json(request: ChzAggregationRegistrationRequest):
    return await service.preview_request(request)


@router.post("/register-file", response_model=ChzAggregationRegistrationResponse)
async def register_aggregation_file(
    file: UploadFile = File(...),
    order_number: str | None = Form(default=None),
    source_system: str = Form(default="External aggregation service"),
    source_document_id: str | None = Form(default=None),
    comment: str | None = Form(default=None),
    metadata_json: str | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
):
    extra_meta: dict | None = None
    if metadata_json and metadata_json.strip():
        try:
            parsed = json.loads(metadata_json)
            if isinstance(parsed, dict):
                extra_meta = parsed
        except ValueError:
            extra_meta = None
    record, onec_response, warnings = await service.register_file(
        session,
        await file.read(),
        file_name=file.filename,
        order_number=order_number,
        source_system=source_system,
        source_document_id=source_document_id,
        comment=comment,
        extra_metadata=extra_meta,
    )
    await session.commit()
    return ChzAggregationRegistrationResponse(
        success=record.status == "forwarded",
        status=record.status,
        message=_message(record),
        registration=record,
        onec_response=onec_response,
        warnings=warnings,
    )


@router.post("/register-file/preview", response_model=ChzAggregationPreviewResponse)
async def preview_aggregation_file(
    file: UploadFile = File(...),
    order_number: str | None = Form(default=None),
    source_system: str = Form(default="External aggregation service"),
    source_document_id: str | None = Form(default=None),
):
    return await service.preview_file(
        await file.read(),
        file_name=file.filename,
        order_number=order_number,
        source_system=source_system,
        source_document_id=source_document_id,
    )


@router.post("/pull-from-dnp", response_model=ChzDnpPullResponse)
async def pull_packed_codes_from_dnp(request: ChzDnpPullRequest, session: AsyncSession = Depends(get_session)):
    result = await service.pull_from_dnp(session, request)
    await session.commit()
    return result


@router.get("/health", response_model=ChzAggregationHealthResponse)
async def check_onec_health(session: AsyncSession = Depends(get_session)):
    return await service.check_onec_health(session)


@router.get("/registrations", response_model=list[ChzAggregationRegistrationRead])
async def list_registrations(
    source_document_id: str | None = None,
    status: str | None = None,
    order_number_1c: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session),
):
    query = select(ChzAggregationRegistration)
    if source_document_id is not None:
        query = query.where(ChzAggregationRegistration.source_document_id == source_document_id)
    if status is not None and status.strip():
        query = query.where(ChzAggregationRegistration.status == status.strip())
    if order_number_1c is not None and order_number_1c.strip():
        query = query.where(ChzAggregationRegistration.order_number_1c == order_number_1c.strip())
    result = await session.execute(
        query.order_by(ChzAggregationRegistration.created_at.desc()).offset(offset).limit(limit)
    )
    return list(result.scalars().all())


@router.get("/registrations/{registration_id}", response_model=ChzAggregationRegistrationRead)
async def get_registration(registration_id: UUID, session: AsyncSession = Depends(get_session)):
    record = await session.get(ChzAggregationRegistration, registration_id)
    if record is None:
        raise NotFoundError(f"CHZ aggregation registration {registration_id} not found")
    return record


@router.post("/registrations/{registration_id}/reconcile", response_model=ChzAggregationReconcileResponse)
async def reconcile_registration(registration_id: UUID, session: AsyncSession = Depends(get_session)):
    result = await service.reconcile_registration(session, registration_id)
    await session.commit()
    return result


@router.post("/registrations/{registration_id}/retry", response_model=ChzAggregationRegistrationResponse)
async def retry_registration(registration_id: UUID, session: AsyncSession = Depends(get_session)):
    record, onec_response, warnings = await service.retry_registration(session, registration_id, automatic=False)
    await session.commit()
    return ChzAggregationRegistrationResponse(
        success=record.status == "forwarded",
        status=record.status,
        message=_message(record),
        registration=record,
        onec_response=onec_response,
        warnings=warnings,
    )


@router.get("/settings", response_model=ChzAggregationSettingsRead)
async def get_settings(session: AsyncSession = Depends(get_session)):
    return await service.read_settings(session)


@router.patch("/settings", response_model=ChzAggregationSettingsRead)
async def patch_settings(payload: ChzAggregationSettingsPatch, session: AsyncSession = Depends(get_session)):
    settings = await service.patch_settings(session, payload)
    await session.commit()
    return settings


def _message(record: ChzAggregationRegistration) -> str:
    if record.status == "forwarded":
        return f"Accepted {record.total_codes} codes in {record.total_aggregates} aggregates and forwarded them to 1C."
    if record.status == "skipped":
        return "Отправка отчётов в 1С выключена в настройках OMH."
    return f"Accepted {record.total_codes} codes in {record.total_aggregates} aggregates, but 1C forward failed."
