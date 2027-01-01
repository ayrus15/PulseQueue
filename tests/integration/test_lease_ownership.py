"""Lease renewal and ownership checks against real PostgreSQL (ADR 0003).

The bug these guard against: a live worker whose task outran its lease
had that task handed to a second worker, and then whichever finished
last overwrote the other's result.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from pulsequeue.domain.errors import LeaseLostError
from pulsequeue.domain.models import AttemptOutcome, TaskStatus
from pulsequeue.persistence.database import createSessionFactory
from pulsequeue.persistence.models import TaskAttemptRecord, TaskRecord
from pulsequeue.persistence.repositories import NewTaskInput, TaskAttemptRepository, TaskRepository
from pulsequeue.recovery.leaseRecovery import recoverExpiredLeases
from pulsequeue.workers.registry import HandlerFunc
from pulsequeue.workers.worker import Worker


class _NullRedis:
    async def blpop(self, *args: object, **kwargs: object) -> None:
        return None


def _buildWorker(
    engine: AsyncEngine, workerId: str, handler: HandlerFunc, leaseSeconds: int
) -> Worker:
    return Worker(
        workerId=workerId,
        sessionFactory=createSessionFactory(engine),
        redisClient=_NullRedis(),  # type: ignore[arg-type]
        handlerRegistry={"generateReport": handler},
        leaseSeconds=leaseSeconds,
        pollIntervalSeconds=0.05,
    )


async def _createTask(engine: AsyncEngine) -> TaskRecord:
    async with createSessionFactory(engine)() as session:
        return await TaskRepository(session).createTask(
            NewTaskInput(
                taskType="generateReport",
                payload={"reportName": "x", "periodDays": 1},
                maxAttempts=4,
                correlationId="corr-lease",
            )
        )


async def _claim(engine: AsyncEngine, workerId: str, leaseSeconds: int = 30) -> TaskRecord:
    async with createSessionFactory(engine)() as session:
        claimed = await TaskRepository(session).claimNextTasks(workerId, leaseSeconds)
    assert len(claimed) == 1
    return claimed[0]


async def _recover(engine: AsyncEngine) -> list[object]:
    async with createSessionFactory(engine)() as session:
        return list(await recoverExpiredLeases(session, datetime.now(UTC)))


async def _getTask(engine: AsyncEngine, task: TaskRecord) -> TaskRecord:
    async with createSessionFactory(engine)() as session:
        return await TaskRepository(session).getTaskById(task.id)


async def _getOutcomes(engine: AsyncEngine, task: TaskRecord) -> list[str | None]:
    async with createSessionFactory(engine)() as session:
        rows = await session.scalars(
            select(TaskAttemptRecord)
            .where(TaskAttemptRecord.taskId == task.id)
            .order_by(TaskAttemptRecord.attemptNumber)
        )
        return [row.outcome for row in rows]


async def testTaskRunningLongerThanItsLeaseIsExecutedOnlyOnce(engine: AsyncEngine) -> None:
    executions: list[str] = []

    def slowHandler(name: str) -> HandlerFunc:
        async def handle(payload: object, attempt: int) -> dict[str, object]:
            executions.append(name)
            await asyncio.sleep(4.5)  # longer than the 3s lease
            return {"by": name}

        return handle

    task = await _createTask(engine)
    first = _buildWorker(engine, "worker-a", slowHandler("a"), leaseSeconds=3)
    second = _buildWorker(engine, "worker-b", slowHandler("b"), leaseSeconds=3)

    running = asyncio.create_task(first.claimAndProcessOne())
    while not executions:
        await asyncio.sleep(0.01)
    while not running.done():
        await second.runOneRecoveryPass()
        await second.claimAndProcessOne()
        await asyncio.sleep(0.05)
    await running

    assert executions == ["a"]
    refreshed = await _getTask(engine, task)
    assert refreshed.status == TaskStatus.SUCCEEDED.value
    assert refreshed.result == {"by": "a"}
    assert await _getOutcomes(engine, task) == [AttemptOutcome.SUCCEEDED.value]


# The same worker ID is shared by all of a process's claim loops, so a
# matching owner name alone must not be accepted as proof of ownership.
@pytest.mark.parametrize("newOwner", ["worker-b", "worker-a"])
@pytest.mark.parametrize("succeeded", [True, False])
async def testStaleClaimCannotOverwriteANewerClaim(
    engine: AsyncEngine, newOwner: str, succeeded: bool
) -> None:
    task = await _createTask(engine)
    staleClaim = await _claim(engine, "worker-a", leaseSeconds=-10)
    await _recover(engine)
    await _claim(engine, newOwner)

    async with createSessionFactory(engine)() as session:
        repository = TaskRepository(session)
        with pytest.raises(LeaseLostError):
            if succeeded:
                await repository.recordSuccess(staleClaim, {"stale": True}, datetime.now(UTC))
            else:
                await repository.recordFailure(
                    staleClaim, "Stale", "stale", datetime.now(UTC), False, 1.0, 1.0
                )

    refreshed = await _getTask(engine, task)
    assert refreshed.status == TaskStatus.RUNNING.value
    assert refreshed.leaseOwner == newOwner
    assert refreshed.result is None
    assert refreshed.lastErrorCode is None


async def testRenewLeaseExtendsOnlyTheCurrentClaim(engine: AsyncEngine) -> None:
    task = await _createTask(engine)
    staleClaim = await _claim(engine, "worker-a", leaseSeconds=-10)
    await _recover(engine)
    currentClaim = await _claim(engine, "worker-a", leaseSeconds=5)

    async with createSessionFactory(engine)() as session:
        repository = TaskRepository(session)
        assert await repository.renewLease(staleClaim, leaseSeconds=500) is False
        assert await repository.renewLease(currentClaim, leaseSeconds=60) is True

    refreshed = await _getTask(engine, task)
    assert refreshed.leaseExpiresAt is not None
    remaining = refreshed.leaseExpiresAt - datetime.now(UTC)
    assert timedelta(seconds=30) < remaining <= timedelta(seconds=60)


async def testWorkerStopsItsHandlerWhenTheLeaseIsLost(engine: AsyncEngine) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def handle(payload: object, attempt: int) -> dict[str, object]:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {"stale": True}

    task = await _createTask(engine)
    running = asyncio.create_task(
        _buildWorker(engine, "worker-a", handle, leaseSeconds=6).claimAndProcessOne()
    )
    await started.wait()

    # As if the worker had been frozen past its lease and then resumed.
    async with createSessionFactory(engine)() as session:
        record = await TaskRepository(session).getTaskById(task.id)
        record.leaseExpiresAt = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    assert await _recover(engine) == [task.id]
    await _claim(engine, "worker-b")

    assert await asyncio.wait_for(running, timeout=5) is True
    assert cancelled.is_set()
    refreshed = await _getTask(engine, task)
    assert refreshed.leaseOwner == "worker-b"
    assert refreshed.result is None
    assert await _getOutcomes(engine, task) == [AttemptOutcome.LEASE_EXPIRED.value]


@pytest.mark.parametrize(("failures", "leaseSeconds", "finishes"), [(1, 3, True), (1000, 1, False)])
async def testRenewalErrorsAreToleratedOnlyUntilTheLeaseRunsOut(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    failures: int,
    leaseSeconds: int,
    finishes: bool,
) -> None:
    realRenew: Callable[..., object] = TaskRepository.renewLease
    calls = 0

    async def flakyRenew(self: TaskRepository, claim: TaskRecord, leaseSeconds: int) -> bool:
        nonlocal calls
        calls += 1
        if calls <= failures:
            raise ConnectionError("database unreachable")
        return await realRenew(self, claim, leaseSeconds)  # type: ignore[misc, no-any-return]

    async def handle(payload: object, attempt: int) -> dict[str, object]:
        await asyncio.sleep(leaseSeconds + 1)
        return {"done": True}

    monkeypatch.setattr(TaskRepository, "renewLease", flakyRenew)
    task = await _createTask(engine)
    await _buildWorker(engine, "worker-a", handle, leaseSeconds).claimAndProcessOne()

    refreshed = await _getTask(engine, task)
    if finishes:
        assert refreshed.status == TaskStatus.SUCCEEDED.value
        return
    # Nothing was recorded; recovery makes the task available again.
    assert refreshed.status == TaskStatus.RUNNING.value
    assert refreshed.result is None
    assert await _recover(engine) == [task.id]


async def testCompletionRacingWithRecoveryCannotUndoIt(engine: AsyncEngine) -> None:
    """Recovery holds the row lock from finding an expired task until it
    is requeued, so a late completion waits, then finds its claim gone.
    """
    task = await _createTask(engine)
    staleClaim = await _claim(engine, "worker-a", leaseSeconds=-10)
    sessionFactory = createSessionFactory(engine)

    async def complete() -> None:
        async with sessionFactory() as session:
            await TaskRepository(session).recordSuccess(
                staleClaim, {"late": True}, datetime.now(UTC)
            )

    async with sessionFactory() as session:
        now = datetime.now(UTC)
        expired = await TaskRepository(session).findExpiredLeaseTasks(now, batchSize=1)
        completing = asyncio.create_task(complete())
        await TaskAttemptRepository(session).closeOrphanedAttempt(
            task.id, expired[0].totalAttemptCount, now
        )
        await asyncio.sleep(0.2)
        assert not completing.done()
        await TaskRepository(session).applyLeaseExpired(expired[0], now)

    with pytest.raises(LeaseLostError):
        await completing
    assert (await _getTask(engine, task)).status == TaskStatus.QUEUED.value


async def testErrorSavingASuccessIsNotRecordedAsATaskFailure(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handle(payload: object, attempt: int) -> dict[str, object]:
        return {"done": True}

    async def brokenSave(*args: object, **kwargs: object) -> None:
        raise ConnectionError("database unreachable")

    monkeypatch.setattr(TaskRepository, "recordSuccess", brokenSave)
    task = await _createTask(engine)
    with pytest.raises(ConnectionError):
        await _buildWorker(engine, "worker-a", handle, leaseSeconds=30).claimAndProcessOne()

    refreshed = await _getTask(engine, task)
    assert refreshed.status == TaskStatus.RUNNING.value
    assert refreshed.lastErrorCode is None
