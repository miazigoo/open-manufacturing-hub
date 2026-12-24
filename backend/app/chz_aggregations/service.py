from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.artifacts.models import Artifact
from app.artifacts.models import content_hash as artifact_content_hash
from app.artifacts.models import content_size as artifact_content_size
from app.chz_aggregations.models import ChzAggregationRegistration
from app.chz_aggregations.schemas import (
    ChzAggregationHealthResponse,
    ChzAggregationReconcileResponse,
    ChzAggregationRegistrationRequest,
    ChzAggregationSettingsPatch,
    ChzAggregationSettingsRead,
    ChzDnpPullRequest,
    ChzDnpPullResponse,
)
from app.core.config import get_settings
from app.core.enums import ArtifactType, EventStatus, RunMode, RunStatus, StepStatus
from app.core.errors import BadRequestError, NotFoundError
from app.environments import repository as environments_repository
from app.environments.models import EnvironmentProfile, EnvironmentType, EnvironmentVariable
from app.events.models import EventRun, EventStep, IntegrationEvent
from app.secrets import repository as secrets_repository
from app.secrets import service as secrets_service
from app.secrets.schemas import SecretCreate, SecretRotateRequest

logger = logging.getLogger(__name__)
GS = "\x1d"
RETRYABLE_HTTP_STATUSES = {408, 429, 502, 503, 504}
UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


@dataclass(frozen=True)
class ChzAggregationRuntimeConfig:
    onec_url: str
    onec_header_name: str
    onec_token: str
    onec_timeout_seconds: float
    onec_enabled: bool = True
    onec_token_ref: str | None = None


@dataclass(frozen=True)
class ChzDnpPullRuntimeConfig:
    export_url: str
    timeout_seconds: float


@dataclass(frozen=True)
class NormalizedAggregation:
    order_number_1c: str
    order_number_external: str | None
    source_file_name: str | None
    source_system: str
    source_document_id: str | None
    rows: list[dict[str, str]]
    groups: list[dict[str, Any]]
    content_sha256: str
    duplicate_codes: int
    warnings: list[str]
    metadata_json: dict[str, Any]

    @property
    def total_codes(self) -> int:
        return len(self.rows)

    @property
    def total_aggregates(self) -> int:
        return len(self.groups)


async def read_settings(session: AsyncSession) -> ChzAggregationSettingsRead:
    config = await _runtime_config(session)
    environment = await environments_repository.current_environment(session)
    return ChzAggregationSettingsRead(
        onec_url=config.onec_url,
        onec_enabled=config.onec_enabled,
        header_name=config.onec_header_name,
        token_set=bool(config.onec_token or config.onec_token_ref),
        timeout_seconds=config.onec_timeout_seconds,
        source="current_environment" if environment else "env",
    )


async def patch_settings(session: AsyncSession, patch: ChzAggregationSettingsPatch) -> ChzAggregationSettingsRead:
    environment = await _ensure_current_environment(session)
    updates: dict[str, Any] = {}
    if patch.onec_enabled is not None:
        updates["CHZ_AGGREGATION_ONEC_ENABLED"] = str(patch.onec_enabled).lower()
    if patch.onec_url is not None:
        new_url = patch.onec_url.strip()
        if patch.onec_token is None:
            current = await read_settings(session)
            if current.token_set and _origin(new_url) != _origin(current.onec_url):
                raise BadRequestError("При смене адреса сервера или протокола повторно введите данные авторизации либо удалите сохранённые.")
        updates["CHZ_AGGREGATION_ONEC_URL"] = new_url
    if patch.onec_token is not None:
        await _set_aggregation_token(session, environment, patch.onec_token)
    if patch.onec_header_name is not None:
        updates["CHZ_AGGREGATION_ONEC_HEADER_NAME"] = patch.onec_header_name.strip() or "X-OMH-Token"
    if patch.onec_timeout_seconds is not None:
        updates["CHZ_AGGREGATION_ONEC_TIMEOUT_SECONDS"] = patch.onec_timeout_seconds
    for key, value in updates.items():
        await _upsert_environment_value(session, environment, key, value)
    await session.flush()
    return await read_settings(session)


async def preview_request(request: ChzAggregationRegistrationRequest) -> dict[str, Any]:
    normalized = _normalize_request(request)
    return _preview_response(normalized)


async def preview_file(
    content: bytes,
    *,
    file_name: str | None,
    order_number: str | None,
    source_system: str,
    source_document_id: str | None,
) -> dict[str, Any]:
    normalized = _normalize_file(
        content,
        file_name=file_name,
        order_number=order_number,
        source_system=source_system,
        source_document_id=source_document_id,
    )
    return _preview_response(normalized)


async def register_request(session: AsyncSession, request: ChzAggregationRegistrationRequest) -> tuple[ChzAggregationRegistration, dict[str, Any] | None, list[str]]:
    normalized = _normalize_request(request)
    return await _register_normalized(session, normalized)


async def register_file(
    session: AsyncSession,
    content: bytes,
    *,
    file_name: str | None,
    order_number: str | None,
    source_system: str,
    source_document_id: str | None,
    comment: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> tuple[ChzAggregationRegistration, dict[str, Any] | None, list[str]]:
    normalized = _normalize_file(
        content,
        file_name=file_name,
        order_number=order_number,
        source_system=source_system,
        source_document_id=source_document_id,
        comment=comment,
        extra_metadata=extra_metadata,
    )
    return await _register_normalized(session, normalized)


async def pull_from_dnp(session: AsyncSession, request: ChzDnpPullRequest) -> ChzDnpPullResponse:
    config = await _dnp_pull_runtime_config(session)
    if not config.export_url:
        raise BadRequestError(
            "DnP packed codes export is not configured: set CHZ_DNP_PACKED_CODES_EXPORT_URL "
            "in the environment or as a variable of the current OMH environment"
        )
    order_number = request.order_number_1c.strip()
    payload = {
        "order_number_1c": order_number,
        "date_from": request.date_from.isoformat() if request.date_from else None,
        "date_to": request.date_to.isoformat() if request.date_to else None,
        "only_new": request.only_new,
        # The DnP side must mark rows as exported only after 1C actually consumed
        # the data, so OMH never sets mark_exported itself.
        "mark_exported": False,
    }
    event, run, step = await _start_dnp_pull_event(session, order_number, payload)
    try:
        data = await _request_dnp_packed_codes(config, payload)
        result = ChzDnpPullResponse.model_validate(data)
        if result.ok is not True:
            raise BadRequestError(f"DnP packed codes export was not successful: {str(data)[:500]}")
    except (BadRequestError, ValidationError) as exc:
        await _finish_dnp_pull_event(session, event, run, step, error=str(exc))
        await session.commit()
        if isinstance(exc, BadRequestError):
            raise
        raise BadRequestError("DnP response does not match the packed codes export contract") from exc
    await _finish_dnp_pull_event(session, event, run, step, result=result)
    result.event_id = event.id
    result.timeline_url = f"/events/{event.id}"
    return result


async def _request_dnp_packed_codes(config: ChzDnpPullRuntimeConfig, payload: dict[str, Any]) -> dict[str, Any]:
    headers: dict[str, str] = {}
    shared_secret = (get_settings().dnp_shared_secret or "").strip()
    if shared_secret:
        headers["X-OMH-Token"] = shared_secret
    try:
        async with httpx.AsyncClient(timeout=config.timeout_seconds) as client:
            response = await client.post(config.export_url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        raise BadRequestError(f"DnP packed codes export request failed: {exc}") from exc
    if response.status_code >= 400:
        raise BadRequestError(f"DnP rejected packed codes export with HTTP {response.status_code}: {response.text[:1000]}")
    try:
        data = response.json()
    except ValueError as exc:
        raise BadRequestError("DnP returned a non-JSON response for packed codes export") from exc
    if not isinstance(data, dict):
        raise BadRequestError("DnP returned an unexpected response shape for packed codes export")
    return data


async def _start_dnp_pull_event(session: AsyncSession, order_number: str, payload: dict[str, Any]) -> tuple[IntegrationEvent, EventRun, EventStep]:
    now = datetime.now(UTC)
    event = IntegrationEvent(
        correlation_id=f"chz-dnp-pull:{order_number}:{uuid4()}",
        source_system="1C ERP",
        target_system="DnP",
        event_type="chz.dnp_packed_codes_pull",
        entity_type="ChzDnpPackedCodesPull",
        entity_id=order_number,
        status=EventStatus.PROCESSING,
    )
    session.add(event)
    await session.flush()
    run = EventRun(event_id=event.id, run_number=1, mode=RunMode.NORMAL, status=RunStatus.RUNNING, started_at=now)
    session.add(run)
    await session.flush()
    step = EventStep(
        run_id=run.id,
        step_order=1,
        step_name="dnp_packed_codes_export",
        status=StepStatus.RUNNING,
        started_at=now,
        step_config_json={"request": payload},
    )
    session.add(step)
    await session.flush()
    return event, run, step


async def _finish_dnp_pull_event(
    session: AsyncSession,
    event: IntegrationEvent,
    run: EventRun,
    step: EventStep,
    *,
    result: ChzDnpPullResponse | None = None,
    error: str | None = None,
) -> None:
    now = datetime.now(UTC)
    step.finished_at = now
    run.finished_at = now
    if step.started_at is not None:
        step.duration_ms = int((now - step.started_at).total_seconds() * 1000)
    if error is not None:
        step.status = StepStatus.FAILED
        step.error_code = "DNP_PULL_FAILED"
        step.error_message = error[:1000]
        run.status = RunStatus.FAILED
        event.status = EventStatus.FAILED
        content: dict[str, Any] = {"error": error[:1000]}
        name = "dnp_packed_codes_export_error"
    else:
        step.status = StepStatus.SUCCESS
        run.status = RunStatus.SUCCESS
        event.status = EventStatus.SUCCESS
        tsv_sha256 = hashlib.sha256((result.tsv_text_base64 or "").encode("ascii")).hexdigest() if result else None
        # Only metadata is stored here; the marking codes themselves stay in the
        # 1C response and are not persisted as an artifact.
        content = {
            "order_number_1c": result.order_number_1c if result else None,
            "order_name_dnp": result.order_name_dnp if result else None,
            "codes_count": result.codes_count if result else None,
            "boxes_count": result.boxes_count if result else None,
            "tsv_text_base64_sha256": tsv_sha256,
        }
        name = "dnp_packed_codes_export_result"
    session.add(
        Artifact(
            event_id=event.id,
            run_id=run.id,
            step_id=step.id,
            artifact_type=ArtifactType.INCOMING_RESPONSE.value if error is None else ArtifactType.ERROR_DETAILS.value,
            name=name,
            content_json=content,
            content_hash=artifact_content_hash(content),
            size_bytes=artifact_content_size(content),
        )
    )
    await session.flush()


async def _register_normalized(
    session: AsyncSession, normalized: NormalizedAggregation
) -> tuple[ChzAggregationRegistration, dict[str, Any] | None, list[str]]:
    config = await _runtime_config(session)
    existing: ChzAggregationRegistration | None = None
    if normalized.source_document_id:
        existing = await session.scalar(
            select(ChzAggregationRegistration)
            .where(
                ChzAggregationRegistration.source_system == normalized.source_system,
                ChzAggregationRegistration.source_document_id == normalized.source_document_id,
                ChzAggregationRegistration.content_sha256 == normalized.content_sha256,
            )
            .order_by(ChzAggregationRegistration.created_at.desc())
            .limit(1)
        )
    if existing is not None and existing.status == "forwarded":
        prev_action = (existing.metadata_json or {}).get("onec_forward") or {}
        return existing, prev_action.get("response"), list(normalized.warnings)

    if existing is not None:
        record = existing
        attempts = int((record.metadata_json or {}).get("attempts") or 1) + 1
        record.status = "prepared"
        record.error_message = None
        record.metadata_json = {
            **(record.metadata_json or {}),
            **normalized.metadata_json,
            "warnings": normalized.warnings,
            "duplicate_codes": normalized.duplicate_codes,
            "sample": _sample(normalized),
            "attempts": attempts,
        }
    else:
        record = ChzAggregationRegistration(
            source_system=normalized.source_system,
            source_document_id=normalized.source_document_id,
            source_file_name=normalized.source_file_name,
            order_number_1c=normalized.order_number_1c,
            order_number_external=normalized.order_number_external,
            total_codes=normalized.total_codes,
            total_aggregates=normalized.total_aggregates,
            content_sha256=normalized.content_sha256,
            status="prepared",
            metadata_json={
                **normalized.metadata_json,
                "warnings": normalized.warnings,
                "duplicate_codes": normalized.duplicate_codes,
                "sample": _sample(normalized),
                "attempts": 1,
            },
        )
        session.add(record)
    await session.flush()

    onec_payload = _onec_payload(record, normalized)
    event, run, step, payload_artifact = await _start_forward_event(session, record, onec_payload)

    try:
        config = await _resolve_onec_token(session, config)
        action = await _forward_to_onec(config, record, normalized)
    except secrets_service.SecretResolutionError:
        action = {
            "status": "failed",
            "delivery_attempted": False,
            "retryable": False,
            "error_code": "SECRET_RESOLUTION_FAILED",
            "error": "Не удалось прочитать данные авторизации 1С.",
        }

    _apply_forward_action(record, action, event_id=event.id, payload_artifact_id=payload_artifact.id, automatic=False)
    await _finish_forward_event(session, event, run, step, record, action)
    await session.flush()
    combined_warnings = list(normalized.warnings)
    for w in action.get("warnings") or []:
        if isinstance(w, str) and w not in combined_warnings:
            combined_warnings.append(w)
    return record, action.get("response"), combined_warnings


async def check_onec_health(session: AsyncSession) -> ChzAggregationHealthResponse:
    config = await _runtime_config(session)
    health_url = _derive_onec_endpoint(config.onec_url, "/health")
    if not config.onec_enabled:
        return ChzAggregationHealthResponse(
            ok=False,
            onec_enabled=False,
            health_url=health_url,
            error="Пересылка в 1С выключена в настройках OMH.",
        )
    if not health_url:
        return ChzAggregationHealthResponse(
            ok=False,
            onec_enabled=True,
            health_url="",
            error="Не указан CHZ_AGGREGATION_ONEC_URL.",
        )
    try:
        config = await _resolve_onec_token(session, config)
    except secrets_service.SecretResolutionError:
        return ChzAggregationHealthResponse(
            ok=False,
            onec_enabled=True,
            health_url=health_url,
            error="Не удалось прочитать данные авторизации 1С.",
        )
    headers = {"Accept": "application/json"}
    if config.onec_token:
        headers[config.onec_header_name] = config.onec_token
    try:
        async with httpx.AsyncClient(timeout=min(config.onec_timeout_seconds, 15.0)) as client:
            response = await client.get(health_url, headers=headers)
    except httpx.HTTPError as exc:
        return ChzAggregationHealthResponse(
            ok=False,
            onec_enabled=True,
            health_url=health_url,
            error=f"Ошибка соединения с 1С: {exc}",
        )
    try:
        data = response.json()
    except ValueError:
        data = None
    if not response.is_success or not isinstance(data, dict):
        return ChzAggregationHealthResponse(
            ok=False,
            onec_enabled=True,
            health_url=health_url,
            http_status=response.status_code,
            error=f"1С ответила HTTP {response.status_code}",
        )
    return ChzAggregationHealthResponse(
        ok=bool(data.get("ok")),
        onec_enabled=True,
        health_url=health_url,
        http_status=response.status_code,
        extension_version=data.get("extension_version"),
        has_register_rights=data.get("has_register_rights"),
        has_document_rights=data.get("has_document_rights"),
        details=data,
    )


async def reconcile_registration(session: AsyncSession, registration_id: UUID) -> ChzAggregationReconcileResponse:
    record = await session.get(ChzAggregationRegistration, registration_id)
    if record is None:
        raise NotFoundError(f"CHZ aggregation registration {registration_id} not found")
    if record.status == "forwarded":
        return ChzAggregationReconcileResponse(
            ok=True,
            status=record.status,
            exists_in_1c=True,
            message="Отправка уже подтверждена в 1С.",
            registration=record,
            onec_status=(record.metadata_json or {}).get("onec_forward", {}).get("response"),
        )

    config = await _runtime_config(session)
    status_url = _derive_onec_endpoint(config.onec_url, "/aggregation/status")
    if not status_url:
        raise BadRequestError("В OMH не указан адрес HTTP-сервиса 1С (CHZ_AGGREGATION_ONEC_URL).")
    try:
        config = await _resolve_onec_token(session, config)
    except secrets_service.SecretResolutionError as exc:
        raise BadRequestError("Не удалось прочитать данные авторизации 1С.") from exc

    headers = {"Accept": "application/json"}
    if config.onec_token:
        headers[config.onec_header_name] = config.onec_token
    params = {"order_number": record.order_number_1c, "content_sha256": record.content_sha256}
    try:
        async with httpx.AsyncClient(timeout=min(config.onec_timeout_seconds, 30.0)) as client:
            response = await client.get(status_url, params=params, headers=headers)
    except httpx.HTTPError as exc:
        return ChzAggregationReconcileResponse(
            ok=False,
            status=record.status,
            exists_in_1c=None,
            message=f"Не удалось опросить 1С: {exc}",
            registration=record,
        )

    try:
        data = response.json()
    except ValueError:
        data = None
    if not response.is_success or not isinstance(data, dict) or data.get("ok") is not True:
        return ChzAggregationReconcileResponse(
            ok=False,
            status=record.status,
            exists_in_1c=None,
            message=f"1С не вернула статус пакета (HTTP {response.status_code}). Возможно, расширение CHZНанесениеДнП ещё не обновлено.",
            registration=record,
            onec_status=data if isinstance(data, dict) else None,
        )

    now = datetime.now(UTC)
    meta = dict(record.metadata_json or {})
    forward = dict(meta.get("onec_forward") or {})
    forward["reconciled_at"] = now.isoformat()
    forward["reconcile_status"] = data

    exists = bool(data.get("exists"))
    if exists and not data.get("marked_for_deletion"):
        record.status = "forwarded"
        record.forwarded_at = record.forwarded_at or now
        record.error_message = None
        forward["status"] = "success"
        forward["http_status"] = 200
        forward["reconciled_from_1c"] = True
        forward["confirmed_absent_in_1c"] = False
        forward["response"] = {
            "success": True,
            "status": "draft",
            "document_id": data.get("document_id"),
            "document_number": data.get("document_number"),
            "order_number_1c": record.order_number_1c,
            "total_codes": data.get("total_codes", record.total_codes),
            "total_aggregates": data.get("total_aggregates", record.total_aggregates),
            "reconciled": True,
        }
        if meta.get("forward_retry"):
            meta["forward_retry"] = {**meta["forward_retry"], "status": "succeeded", "next_retry_at": None}
        msg = f"1С подтвердила наличие документа {data.get('document_number') or data.get('document_id')}."
    elif exists and data.get("marked_for_deletion"):
        forward["confirmed_absent_in_1c"] = False
        forward["error_code"] = "RECEIPT_DOCUMENT_DELETED"
        msg = f"В 1С найдена квитанция, но документ {data.get('document_number') or ''} помечен на удаление."
    else:
        forward["confirmed_absent_in_1c"] = True
        msg = "1С подтвердила, что пакет не записан в регистре квитанций. Можно безопасно повторить отправку."

    meta["onec_forward"] = forward
    record.metadata_json = meta
    await session.flush()
    return ChzAggregationReconcileResponse(
        ok=True,
        status=record.status,
        exists_in_1c=exists,
        message=msg,
        registration=record,
        onec_status=data,
    )


async def retry_registration(
    session: AsyncSession,
    registration_id: UUID,
    *,
    automatic: bool = False,
) -> tuple[ChzAggregationRegistration, dict[str, Any] | None, list[str]]:
    record = await session.get(ChzAggregationRegistration, registration_id)
    if record is None:
        raise NotFoundError(f"CHZ aggregation registration {registration_id} not found")
    if record.status == "forwarded":
        prev_action = (record.metadata_json or {}).get("onec_forward") or {}
        return record, prev_action.get("response"), []

    meta = dict(record.metadata_json or {})
    artifact_id_raw = meta.get("payload_artifact_id")
    payload: dict[str, Any] | None = None
    if artifact_id_raw:
        try:
            artifact = await session.get(Artifact, UUID(str(artifact_id_raw)))
            if artifact is not None and isinstance(artifact.content_json, dict):
                payload = artifact.content_json
        except ValueError:
            payload = None
    if payload is None:
        raise BadRequestError("Для этой регистрации не сохранён исходный пакет. Повторите отправку из D&P.")

    config = await _runtime_config(session)
    event, run, step, _ = await _start_forward_event(session, record, payload, existing_artifact_id=artifact_id_raw)
    try:
        config = await _resolve_onec_token(session, config)
        action = await _post_payload_to_onec(config, payload)
    except secrets_service.SecretResolutionError:
        action = {
            "status": "failed",
            "delivery_attempted": False,
            "retryable": False,
            "error_code": "SECRET_RESOLUTION_FAILED",
            "error": "Не удалось прочитать данные авторизации 1С.",
        }

    meta["attempts"] = int(meta.get("attempts") or 1) + 1
    record.metadata_json = meta
    _apply_forward_action(record, action, event_id=event.id, payload_artifact_id=artifact_id_raw, automatic=automatic)
    await _finish_forward_event(session, event, run, step, record, action)
    await session.flush()
    return record, action.get("response"), list(action.get("warnings") or [])


async def claim_due_forward_retry(session: AsyncSession) -> UUID | None:
    settings = get_settings()
    if not settings.chz_aggregation_forward_retry_enabled:
        return None
    now = datetime.now(UTC)
    result = await session.execute(
        select(ChzAggregationRegistration)
        .where(ChzAggregationRegistration.status == "failed")
        .order_by(ChzAggregationRegistration.updated_at.asc())
        .limit(50)
    )
    for record in result.scalars().all():
        meta = dict(record.metadata_json or {})
        retry = meta.get("forward_retry")
        if not isinstance(retry, dict) or retry.get("status") != "pending":
            continue
        next_at_raw = retry.get("next_retry_at")
        if not next_at_raw:
            continue
        try:
            next_at = datetime.fromisoformat(str(next_at_raw))
        except ValueError:
            continue
        if next_at <= now:
            retry_copy = {**retry, "status": "in_progress", "claimed_at": now.isoformat()}
            meta["forward_retry"] = retry_copy
            record.metadata_json = meta
            await session.flush()
            return record.id
    return None


def _normalize_request(request: ChzAggregationRegistrationRequest) -> NormalizedAggregation:
    rows: list[tuple[str, str]] = []
    if request.rows:
        for row in request.rows:
            code = _code_from_sources(row.full_code or row.code, row.full_code_base64)
            rows.append((code, row.aggregate_code))
    if request.aggregates:
        for group in request.aggregates:
            if group.codes is not None:
                for code in group.codes:
                    rows.append((_normalize_code(code), group.aggregate_code))
            if group.full_codes_base64 is not None:
                for encoded in group.full_codes_base64:
                    rows.append((_decode_base64_code(encoded), group.aggregate_code))

    order_1c, order_external = _resolve_order_numbers(
        request.order_number_1c or request.order_number,
        request.order_number_external,
        request.source_file_name,
    )
    return _build_normalized(
        rows,
        order_number_1c=order_1c,
        order_number_external=order_external,
        source_file_name=request.source_file_name,
        source_system=request.source_system,
        source_document_id=request.source_document_id,
        metadata_json=request.metadata_json,
    )


def _normalize_file(
    content: bytes,
    *,
    file_name: str | None,
    order_number: str | None,
    source_system: str,
    source_document_id: str | None,
    comment: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> NormalizedAggregation:
    if not content:
        raise BadRequestError("Aggregation file is empty")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise BadRequestError("Aggregation file must be UTF-8 text") from exc

    rows: list[tuple[str, str]] = []
    for index, raw_line in enumerate(text.split("\n"), start=1):
        line = raw_line.rstrip("\r")
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 2:
            raise BadRequestError(f"Line {index} must contain exactly two tab-separated columns: code and aggregate code")
        rows.append((_normalize_code(parts[0]), _normalize_aggregate_code(parts[1], index)))
    if not rows:
        raise BadRequestError("Aggregation file does not contain code rows")

    order_1c, order_external = _resolve_order_numbers(order_number, None, file_name)
    metadata_json: dict[str, Any] = {"input_format": "tab_separated_file"}
    if isinstance(extra_metadata, dict):
        metadata_json.update(extra_metadata)
    if comment and comment.strip():
        metadata_json["comment"] = comment.strip()
    return _build_normalized(
        rows,
        order_number_1c=order_1c,
        order_number_external=order_external,
        source_file_name=file_name,
        source_system=source_system,
        source_document_id=source_document_id,
        metadata_json=metadata_json,
    )


def _build_normalized(
    rows: list[tuple[str, str]],
    *,
    order_number_1c: str,
    order_number_external: str | None,
    source_file_name: str | None,
    source_system: str,
    source_document_id: str | None,
    metadata_json: dict[str, Any],
) -> NormalizedAggregation:
    if not rows:
        raise BadRequestError("No aggregation rows were supplied")

    warnings: list[str] = []
    seen_codes: set[str] = set()
    duplicate_codes = 0
    normalized_rows: list[dict[str, str]] = []
    grouped: dict[str, list[str]] = {}
    for index, (code, aggregate_code) in enumerate(rows, start=1):
        if code in seen_codes:
            duplicate_codes += 1
            warnings.append(f"Duplicate marking code skipped at row {index}")
            continue
        seen_codes.add(code)
        normalized_rows.append({"code": code, "aggregate_code": aggregate_code})
        grouped.setdefault(aggregate_code, []).append(code)

    if not normalized_rows:
        raise BadRequestError("All aggregation rows are duplicates")

    groups = [
        {
            "aggregate_code": aggregate_code,
            "codes_count": len(codes),
            "full_codes_base64": [_encode_base64_code(code) for code in codes],
        }
        for aggregate_code, codes in grouped.items()
    ]
    content_hash = hashlib.sha256(_canonical_hash_payload(normalized_rows)).hexdigest()
    return NormalizedAggregation(
        order_number_1c=order_number_1c,
        order_number_external=order_number_external,
        source_file_name=source_file_name,
        source_system=source_system,
        source_document_id=source_document_id,
        rows=normalized_rows,
        groups=groups,
        content_sha256=content_hash,
        duplicate_codes=duplicate_codes,
        warnings=warnings,
        metadata_json=metadata_json,
    )


async def _forward_to_onec(
    config: ChzAggregationRuntimeConfig,
    record: ChzAggregationRegistration,
    normalized: NormalizedAggregation,
) -> dict[str, Any]:
    return await _post_payload_to_onec(config, _onec_payload(record, normalized))


async def _post_payload_to_onec(
    config: ChzAggregationRuntimeConfig,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if not config.onec_enabled:
        return {"status": "skipped", "reason": "onec_forward_disabled", "delivery_attempted": False}
    if not config.onec_url:
        return {"status": "failed", "reason": "CHZ_AGGREGATION_ONEC_URL is not configured", "delivery_attempted": False, "retryable": False}
    headers = {"Content-Type": "application/json"}
    if config.onec_token:
        headers[config.onec_header_name] = config.onec_token
    try:
        async with httpx.AsyncClient(timeout=config.onec_timeout_seconds) as client:
            response = await client.post(config.onec_url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        return {
            "status": "failed",
            "url": config.onec_url,
            "delivery_attempted": True,
            "retryable": True,
            "error_code": "NETWORK_ERROR",
            "error": f"1C request failed: {exc}",
        }

    action: dict[str, Any] = {
        "url": config.onec_url,
        "http_status": response.status_code,
        "delivery_attempted": True,
        "retryable": response.status_code in RETRYABLE_HTTP_STATUSES,
    }
    try:
        result = response.json()
    except ValueError:
        result = None

    if isinstance(result, dict):
        if isinstance(result.get("extension_version"), str):
            action["extension_version"] = result["extension_version"][:64]
        if isinstance(result.get("duration_ms"), (int, float)):
            action["duration_ms"] = int(result["duration_ms"])
        if isinstance(result.get("stage"), str) and result["stage"].strip():
            action["stage"] = result["stage"].strip()[:120]
        if isinstance(result.get("error_code"), str) and result["error_code"].strip():
            action["error_code"] = result["error_code"].strip()[:64]
        if isinstance(result.get("diagnostics"), dict):
            action["diagnostics"] = result["diagnostics"]
        if isinstance(result.get("warnings"), list):
            action["warnings"] = [str(w)[:400] for w in result["warnings"][:20] if w]

    if not response.is_success:
        action["status"] = "failed"
        action["error"] = f"1С ответила HTTP {response.status_code}."
        if isinstance(result, dict) and result.get("success") is False:
            error_id = result.get("error_id")
            if isinstance(error_id, str) and UUID_RE.fullmatch(error_id):
                action["error_id"] = error_id
            if 400 <= response.status_code < 500:
                reason = result.get("error")
                if isinstance(reason, str) and 0 < len(reason) <= 2000:
                    clean_reason = " ".join(reason.split())
                    action["rejection_message"] = clean_reason
                    action["error"] += f" {clean_reason}"
                action["retryable"] = response.status_code in RETRYABLE_HTTP_STATUSES
                action["confirmed_rejected_by_1c"] = response.status_code not in RETRYABLE_HTTP_STATUSES
            elif response.status_code == 500:
                brief = result.get("brief_error")
                if isinstance(brief, str) and brief.strip():
                    clean_brief = " ".join(brief.split())[:500]
                    action["brief_error"] = clean_brief
                if action.get("error_id"):
                    action["confirmed_rejected_by_1c"] = True
                    action["retryable"] = False
                if action.get("stage"):
                    action["error"] += f" Этап: {action['stage']}."
                if action.get("brief_error"):
                    action["error"] += f" {action['brief_error']}"
                if action.get("error_id"):
                    action["error"] += f" ID ошибки: {action['error_id']}."
        return action

    # An HTTP response can be a login page or a business rejection, even with status 200.
    if not isinstance(result, dict):
        return {**action, "status": "failed", "retryable": False, "error": "Ответ 1С не содержит подтверждения в формате JSON."}
    flags = [result[key] for key in ("success", "ok") if key in result]
    status = str(result.get("status", "")).strip().lower()
    if (
        response.status_code == 202 or not flags or any(flag is not True for flag in flags)
        or result.get("error") or status in {"queued", "pending", "failed", "rejected", "error"}
    ):
        return {**action, "status": "failed", "retryable": False, "response": result, "error": "1С не подтвердила приём отчёта."}
    return {
        **action,
        "status": "success",
        "retryable": False,
        "document_id": result.get("document_id"),
        "document_number": result.get("document_number"),
        "response": result,
    }


async def _resolve_onec_token(
    session: AsyncSession, config: ChzAggregationRuntimeConfig
) -> ChzAggregationRuntimeConfig:
    if config.onec_enabled and config.onec_url and config.onec_token_ref:
        token = await secrets_service.SecretResolver(session).resolve_value({"$secret": config.onec_token_ref})
        return replace(config, onec_token=token)
    return config


def _derive_onec_endpoint(onec_url: str, suffix: str) -> str:
    clean = (onec_url or "").strip().rstrip("/")
    if not clean:
        return ""
    if clean.endswith("/aggregation"):
        base = clean[: -len("/aggregation")]
    else:
        base = clean
    return f"{base}{suffix}"


def _apply_forward_action(
    record: ChzAggregationRegistration,
    action: dict[str, Any],
    *,
    event_id: UUID | None,
    payload_artifact_id: UUID | str | None,
    automatic: bool,
) -> None:
    now = datetime.now(UTC)
    meta = dict(record.metadata_json or {})
    if event_id is not None:
        meta["event_id"] = str(event_id)
        meta["timeline_url"] = f"/events/{event_id}"
    if payload_artifact_id is not None:
        meta["payload_artifact_id"] = str(payload_artifact_id)
    meta["onec_forward"] = action

    prev_retry = dict(meta.get("forward_retry") or {})
    settings = get_settings()

    if action["status"] == "success":
        record.status = "forwarded"
        record.forwarded_at = now
        record.error_message = None
        if prev_retry:
            meta["forward_retry"] = {**prev_retry, "status": "succeeded", "next_retry_at": None, "finished_at": now.isoformat()}
    else:
        record.status = action["status"]
        record.error_message = action.get("error") or action.get("reason")
        if action.get("retryable") and settings.chz_aggregation_forward_retry_enabled:
            attempts = int(prev_retry.get("attempts") or 0) + (1 if automatic else 0)
            max_attempts = max(1, int(settings.chz_aggregation_forward_retry_max_attempts))
            if attempts < max_attempts:
                base_delay = max(10, int(settings.chz_aggregation_forward_retry_base_delay_seconds))
                max_delay = max(base_delay, int(settings.chz_aggregation_forward_retry_max_delay_seconds))
                delay = min(max_delay, base_delay * (2 ** attempts))
                meta["forward_retry"] = {
                    "status": "pending",
                    "attempts": attempts,
                    "max_attempts": max_attempts,
                    "next_retry_at": (now + timedelta(seconds=delay)).isoformat(),
                    "last_error": (record.error_message or "")[:400],
                }
            else:
                meta["forward_retry"] = {
                    "status": "exhausted",
                    "attempts": attempts,
                    "max_attempts": max_attempts,
                    "next_retry_at": None,
                    "last_error": (record.error_message or "")[:400],
                }
        elif prev_retry:
            meta["forward_retry"] = {
                **prev_retry,
                "status": "stopped",
                "next_retry_at": None,
                "last_error": (record.error_message or "")[:400],
            }
    record.metadata_json = meta


async def _start_forward_event(
    session: AsyncSession,
    record: ChzAggregationRegistration,
    onec_payload: dict[str, Any],
    *,
    existing_artifact_id: UUID | str | None = None,
) -> tuple[IntegrationEvent, EventRun, EventStep, Artifact | None]:
    now = datetime.now(UTC)
    event = IntegrationEvent(
        correlation_id=f"chz-aggregation:{record.order_number_1c}:{record.id}:{uuid4()}",
        source_system=record.source_system,
        target_system="1C ERP",
        event_type="chz.aggregation_forward_to_1c",
        entity_type="ChzAggregationRegistration",
        entity_id=record.source_document_id or record.order_number_1c,
        status=EventStatus.PROCESSING,
    )
    session.add(event)
    await session.flush()
    run = EventRun(event_id=event.id, run_number=1, mode=RunMode.NORMAL, status=RunStatus.RUNNING, started_at=now)
    session.add(run)
    await session.flush()
    step = EventStep(
        run_id=run.id,
        step_order=1,
        step_name="onec_chz_aggregation_post",
        status=StepStatus.RUNNING,
        started_at=now,
        step_config_json={
            "registration_id": str(record.id),
            "order_number_1c": record.order_number_1c,
            "total_codes": record.total_codes,
            "total_aggregates": record.total_aggregates,
            "content_sha256": record.content_sha256,
        },
    )
    session.add(step)
    await session.flush()
    artifact: Artifact | None = None
    if existing_artifact_id is None:
        artifact = Artifact(
            event_id=event.id,
            run_id=run.id,
            step_id=step.id,
            artifact_type=ArtifactType.OUTGOING_REQUEST.value,
            name="chz_aggregation_onec_payload",
            content_json=onec_payload,
            content_hash=artifact_content_hash(onec_payload),
            size_bytes=artifact_content_size(onec_payload),
        )
        session.add(artifact)
        await session.flush()
    return event, run, step, artifact


async def _finish_forward_event(
    session: AsyncSession,
    event: IntegrationEvent,
    run: EventRun,
    step: EventStep,
    record: ChzAggregationRegistration,
    action: dict[str, Any],
) -> None:
    now = datetime.now(UTC)
    step.finished_at = now
    run.finished_at = now
    if step.started_at is not None:
        step.duration_ms = int((now - step.started_at).total_seconds() * 1000)
    if action.get("status") == "success":
        step.status = StepStatus.SUCCESS
        run.status = RunStatus.SUCCESS
        event.status = EventStatus.SUCCESS
        artifact_type = ArtifactType.INCOMING_RESPONSE.value
        name = "onec_chz_aggregation_response"
    else:
        step.status = StepStatus.FAILED
        step.error_code = str(action.get("error_code") or f"ONEC_HTTP_{action.get('http_status') or 'ERR'}")[:64]
        step.error_message = str(action.get("error") or action.get("reason") or "1C forward failed")[:1000]
        run.status = RunStatus.FAILED
        event.status = EventStatus.FAILED
        artifact_type = ArtifactType.ERROR_DETAILS.value
        name = "onec_chz_aggregation_error"
    content = {
        "registration_id": str(record.id),
        "order_number_1c": record.order_number_1c,
        "status": record.status,
        "http_status": action.get("http_status"),
        "error_code": action.get("error_code"),
        "stage": action.get("stage"),
        "error_id": action.get("error_id"),
        "error": action.get("error"),
        "brief_error": action.get("brief_error"),
        "diagnostics": action.get("diagnostics"),
        "warnings": action.get("warnings"),
        "document_id": action.get("document_id"),
        "document_number": action.get("document_number"),
    }
    session.add(
        Artifact(
            event_id=event.id,
            run_id=run.id,
            step_id=step.id,
            artifact_type=artifact_type,
            name=name,
            content_json=content,
            content_hash=artifact_content_hash(content),
            size_bytes=artifact_content_size(content),
        )
    )
    await session.flush()


def _onec_payload(record: ChzAggregationRegistration, normalized: NormalizedAggregation) -> dict[str, Any]:
    return {
        "omh": {
            "event_id": str(record.id),
            "correlation_id": f"chz-aggregation:{normalized.order_number_1c}:{record.id}",
            "event_type": "ChestniyZnakAggregationCodesReceived",
            "entity_type": "ChzAggregationRegistration",
            "entity_id": normalized.source_document_id or normalized.order_number_1c,
            "source_system": "Open Manufacturing Hub",
            "target_system": "1C ERP",
            "sent_at": datetime.now(UTC).isoformat(),
        },
        "payload": {
            "source_system": normalized.source_system,
            "source_document_id": normalized.source_document_id,
            "source_file_name": normalized.source_file_name,
            "order_number_1c": normalized.order_number_1c,
            "order_number_external": normalized.order_number_external,
            "total_codes": normalized.total_codes,
            "total_aggregates": normalized.total_aggregates,
            "content_sha256": normalized.content_sha256,
            "aggregates": normalized.groups,
            "metadata_json": normalized.metadata_json,
        },
    }


def _preview_response(normalized: NormalizedAggregation) -> dict[str, Any]:
    return {
        "success": True,
        "status": "preview",
        "order_number_1c": normalized.order_number_1c,
        "order_number_external": normalized.order_number_external,
        "total_codes": normalized.total_codes,
        "total_aggregates": normalized.total_aggregates,
        "content_sha256": normalized.content_sha256,
        "duplicate_codes": normalized.duplicate_codes,
        "warnings": normalized.warnings,
        "sample": _sample(normalized),
    }


def _sample(normalized: NormalizedAggregation) -> dict[str, Any]:
    first_group = normalized.groups[0] if normalized.groups else {}
    first_row = normalized.rows[0] if normalized.rows else {}
    return {
        "first_aggregate_code": first_group.get("aggregate_code"),
        "first_aggregate_codes_count": first_group.get("codes_count"),
        "first_code_preview": str(first_row.get("code", "")).replace(GS, "<GS>")[:120],
    }


def _code_from_sources(code: str | None, full_code_base64: str | None) -> str:
    if full_code_base64 is not None:
        return _decode_base64_code(full_code_base64)
    return _normalize_code(code or "")


def _decode_base64_code(value: str) -> str:
    try:
        raw = base64.b64decode(str(value).strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BadRequestError("Full marking code is not valid Base64") from exc
    try:
        return _normalize_code(raw.decode("ascii"))
    except UnicodeDecodeError as exc:
        raise BadRequestError("Full marking code contains non-ASCII bytes") from exc


def _encode_base64_code(code: str) -> str:
    return base64.b64encode(code.encode("ascii")).decode("ascii")


def _normalize_code(value: str) -> str:
    code = str(value).strip(" \t")
    code = code.replace("<GS>", GS).replace("{GS}", GS).replace("[GS]", GS)
    if "\n" in code or "\r" in code:
        raise BadRequestError("Marking code contains a newline")
    if not code.startswith("01"):
        raise BadRequestError("Marking code does not start with GS1 AI 01")
    try:
        code.encode("ascii")
    except UnicodeEncodeError as exc:
        raise BadRequestError("Marking code must contain only ASCII characters and GS separators") from exc
    return code


def _normalize_aggregate_code(value: str, index: int) -> str:
    aggregate_code = str(value).strip()
    if not aggregate_code:
        raise BadRequestError(f"Aggregate code at line {index} is empty")
    if "\n" in aggregate_code or "\r" in aggregate_code:
        raise BadRequestError(f"Aggregate code at line {index} contains a newline")
    return aggregate_code


def _resolve_order_numbers(order_number: str | None, order_number_external: str | None, file_name: str | None) -> tuple[str, str | None]:
    source = (order_number or "").strip()
    external = (order_number_external or "").strip() or None
    if not source and file_name:
        source = _order_from_file_name(file_name)
    if not source:
        raise BadRequestError("order_number is required or must be present in file name")
    order_1c = _order_to_1c_format(source)
    external = external or _order_to_external_format(source)
    return order_1c, external


def _order_from_file_name(file_name: str) -> str:
    match = re.search(r"(\d{2})-(\d{4})[_/-](\d{4})", file_name)
    if match:
        return f"{match.group(1)}{match.group(2)}/{match.group(3)}"
    match = re.search(r"(\d{6})[_/-](\d{4})", file_name)
    if match:
        return f"{match.group(1)}/{match.group(2)}"
    raise BadRequestError("order_number is not provided and cannot be read from file name")


def _order_to_1c_format(value: str) -> str:
    normalized = value.strip().replace("_", "/")
    match = re.fullmatch(r"(\d{2})-(\d{4})/(\d{4})", normalized)
    if match:
        return f"{match.group(1)}{match.group(2)}/{match.group(3)}"
    match = re.fullmatch(r"(\d{6})[-/](\d{4})", normalized)
    if match:
        return f"{match.group(1)}/{match.group(2)}"
    return normalized


def _order_to_external_format(value: str) -> str:
    normalized = value.strip().replace("_", "/")
    match = re.fullmatch(r"(\d{6})/(\d{4})", _order_to_1c_format(normalized))
    if match:
        return f"{match.group(1)[:2]}-{match.group(1)[2:]}/{match.group(2)}"
    return normalized


def _canonical_hash_payload(rows: list[dict[str, str]]) -> bytes:
    lines = [f"{row['code']}\t{row['aggregate_code']}" for row in rows]
    return "\n".join(lines).encode("ascii")


async def _runtime_config(session: AsyncSession) -> ChzAggregationRuntimeConfig:
    settings = get_settings()
    values = await _environment_values(session)
    token = values.get("CHZ_AGGREGATION_ONEC_TOKEN")
    return ChzAggregationRuntimeConfig(
        onec_enabled=_config_str(values, "CHZ_AGGREGATION_ONEC_ENABLED", "true").strip().lower() in {"true", "1", "yes", "on"},
        onec_url=_config_str(values, "CHZ_AGGREGATION_ONEC_URL", settings.chz_aggregation_onec_url),
        onec_header_name=_config_str(values, "CHZ_AGGREGATION_ONEC_HEADER_NAME", settings.chz_aggregation_onec_header_name) or "X-OMH-Token",
        onec_token=_config_str(values, "CHZ_AGGREGATION_ONEC_TOKEN", settings.chz_aggregation_onec_token),
        onec_token_ref=token.secret_ref if token is not None else None,
        onec_timeout_seconds=_config_float(values, "CHZ_AGGREGATION_ONEC_TIMEOUT_SECONDS", settings.chz_aggregation_onec_timeout_seconds),
    )


async def _dnp_pull_runtime_config(session: AsyncSession) -> ChzDnpPullRuntimeConfig:
    settings = get_settings()
    values = await _environment_values(session)
    return ChzDnpPullRuntimeConfig(
        export_url=_config_str(values, "CHZ_DNP_PACKED_CODES_EXPORT_URL", settings.chz_dnp_packed_codes_export_url),
        timeout_seconds=_config_float(values, "CHZ_DNP_PACKED_CODES_TIMEOUT_SECONDS", settings.chz_dnp_packed_codes_timeout_seconds),
    )


async def _environment_values(session: AsyncSession) -> dict[str, EnvironmentVariable]:
    environment = await environments_repository.current_environment(session)
    if environment is None:
        return {}
    return {item.key: item for item in environment.variables}


def _origin(url: str) -> tuple[str, str, int | None]:
    parsed = httpx.URL(url)
    return parsed.scheme, parsed.host, parsed.port


async def _ensure_current_environment(session: AsyncSession) -> EnvironmentProfile:
    environment = await session.scalar(
        select(EnvironmentProfile).where(EnvironmentProfile.is_current.is_(True)).limit(1)
        .options(selectinload(EnvironmentProfile.variables)).with_for_update()
    )
    if environment is not None:
        return environment
    environment = EnvironmentProfile(
        name="Default Environment",
        code="default",
        environment_type=EnvironmentType.DEVELOPMENT,
        description="Created automatically for CHZ aggregation settings.",
        is_current=True,
    )
    session.add(environment)
    await session.flush()
    loaded = await environments_repository.current_environment(session)
    return loaded or environment


async def _set_aggregation_token(session: AsyncSession, environment: EnvironmentProfile, value: str) -> None:
    name = f"chz-aggregation-onec-{environment.id}"
    secret = await secrets_repository.get_by_name(session, name)
    if value:
        if secret:
            await secrets_service.rotate_secret(session, secret.id, SecretRotateRequest(value=value))
        else:
            await secrets_service.create_secret(session, SecretCreate(name=name, value=value))
    elif secret:
        await secrets_service.delete_secret(session, secret.id)
    await _upsert_environment_value(session, environment, "CHZ_AGGREGATION_ONEC_TOKEN", "", secret_ref=name if value else None)


async def _upsert_environment_value(
    session: AsyncSession, environment: EnvironmentProfile, key: str, value: Any, *, secret_ref: str | None = None
) -> None:
    current = await environments_repository.get_variable(session, environment.id, key)
    if current is None:
        current = EnvironmentVariable(key=key)
        environment.variables.append(current)
    current.value_json = None if secret_ref else str(value)
    current.secret_ref = secret_ref


def _config_str(values: dict[str, EnvironmentVariable], key: str, fallback: str) -> str:
    value = values.get(key)
    if value is None:
        return fallback or ""
    return str(value.value_json or "")


def _config_float(values: dict[str, EnvironmentVariable], key: str, fallback: float) -> float:
    value = values.get(key)
    if value is None:
        return float(fallback)
    try:
        return float(value.value_json)
    except (TypeError, ValueError):
        return float(fallback)
