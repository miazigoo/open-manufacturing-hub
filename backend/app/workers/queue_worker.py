from __future__ import annotations

import argparse
import asyncio
import logging
import socket
import time

from app.health.readiness import worker_heartbeat_check

from app.core.database import async_session
from app.core.config import get_settings
from app.core.enums import HealthComponentType, HealthStatus
from app.health.models import HealthCheck
from app.chz_aggregations import service as chz_aggregation_service
from app.integration_flows.models import IntegrationFlow  # noqa: F401
from app.marking_code_pools import service as marking_code_pool_service
from app.retention import service as retention_service
from app.workers.runner import claim_once, execute_claimed, process_once

logger = logging.getLogger("omh.worker.queue")


async def _run_once(worker: str) -> int:
    async with async_session() as session:
        item = await claim_once(session, worker=worker)
        queue_id = item.id if item is not None else None
        await session.commit()
    if queue_id is None:
        return 0
    async with async_session() as session:
        executed = await execute_claimed(session, queue_id, worker=worker)
        await session.commit()
        return 1 if executed is not None else 0


async def _run_batch(worker: str, limit: int) -> int:
    processed = 0
    for _ in range(max(1, limit)):
        count = await _run_once(worker)
        if count == 0:
            break
        processed += count
    return processed


async def _heartbeat(worker: str, *, processed: int, status: HealthStatus = HealthStatus.OK) -> None:
    async with async_session() as session:
        session.add(
            HealthCheck(
                component_type=HealthComponentType.AGENT,
                component_name="queue-worker",
                status=status,
                details_json={"worker": worker, "processed": processed},
            )
        )
        await session.commit()


async def _healthcheck(worker: str) -> None:
    async with async_session() as session:
        result = await worker_heartbeat_check(session, worker)
        if result["status"] != "ok":
            raise SystemExit(result["message"])


async def _maybe_run_marking_code_pool_forward_retries(limit: int | None = None) -> int:
    processed = 0
    try:
        batch_limit = max(1, int(limit if limit is not None else get_settings().marking_code_pool_forward_retry_batch_size))
        for _ in range(batch_limit):
            async with async_session() as session:
                export_id = await marking_code_pool_service.claim_due_forward_retry(session)
                await session.commit()
            if export_id is None:
                break
            async with async_session() as session:
                result = await marking_code_pool_service.retry_forward(session, export_id, automatic=True)
                await session.commit()
            processed += 1
            retry_meta = result.get("forward_retry") or {}
            logger.warning(
                "Marking code pool forward retry finished: export_id=%s success=%s retry_status=%s attempts=%s next_retry_at=%s",
                export_id,
                result.get("success"),
                retry_meta.get("status"),
                retry_meta.get("attempts"),
                retry_meta.get("next_retry_at"),
            )
    except Exception as exc:
        logger.exception("Marking code pool forward retry sweep failed: error=%s", exc)
    return processed


async def _maybe_run_chz_aggregation_forward_retries(limit: int | None = None) -> int:
    processed = 0
    try:
        batch_limit = max(1, int(limit if limit is not None else get_settings().chz_aggregation_forward_retry_batch_size))
        for _ in range(batch_limit):
            async with async_session() as session:
                registration_id = await chz_aggregation_service.claim_due_forward_retry(session)
                await session.commit()
            if registration_id is None:
                break
            async with async_session() as session:
                record, _, _ = await chz_aggregation_service.retry_registration(session, registration_id, automatic=True)
                await session.commit()
            processed += 1
            retry_meta = (record.metadata_json or {}).get("forward_retry") or {}
            logger.warning(
                "CHZ aggregation forward retry finished: registration_id=%s status=%s retry_status=%s attempts=%s next_retry_at=%s",
                registration_id,
                record.status,
                retry_meta.get("status"),
                retry_meta.get("attempts"),
                retry_meta.get("next_retry_at"),
            )
    except Exception as exc:
        logger.exception("CHZ aggregation forward retry sweep failed: error=%s", exc)
    return processed


async def _maybe_run_scheduled_retention() -> None:
    try:
        async with async_session() as session:
            result = await retention_service.run_scheduled_cleanup_if_due(session)
            await session.commit()
            if result is not None:
                deleted = result.get("deleted") or {}
                logger.warning(
                    "Scheduled retention cleanup completed: deleted_total=%s details=%s",
                    deleted.get("total", 0),
                    deleted,
                )
    except Exception as exc:
        logger.exception("Scheduled retention cleanup failed: error=%s", exc)


async def _loop(worker: str, limit: int, interval: float) -> None:
    logger.warning("Queue worker started: worker=%s batch_limit=%s interval=%ss", worker, limit, interval)
    try:
        await _heartbeat(worker, processed=0)
    except Exception as exc:
        logger.exception("Queue worker initial heartbeat failed: worker=%s error=%s", worker, exc)
    last_retention_check = 0.0
    last_forward_retry_check = 0.0
    while True:
        try:
            processed = await _run_batch(worker, limit)
            now_monotonic = time.monotonic()
            if now_monotonic - last_forward_retry_check >= 15.0:
                last_forward_retry_check = now_monotonic
                processed += await _maybe_run_marking_code_pool_forward_retries()
                processed += await _maybe_run_chz_aggregation_forward_retries()
            await _heartbeat(worker, processed=processed)
            logger.info("Queue worker cycle: worker=%s processed=%s", worker, processed)
        except Exception as exc:
            logger.exception("Queue worker cycle failed: worker=%s error=%s", worker, exc)
            await _heartbeat(worker, processed=0, status=HealthStatus.WARNING)
        now_monotonic = time.monotonic()
        if now_monotonic - last_retention_check >= 60.0:
            last_retention_check = now_monotonic
            await _maybe_run_scheduled_retention()
        await asyncio.sleep(interval)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Process OMH integration queue items")
    parser.add_argument("--worker", default=f"queue-worker-{socket.gethostname()}")
    parser.add_argument("--once", action="store_true", help="Process one item and exit")
    parser.add_argument("--batch", action="store_true", help="Process one batch and exit")
    parser.add_argument("--loop", action="store_true", help="Run continuously. This is the default when no mode is provided.")
    parser.add_argument("--healthcheck", action="store_true", help="Check the latest processing heartbeat and exit")
    parser.add_argument("--limit", type=int, default=get_settings().queue_worker_batch_size)
    parser.add_argument("--interval", type=float, default=get_settings().queue_worker_loop_interval_seconds)
    args = parser.parse_args()
    if args.healthcheck:
        await _healthcheck(args.worker)
        print("ok")
        return
    if args.once:
        processed = await _run_once(args.worker)
    elif args.batch:
        processed = await _run_batch(args.worker, args.limit)
    else:
        await _loop(args.worker, args.limit, args.interval)
        return
    await _heartbeat(args.worker, processed=processed)
    print(f"processed={processed}")


if __name__ == "__main__":
    asyncio.run(main())
