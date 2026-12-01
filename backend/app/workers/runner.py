from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.enterprise_runtime import service as queue_service


async def claim_once(session: AsyncSession, worker: str = "queue-worker"):
    return await queue_service.eligible_queue_item(session, worker=worker)


async def execute_claimed(session: AsyncSession, queue_id, worker: str = "queue-worker"):
    return await queue_service.execute_claimed_item(session, queue_id, worker=worker)


async def process_once(session: AsyncSession, worker: str = "queue-worker"):
    return await queue_service.process_once(session, worker=worker)


async def process_batch(session: AsyncSession, limit: int = 10, worker: str = "queue-worker"):
    return await queue_service.process_batch(session, limit=limit, worker=worker)
