"""The worker process: claims eligible tasks, runs the registered
handler, and records the outcome. Runs separately from the API process:

    python -m pulsequeue.workers.worker

See docs/architecture.md for the request/claim flow and ADR 0003 for
why claiming is safe under concurrent workers.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import socket
import uuid
from collections.abc import Coroutine
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from pulsequeue.core.config import Settings, getSettings
from pulsequeue.core.loggingConfig import configureLogging
from pulsequeue.domain.errors import LeaseLostError, PermanentTaskError
from pulsequeue.domain.models import AttemptOutcome
from pulsequeue.domain.taskTypes import validatePayload
from pulsequeue.persistence.database import createEngine, createSessionFactory
from pulsequeue.persistence.models import TaskAttemptRecord, TaskRecord
from pulsequeue.persistence.repositories import TaskAttemptRepository, TaskRepository
from pulsequeue.queueing.redisQueue import createRedisClient, recordHeartbeat, waitForNotification
from pulsequeue.recovery.leaseRecovery import recoverExpiredLeases
from pulsequeue.workers.registry import HandlerFunc, buildHandlerRegistry, getHandler

logger = logging.getLogger(__name__)

LEASE_RENEWALS_PER_LEASE = 3
"""Renewing this often lets a failed renewal be retried before the lease
runs out."""


class Worker:
    """Runs ``concurrency`` independent claim/process loops against the
    same database and Redis connection pool.
    """

    def __init__(
        self,
        workerId: str,
        sessionFactory: async_sessionmaker[AsyncSession],
        redisClient: Redis,
        handlerRegistry: dict[str, HandlerFunc],
        leaseSeconds: int,
        pollIntervalSeconds: float,
        retryBaseDelaySeconds: float = 1.0,
        retryMaxDelaySeconds: float = 60.0,
        concurrency: int = 1,
        taskExecutionTimeoutSeconds: float = 60.0,
    ) -> None:
        self._workerId = workerId
        self._sessionFactory = sessionFactory
        self._redisClient = redisClient
        self._handlerRegistry = handlerRegistry
        self._leaseSeconds = leaseSeconds
        self._pollIntervalSeconds = pollIntervalSeconds
        self._retryBaseDelaySeconds = retryBaseDelaySeconds
        self._retryMaxDelaySeconds = retryMaxDelaySeconds
        self._concurrency = concurrency
        self._taskExecutionTimeoutSeconds = taskExecutionTimeoutSeconds
        self._stopping = asyncio.Event()

    def requestStop(self) -> None:
        """Cooperative shutdown: each loop finishes its current claim/process
        cycle (never mid-task) before exiting. See PROJECT_PLAN.md's
        cancellation design note.
        """
        self._stopping.set()

    async def run(self) -> None:
        logger.info(
            "Worker starting",
            extra={"worker_id": self._workerId, "concurrency": self._concurrency},
        )
        try:
            await asyncio.gather(
                self._recoveryLoop(),
                self._heartbeatLoop(),
                *(self._loop(slot) for slot in range(self._concurrency)),
            )
        finally:
            logger.info("Worker stopped", extra={"worker_id": self._workerId})

    async def _heartbeatLoop(self) -> None:
        """Keeps PULSEQUEUE_WORKER_HEARTBEAT_AGE_SECONDS fresh in Redis for
        this worker (ADR 0002 - best-effort, never raises). A worker that
        stops heartbeating simply ages out of /metrics after
        HEARTBEAT_TTL_SECONDS, rather than showing a stale "alive" gauge.
        """
        while not self._stopping.is_set():
            await recordHeartbeat(self._redisClient, self._workerId, datetime.now(UTC).timestamp())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=self._pollIntervalSeconds)

    async def _recoveryLoop(self) -> None:
        while not self._stopping.is_set():
            await self.runOneRecoveryPass()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=self._pollIntervalSeconds)

    async def runOneRecoveryPass(self) -> list[uuid.UUID]:
        """Recover every currently-expired lease once; returns the
        recovered task IDs. Public so tests can trigger a recovery pass
        deterministically instead of running the open-ended loop.
        """
        async with self._sessionFactory() as session:
            recovered = await recoverExpiredLeases(session, datetime.now(UTC))
        if recovered:
            logger.info(
                "Lease recovery pass requeued tasks",
                extra={"worker_id": self._workerId, "recovered_count": len(recovered)},
            )
        return recovered

    async def _loop(self, slot: int) -> None:
        while not self._stopping.is_set():
            claimedSomething = await self.claimAndProcessOne()
            if not claimedSomething and not self._stopping.is_set():
                await waitForNotification(self._redisClient, self._pollIntervalSeconds)

    async def claimAndProcessOne(self) -> bool:
        """Claim and process at most one task; returns whether it found one.

        This is what ``_loop`` calls repeatedly, and it's also the public
        entry point tests use to drive the worker deterministically one
        task at a time instead of running the open-ended ``run()`` loop.
        """
        async with self._sessionFactory() as session:
            claimed = await TaskRepository(session).claimNextTasks(
                workerId=self._workerId, leaseSeconds=self._leaseSeconds, batchSize=1
            )
        if not claimed:
            return False
        await self._processTask(claimed[0])
        return True

    async def _processTask(self, task: TaskRecord) -> None:
        """Run one claimed task. ``task`` is the record returned by the
        claim itself, never re-read: it identifies the claim that every
        later write must still hold (ADR 0003).
        """
        async with self._sessionFactory() as session:
            taskRepository = TaskRepository(session)
            attemptRepository = TaskAttemptRepository(session)

            startedAt = datetime.now(UTC)
            # totalAttemptCount, not attemptCount: attempt_number must
            # never repeat for this task across its whole lifetime (the
            # unique constraint on task_attempts covers that), but
            # attemptCount resets to 0 on an admin requeue - using it
            # here once caused a duplicate-key crash on a task's first
            # attempt after being requeued from dead_letter.
            attempt = await attemptRepository.startAttempt(
                taskId=task.id,
                attemptNumber=task.totalAttemptCount,
                workerId=self._workerId,
                startedAt=startedAt,
            )
            logContext = {
                "task_id": str(task.id),
                "worker_id": self._workerId,
                "correlation_id": task.correlationId,
                "attempt_number": task.totalAttemptCount,
            }
            logger.info("Processing task", extra=logContext)

            try:
                try:
                    payloadModel = validatePayload(task.taskType, task.payload)
                    handler = getHandler(self._handlerRegistry, task.taskType)
                    # Bounds a single handler invocation so a hung handler
                    # can never occupy this claim loop forever - a different
                    # safety net from the lease (ADR 0003), which protects
                    # against a dead *worker*, not a live one stuck in one
                    # call.
                    result = await self._runWhileHoldingLease(
                        asyncio.wait_for(
                            handler(payloadModel, task.attemptCount),
                            timeout=self._taskExecutionTimeoutSeconds,
                        ),
                        task,
                    )
                except LeaseLostError:
                    raise
                except Exception as exc:
                    await self._recordFailure(
                        taskRepository, attemptRepository, task, attempt, exc, logContext
                    )
                else:
                    await self._recordSuccess(
                        taskRepository, attemptRepository, task, attempt, result, logContext
                    )
            except LeaseLostError:
                await self._abandonAttempt(session, attemptRepository, task, logContext)

    async def _runWhileHoldingLease(
        self, execution: Coroutine[Any, Any, dict[str, object]], claim: TaskRecord
    ) -> dict[str, object]:
        """Run ``execution`` while renewing ``claim``'s lease alongside it.

        If the lease is lost first, cancels ``execution`` and raises
        LeaseLostError. Renewal shares the event loop with the handler, so
        a handler that blocks the loop also blocks renewal.
        """
        handlerTask = asyncio.create_task(execution)
        renewalTask = asyncio.create_task(self._renewUntilLost(claim))
        try:
            await asyncio.wait({handlerTask, renewalTask}, return_when=asyncio.FIRST_COMPLETED)
            if handlerTask.done():
                return handlerTask.result()
            raise LeaseLostError(claim.id)
        finally:
            handlerTask.cancel()
            renewalTask.cancel()
            await asyncio.gather(handlerTask, renewalTask, return_exceptions=True)

    async def _renewUntilLost(self, claim: TaskRecord) -> None:
        """Return once ``claim`` is no longer held, or can't be confirmed
        as held before its lease runs out.
        """
        loop = asyncio.get_running_loop()
        interval = self._leaseSeconds / LEASE_RENEWALS_PER_LEASE
        # claimNextTasks always sets leaseExpiresAt.
        assert claim.leaseExpiresAt is not None
        deadline = loop.time() + (claim.leaseExpiresAt - datetime.now(UTC)).total_seconds()
        while True:
            await asyncio.sleep(min(interval, max(0.0, deadline - loop.time())))
            attemptedAt = loop.time()
            if attemptedAt >= deadline:
                return
            try:
                async with asyncio.timeout_at(deadline), self._sessionFactory() as session:
                    isHeld = await TaskRepository(session).renewLease(claim, self._leaseSeconds)
            except Exception:
                logger.warning(
                    "Lease renewal failed, will retry until the lease runs out",
                    exc_info=True,
                    extra={"task_id": str(claim.id), "worker_id": self._workerId},
                )
                continue
            if not isHeld:
                return
            deadline = attemptedAt + self._leaseSeconds

    async def _abandonAttempt(
        self,
        session: AsyncSession,
        attemptRepository: TaskAttemptRepository,
        task: TaskRecord,
        logContext: dict[str, object],
    ) -> None:
        """Record nothing on the task, which may belong to another worker
        by now; only close this attempt if recovery hasn't already.
        """
        await attemptRepository.closeOrphanedAttempt(
            task.id, task.totalAttemptCount, datetime.now(UTC)
        )
        await session.commit()
        logger.warning("Lease lost, abandoned task attempt", extra=logContext)

    async def _recordSuccess(
        self,
        taskRepository: TaskRepository,
        attemptRepository: TaskAttemptRepository,
        task: TaskRecord,
        attempt: TaskAttemptRecord,
        result: dict[str, object],
        logContext: dict[str, object],
    ) -> None:
        endedAt = datetime.now(UTC)
        await taskRepository.recordSuccess(task, result=result, completedAt=endedAt)
        await attemptRepository.finishAttempt(attempt, AttemptOutcome.SUCCEEDED, endedAt=endedAt)
        logger.info("Task succeeded", extra=logContext)

    async def _recordFailure(
        self,
        taskRepository: TaskRepository,
        attemptRepository: TaskAttemptRepository,
        task: TaskRecord,
        attempt: TaskAttemptRecord,
        exc: Exception,
        logContext: dict[str, object],
    ) -> None:
        endedAt = datetime.now(UTC)
        errorCode = type(exc).__name__
        errorMessage = str(exc)
        outcome = await taskRepository.recordFailure(
            task,
            errorCode=errorCode,
            errorMessage=errorMessage,
            failedAt=endedAt,
            isPermanent=isinstance(exc, PermanentTaskError),
            baseDelaySeconds=self._retryBaseDelaySeconds,
            maxDelaySeconds=self._retryMaxDelaySeconds,
        )
        await attemptRepository.finishAttempt(
            attempt,
            outcome,
            endedAt=endedAt,
            errorCode=errorCode,
            errorMessage=errorMessage,
        )
        logger.warning(
            "Task attempt failed",
            extra={**logContext, "outcome": outcome.value, "error_code": errorCode},
        )


def buildWorkerId() -> str:
    return f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"


def buildWorker(
    settings: Settings, workerId: str | None = None
) -> tuple[Worker, AsyncEngine, Redis]:
    """Construct a ``Worker`` plus the engine/Redis client it owns, without
    starting it or touching process-level signal handling.

    Shared by ``runWorker`` (the standalone ``python -m
    pulsequeue.workers.worker`` entrypoint, which adds its own
    SIGINT/SIGTERM handling below) and ``main.py``'s optional
    in-process worker path, which must *not* install its own signal
    handlers since it shares the API's event loop - and uvicorn's own
    shutdown handling - with FastAPI.
    """
    resolvedWorkerId = workerId or buildWorkerId()
    engine = createEngine(
        settings.databaseUrl,
        connectTimeoutSeconds=settings.dbConnectTimeoutSeconds,
        commandTimeoutSeconds=settings.dbCommandTimeoutSeconds,
        poolTimeoutSeconds=settings.dbPoolTimeoutSeconds,
    )
    sessionFactory = createSessionFactory(engine)
    redisClient = createRedisClient(
        settings.redisUrl, connectTimeoutSeconds=settings.redisConnectTimeoutSeconds
    )
    handlerRegistry = buildHandlerRegistry(Path(settings.processFileDirectory))

    worker = Worker(
        workerId=resolvedWorkerId,
        sessionFactory=sessionFactory,
        redisClient=redisClient,
        handlerRegistry=handlerRegistry,
        leaseSeconds=settings.workerLeaseSeconds,
        pollIntervalSeconds=settings.workerPollIntervalSeconds,
        retryBaseDelaySeconds=settings.retryBaseDelaySeconds,
        retryMaxDelaySeconds=settings.retryMaxDelaySeconds,
        concurrency=settings.workerConcurrency,
        taskExecutionTimeoutSeconds=settings.taskExecutionTimeoutSeconds,
    )
    return worker, engine, redisClient


async def runWorker(settings: Settings, workerId: str | None = None) -> None:
    worker, engine, redisClient = buildWorker(settings, workerId)

    loop = asyncio.get_running_loop()
    # add_signal_handler gives truly graceful shutdown (finish the current
    # attempt, then exit) but is only implemented on Unix event loops; on
    # Windows, Ctrl+C instead raises KeyboardInterrupt through asyncio.run(),
    # which still runs this function's `finally` block but can interrupt an
    # in-flight attempt rather than waiting for it to finish.
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.requestStop)
        except NotImplementedError:
            break

    try:
        await worker.run()
    finally:
        await redisClient.aclose()
        await engine.dispose()


def main() -> None:
    settings = getSettings()
    configureLogging(settings.logLevel)
    asyncio.run(runWorker(settings))


if __name__ == "__main__":
    main()
