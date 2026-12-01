from datetime import datetime, timedelta, timezone
from uuid import UUID

from app.artifacts.models import Artifact
from app.core.database import async_session
from app.events.models import IntegrationEvent


async def test_retention_deletes_expired_artifacts_and_marks_events_expired(client, success_payload):
    event = (await client.post("/api/events", json=success_payload)).json()
    past = datetime.now(timezone.utc) - timedelta(days=1)
    async with async_session() as session:
        db_event = await session.get(IntegrationEvent, UUID(event["id"]))
        db_event.expires_at = past
        db_event.pinned = False
        artifact = (await session.execute(__import__("sqlalchemy").select(Artifact).limit(1))).scalar_one()
        artifact.expires_at = past
        await session.commit()

    preview = (await client.get("/api/retention/preview")).json()
    assert preview["expired_artifacts"] == 1
    assert preview["expired_events"] == 1

    cleanup = (await client.post("/api/retention/cleanup")).json()
    assert cleanup["expired_artifacts"] == 1
    assert (await client.get(f"/api/events/{event['id']}")).json()["status"] == "expired"


async def test_retention_skips_pinned_events(client, success_payload):
    event = (await client.post("/api/events", json=success_payload)).json()
    past = datetime.now(timezone.utc) - timedelta(days=1)
    async with async_session() as session:
        db_event = await session.get(IntegrationEvent, UUID(event["id"]))
        db_event.expires_at = past
        db_event.pinned = True
        await session.commit()

    preview = (await client.get("/api/retention/preview")).json()
    assert preview["expired_events"] == 0
    assert preview["pinned_skipped"] == 1


async def test_retention_deletes_old_health_checks(client, success_payload):
    from app.core.enums import HealthComponentType, HealthStatus
    from app.health.models import HealthCheck

    async with async_session() as session:
        old_check = HealthCheck(component_type=HealthComponentType.SITE, component_name="hub", status=HealthStatus.OK, checked_at=datetime.now(timezone.utc) - timedelta(days=30))
        fresh_check = HealthCheck(component_type=HealthComponentType.SITE, component_name="hub", status=HealthStatus.OK, checked_at=datetime.now(timezone.utc))
        session.add(old_check)
        session.add(fresh_check)
        await session.commit()

    preview = (await client.get("/api/retention/preview")).json()
    assert preview["expired_health_checks"] == 1
    assert preview["health_checks_retention_days"] == 7.0

    await client.post("/api/retention/cleanup")
    async with async_session() as session:
        remaining = (await session.execute(__import__("sqlalchemy").select(HealthCheck))).scalars().all()
    assert len(remaining) == 1
    assert remaining[0].id == fresh_check.id


async def test_retention_deletes_aged_events_and_artifacts_but_keeps_pinned(client, success_payload):
    old_event = (await client.post("/api/events", json=success_payload)).json()
    pinned_event = (await client.post("/api/events", json=success_payload)).json()
    past = datetime.now(timezone.utc) - timedelta(days=45)
    async with async_session() as session:
        db_old = await session.get(IntegrationEvent, UUID(old_event["id"]))
        db_old.created_at = past
        db_pinned = await session.get(IntegrationEvent, UUID(pinned_event["id"]))
        db_pinned.created_at = past
        db_pinned.pinned = True
        await session.commit()

    preview = (await client.get("/api/retention/preview")).json()
    assert preview["aged_events"] == 1
    assert preview["retention_events_days"] == 30.0

    await client.post("/api/retention/cleanup")
    assert (await client.get(f"/api/events/{old_event['id']}")).status_code == 404
    assert (await client.get(f"/api/events/{pinned_event['id']}")).status_code == 200
    async with async_session() as session:
        remaining_artifacts = (await session.execute(__import__("sqlalchemy").select(Artifact))).scalars().all()
    assert all(str(artifact.event_id) == pinned_event["id"] for artifact in remaining_artifacts)


async def test_retention_policy_crud_and_selective_partial_cleanup(client, success_payload):
    from sqlalchemy import select
    from app.audit.models import AuditEvent
    from app.core.enums import EnterpriseQueueStatus, EventStatus
    from app.enterprise_runtime.models import DeadLetterQueueItem, IntegrationQueueMessage
    from app.retention.models import RetentionPolicy
    from app.retention.service import run_scheduled_cleanup_if_due

    # 1. Default policy is disabled (user chooses whether to clean automatically)
    default_policy = (await client.get("/api/retention/policy")).json()
    assert default_policy["enabled"] is False
    assert default_policy["events_retention_days"] == 30
    assert default_policy["cleanup_mode"] == "partial"

    # 2. Seed aged success event, aged failed event, active queued event, archived & unarchived DLQ, and audit logs
    ev_success = (await client.post("/api/events", json=success_payload)).json()
    ev_failed = (await client.post("/api/events", json=success_payload)).json()
    ev_active = (await client.post("/api/events", json=success_payload)).json()
    old_45d = datetime.now(timezone.utc) - timedelta(days=45)

    async with async_session() as session:
        for ev_id, status_val in (
            (ev_success["id"], EventStatus.SUCCESS),
            (ev_failed["id"], EventStatus.FAILED),
            (ev_active["id"], EventStatus.FAILED),
        ):
            row = await session.get(IntegrationEvent, UUID(ev_id))
            row.created_at = old_45d
            row.status = status_val
        for art in (await session.execute(select(Artifact))).scalars().all():
            art.created_at = old_45d

        q_done = IntegrationQueueMessage(
            event_id=UUID(ev_success["id"]),
            business_object="Order",
            operation="sync",
            status=EnterpriseQueueStatus.COMPLETED,
            created_at=old_45d,
        )
        q_waiting = IntegrationQueueMessage(
            event_id=UUID(ev_active["id"]),
            business_object="Order",
            operation="sync",
            status=EnterpriseQueueStatus.WAITING,
            created_at=old_45d,
        )
        q_dlq_archived = IntegrationQueueMessage(
            business_object="Order",
            operation="sync",
            status=EnterpriseQueueStatus.ARCHIVED,
            created_at=old_45d,
        )
        session.add_all([q_done, q_waiting, q_dlq_archived])
        await session.flush()

        dlq_archived = DeadLetterQueueItem(
            queue_message_id=q_dlq_archived.id,
            business_object="Order",
            operation="sync",
            reason="old archived",
            archived=True,
            archived_at=old_45d,
            created_at=old_45d,
        )
        dlq_active = DeadLetterQueueItem(
            business_object="Order",
            operation="sync",
            reason="still open",
            archived=False,
            created_at=old_45d,
        )
        old_audit = AuditEvent(
            action="test.old",
            category="system",
            summary="old audit",
            timestamp=old_45d,
            created_at=old_45d,
        )
        session.add_all([dlq_archived, dlq_active, old_audit])
        await session.commit()

    # 3. Clean ONLY artifacts (preserve event rows)
    preview_art_only = (
        await client.get(
            "/api/retention/preview",
            params={"cleanup_mode": "partial", "scopes": ["artifacts"], "artifacts_retention_days": 30},
        )
    ).json()
    assert preview_art_only["selected_scopes"] == ["artifacts"]
    assert preview_art_only["selected_counts"]["artifacts"] > 0
    assert preview_art_only["selected_counts"]["events"] == 0

    clean_art = (
        await client.post(
            "/api/retention/cleanup",
            json={"cleanup_mode": "partial", "scopes": ["artifacts"], "artifacts_retention_days": 30},
        )
    ).json()
    assert clean_art["deleted"]["artifacts"] > 0
    assert clean_art["deleted"]["events"] == 0
    # Success event still present because only artifacts were selected
    assert (await client.get(f"/api/events/{ev_success['id']}")).status_code == 200
    # Event with active waiting queue item kept its artifacts
    async with async_session() as session:
        remaining_arts = (await session.execute(select(Artifact))).scalars().all()
        assert len(remaining_arts) >= 1
        assert all(str(a.event_id) == ev_active["id"] for a in remaining_arts)

    # 4. Clean ONLY success events + queue + archived DLQ (failed & active waiting event untouched)
    clean_partial = (
        await client.post(
            "/api/retention/cleanup",
            json={
                "cleanup_mode": "partial",
                "scopes": ["events", "queue", "dlq_archived"],
                "events_retention_days": 30,
                "queue_retention_days": 30,
                "event_statuses": ["success"],
            },
        )
    ).json()
    assert clean_partial["deleted"]["events"] == 1
    assert clean_partial["deleted"]["dlq_archived"] == 1
    assert (await client.get(f"/api/events/{ev_success['id']}")).status_code == 404
    assert (await client.get(f"/api/events/{ev_failed['id']}")).status_code == 200
    assert (await client.get(f"/api/events/{ev_active['id']}")).status_code == 200

    async with async_session() as session:
        q_rows = (await session.execute(select(IntegrationQueueMessage))).scalars().all()
        assert [q.status for q in q_rows] == [EnterpriseQueueStatus.WAITING]
        dlq_rows = (await session.execute(select(DeadLetterQueueItem))).scalars().all()
        assert len(dlq_rows) == 1 and dlq_rows[0].archived is False

    # 5. Update policy + worker scheduled cleanup respects enabled flag and next_run_at
    upd = (
        await client.put(
            "/api/retention/policy",
            json={
                "enabled": True,
                "cleanup_mode": "all",
                "events_retention_days": 20,
                "artifacts_retention_days": 20,
                "health_checks_retention_days": 5,
                "queue_retention_days": 20,
                "audit_retention_days": 20,
                "event_statuses": [],
                "auto_interval_hours": 12,
            },
        )
    ).json()
    assert upd["enabled"] is True
    assert upd["cleanup_mode"] == "all"
    assert len(upd["selected_scopes"]) == 8
    assert upd["next_run_at"] is not None

    # Not due yet -> worker skips
    async with async_session() as session:
        assert await run_scheduled_cleanup_if_due(session) is None

        # Make due -> worker executes cleanup of remaining aged failed event & audit, still sparing active queue event
        pol = await session.get(RetentionPolicy, "default")
        pol.next_run_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        await session.commit()

    async with async_session() as session:
        res = await run_scheduled_cleanup_if_due(session)
        await session.commit()
        assert res is not None
        assert res["deleted"]["events"] == 1
        assert res["deleted"]["audit_events"] >= 1

    assert (await client.get(f"/api/events/{ev_failed['id']}")).status_code == 404
    assert (await client.get(f"/api/events/{ev_active['id']}")).status_code == 200


async def test_dlq_archive_clears_monitor_and_doctor_counts(client):
    q = (
        await client.post(
            "/api/enterprise-runtime/queue",
            json={"business_object": "Order", "operation": "sync", "payload_json": {"id": 1}},
        )
    ).json()
    dlq = (await client.post(f"/api/enterprise-runtime/queue/{q['id']}/dlq?reason=old")).json()

    assert (await client.get("/api/enterprise-runtime/monitor")).json()["dlq"] == 1
    doc_before = (await client.get("/api/production/doctor")).json()
    assert next(c for c in doc_before["checks"] if c["name"] == "DLQ count")["status"] == "warning"

    arch = await client.post(f"/api/dlq/{dlq['id']}/archive")
    assert arch.status_code == 200
    assert arch.json()["archived"] is True

    assert (await client.get("/api/enterprise-runtime/monitor")).json()["dlq"] == 0
    doc_after = (await client.get("/api/production/doctor")).json()
    dlq_check = next(c for c in doc_after["checks"] if c["name"] == "DLQ count")
    assert dlq_check["status"] == "ok"
    assert dlq_check["message"] == "dlq=0"
    assert doc_after["counts"]["dlq_items"] == 0

