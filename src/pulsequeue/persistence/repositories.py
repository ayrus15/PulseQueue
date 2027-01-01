"""Repository methods for tasks and their attempts.

Transaction boundaries live here, not in the API or worker layer: a
caller invokes one repository method and either gets a result or lets a
domain exception propagate - it never manages a commit/rollback itself.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy import tuple_ as sa_tuple
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from pulsequeue.domain.errors import IdempotencyConflictError, LeaseLostError, TaskNotFoundError
from pulsequeue.domain.idempotency import computeRequestFingerprint
from pulsequeue.domain.models import AttemptOutcome, TaskStatus
from pulsequeue.domain.retryPolicy import computeRetryDelaySeconds
from pulsequeue.domain.stateMachine import TaskEvent, applyTransition
from pulsequeue.persistence.models import IdempotencyRecord, TaskAttemptRecord, TaskRecord

DEFAULT_IDEMPOTENCY_SCOPE = "default"
"""Until authentication exists, every client shares this scope (ADR 0004) -
the column already supports per-client scoping without a schema change."""


@dataclass(frozen=True, slots=True)
class NewTaskInput:
    taskType: str
    payload: dict[str, object]
    maxAttempts: int
    correlationId: str


@dataclass(frozen=True, slots=True)
class TaskCreationResult:
    task: TaskRecord
    wasCreated: bool
    """False when an idempotency key matched an existing request and
    ``task`` is that original task, not a new one."""


class TaskRepository:
    """Owns all SQL for the ``tasks`` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def createTask(self, newTask: NewTaskInput) -> TaskRecord:
        now = datetime.now(UTC)
        record = TaskRecord(
            id=uuid.uuid4(),
            taskType=newTask.taskType,
            payload=newTask.payload,
            status=TaskStatus.QUEUED.value,
            priority=0,
            attemptCount=0,
            maxAttempts=newTask.maxAttempts,
            createdAt=now,
            scheduledAt=now,
            updatedAt=now,
            correlationId=newTask.correlationId,
        )
        self._session.add(record)
        await self._session.commit()
        return record

    async def createTaskIdempotently(
        self,
        newTask: NewTaskInput,
        idempotencyKey: str,
        scope: str = DEFAULT_IDEMPOTENCY_SCOPE,
    ) -> TaskCreationResult:
        """Create a task guarded by an idempotency key.

        The task and its idempotency record are inserted in the same
        transaction. If ``(scope, idempotencyKey)`` already exists
        (enforced by a PostgreSQL unique constraint, not just this check
        - see ADR 0004), a matching fingerprint returns the *original*
        task instead of creating a new one, and a mismatched fingerprint
        raises IdempotencyConflictError. This makes concurrent duplicate
        submissions resolve to exactly one task: only one request's
        INSERT can win the unique constraint, and the other's
        IntegrityError is handled the same way a pre-existing row would
        be.
        """
        now = datetime.now(UTC)
        record = TaskRecord(
            id=uuid.uuid4(),
            taskType=newTask.taskType,
            payload=newTask.payload,
            status=TaskStatus.QUEUED.value,
            priority=0,
            attemptCount=0,
            maxAttempts=newTask.maxAttempts,
            createdAt=now,
            scheduledAt=now,
            updatedAt=now,
            correlationId=newTask.correlationId,
        )
        fingerprint = computeRequestFingerprint(
            newTask.taskType, newTask.payload, newTask.maxAttempts
        )
        idempotencyRecord = IdempotencyRecord(
            id=uuid.uuid4(),
            scope=scope,
            idempotencyKey=idempotencyKey,
            requestFingerprint=fingerprint,
            taskId=record.id,
            createdAt=now,
        )
        try:
            self._session.add(record)
            # Flushed separately so the task row exists before the
            # idempotency row's foreign key is checked, regardless of
            # unit-of-work insert ordering between the two unrelated models.
            await self._session.flush()
            self._session.add(idempotencyRecord)
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            return await self._resolveIdempotencyConflict(scope, idempotencyKey, fingerprint)
        return TaskCreationResult(task=record, wasCreated=True)

    async def _resolveIdempotencyConflict(
        self, scope: str, idempotencyKey: str, fingerprint: str
    ) -> TaskCreationResult:
        existing = await self._session.scalar(
            select(IdempotencyRecord).where(
                IdempotencyRecord.scope == scope,
                IdempotencyRecord.idempotencyKey == idempotencyKey,
            )
        )
        if existing is None:
            # The row we collided with is gone by the time we re-read it -
            # extremely unlikely (nothing deletes idempotency records), but
            # safer to surface clearly than to retry silently forever.
            raise IdempotencyConflictError(idempotencyKey)
        if existing.requestFingerprint != fingerprint:
            raise IdempotencyConflictError(idempotencyKey)
        existingTask = await self.getTaskById(existing.taskId)
        return TaskCreationResult(task=existingTask, wasCreated=False)

    async def getTaskById(self, taskId: uuid.UUID) -> TaskRecord:
        record = await self._session.get(TaskRecord, taskId)
        if record is None:
            raise TaskNotFoundError(taskId)
        return record

    async def listTasks(
        self,
        limit: int,
        statusFilter: str | None = None,
        taskTypeFilter: str | None = None,
        afterCursor: tuple[datetime, uuid.UUID] | None = None,
    ) -> list[TaskRecord]:
        """Deterministically ordered (``created_at``, ``id`` - matching
        ``ix_tasks_created_at_id``), so new inserts never shift a page
        already handed out (FR3). Pass ``limit + 1`` and check for the
        extra row to know whether another page exists - this method
        itself just returns what's asked for.
        """
        statement = select(TaskRecord).order_by(TaskRecord.createdAt, TaskRecord.id).limit(limit)
        if statusFilter is not None:
            statement = statement.where(TaskRecord.status == statusFilter)
        if taskTypeFilter is not None:
            statement = statement.where(TaskRecord.taskType == taskTypeFilter)
        if afterCursor is not None:
            cursorCreatedAt, cursorId = afterCursor
            statement = statement.where(
                sa_tuple(TaskRecord.createdAt, TaskRecord.id) > (cursorCreatedAt, cursorId)
            )
        return list((await self._session.execute(statement)).scalars().all())

    async def cancelTask(self, taskId: uuid.UUID, cancelledAt: datetime) -> TaskRecord:
        """Cancels a task that hasn't started yet (FR4). A task that's
        already ``running`` or otherwise past ``queued`` can't be
        cancelled here - since cancelling in-flight work would require
        the worker's cooperation, which doesn't exist yet.

        This is a conditional ``UPDATE ... WHERE status = 'queued'``, not
        a read-then-write - a worker's ``claimNextTasks`` can race this
        call for the same row, and whichever one's UPDATE actually
        commits first is the one that wins; the loser's WHERE clause
        simply matches nothing. A plain "fetch, check in Python, write
        back" would have a real TOCTOU gap here (caught by
        testCancelRacingWithClaimNeverCancelsAClaimedTask).
        """
        statement = (
            sa_update(TaskRecord)
            .where(TaskRecord.id == taskId)
            .where(TaskRecord.status == TaskStatus.QUEUED.value)
            .values(
                status=TaskStatus.CANCELLED.value, completedAt=cancelledAt, updatedAt=cancelledAt
            )
            .returning(TaskRecord.id)
        )
        result = await self._session.execute(statement)
        cancelledId = result.scalar_one_or_none()
        await self._session.commit()
        # This is a Core-style UPDATE, so a `task` object already in this
        # session's identity map won't have picked up its new attribute
        # values on its own (synchronize_session's column-name matching
        # turned out not to be reliable across Python/SQL name
        # differences like completedAt/completed_at) - expire everything
        # so the getTaskById() below does a real SELECT instead of
        # returning stale in-memory state.
        self._session.expire_all()

        if cancelledId is None:
            # Either it doesn't exist (raises TaskNotFoundError) or it's no
            # longer queued - let the state machine produce the right error.
            task = await self.getTaskById(taskId)
            applyTransition(TaskStatus(task.status), TaskEvent.CANCEL_ACCEPTED)
            raise AssertionError("unreachable: applyTransition above must raise")

        return await self.getTaskById(taskId)

    async def listDeadLetterTasks(self, limit: int = 50) -> list[TaskRecord]:
        """Most-recently-dead-lettered first. A basic listing - stable,
        filtered pagination for every task status is Phase 4's job.
        """
        statement = (
            select(TaskRecord)
            .where(TaskRecord.status == TaskStatus.DEAD_LETTER.value)
            .order_by(TaskRecord.updatedAt.desc())
            .limit(limit)
        )
        return list((await self._session.execute(statement)).scalars().all())

    async def requeueDeadLetterTask(self, taskId: uuid.UUID, requeuedAt: datetime) -> TaskRecord:
        """Administratively requeue a dead-lettered task - resets its
        attempt count so it gets a fresh retry budget, but keeps every
        existing ``task_attempts`` row for audit (PROJECT_PLAN.md
        section 6: "keep the original task and its history inspectable").

        ``attemptCount`` resets to 0; ``totalAttemptCount`` deliberately
        does not - it's what becomes the next ``task_attempts.attempt_number``,
        which must never repeat for this task (the unique constraint
        covers its whole lifetime, not just the current retry budget).
        """
        task = await self.getTaskById(taskId)
        task.status = applyTransition(TaskStatus(task.status), TaskEvent.ADMIN_REQUEUE)
        task.attemptCount = 0
        task.scheduledAt = requeuedAt
        task.updatedAt = requeuedAt
        task.leaseOwner = None
        task.leaseExpiresAt = None
        await self._session.commit()
        return task

    async def claimNextTasks(
        self, workerId: str, leaseSeconds: int, batchSize: int = 1
    ) -> list[TaskRecord]:
        """Atomically claim up to ``batchSize`` eligible tasks for ``workerId``.

        ``FOR UPDATE SKIP LOCKED`` is what makes this safe under concurrent
        workers: a second worker's concurrent call simply skips rows already
        locked by the first, so no two workers can claim the same row - see
        ADR 0003.
        """
        now = datetime.now(UTC)
        statement = (
            select(TaskRecord)
            .where(TaskRecord.status == TaskStatus.QUEUED.value)
            .where(TaskRecord.scheduledAt <= now)
            .order_by(TaskRecord.scheduledAt, TaskRecord.createdAt)
            .limit(batchSize)
            .with_for_update(skip_locked=True)
        )
        records = list((await self._session.execute(statement)).scalars().all())
        for record in records:
            record.status = applyTransition(TaskStatus(record.status), TaskEvent.WORKER_CLAIMED)
            record.leaseOwner = workerId
            record.leaseExpiresAt = now + timedelta(seconds=leaseSeconds)
            record.startedAt = record.startedAt or now
            record.attemptCount += 1
            record.totalAttemptCount += 1
            record.updatedAt = now
        await self._session.commit()
        return records

    async def findExpiredLeaseTasks(self, now: datetime, batchSize: int = 50) -> list[TaskRecord]:
        """Tasks stuck ``running`` past their lease - the worker that
        claimed them is presumed dead (ADR 0003). ``FOR UPDATE SKIP LOCKED``
        so concurrent recovery passes never double-process the same row.

        The row locks last until the caller's next commit, which keeps a
        late renewal or completion from slipping in before
        ``applyLeaseExpired``.
        """
        statement = (
            select(TaskRecord)
            .where(TaskRecord.status == TaskStatus.RUNNING.value)
            .where(TaskRecord.leaseExpiresAt < now)
            .limit(batchSize)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        return list((await self._session.execute(statement)).scalars().all())

    async def applyLeaseExpired(self, task: TaskRecord, now: datetime) -> None:
        """Return a task whose lease expired to ``queued``, immediately
        eligible (no backoff - the task itself never failed, its worker
        just vanished).
        """
        task.status = applyTransition(TaskStatus(task.status), TaskEvent.LEASE_EXPIRED)
        task.leaseOwner = None
        task.leaseExpiresAt = None
        task.scheduledAt = now
        task.updatedAt = now
        await self._session.commit()

    async def renewLease(self, claim: TaskRecord, leaseSeconds: int) -> bool:
        """Extend the lease on ``claim``; False if the claim is no longer held.

        ``claim`` is the record ``claimNextTasks`` returned. Its owner and
        ``totalAttemptCount`` together identify one claim: the owner alone
        is not enough, because every claim loop in a process shares one
        worker ID and could re-claim the same task.
        """
        now = datetime.now(UTC)
        renewedId = await self._session.scalar(
            sa_update(TaskRecord)
            .where(
                TaskRecord.id == claim.id,
                TaskRecord.status == TaskStatus.RUNNING.value,
                TaskRecord.leaseOwner == claim.leaseOwner,
                TaskRecord.totalAttemptCount == claim.totalAttemptCount,
            )
            .values(leaseExpiresAt=now + timedelta(seconds=leaseSeconds), updatedAt=now)
            .returning(TaskRecord.id)
            .execution_options(synchronize_session=False)
        )
        await self._session.commit()
        return renewedId is not None

    async def _lockHeldClaim(self, claim: TaskRecord) -> TaskRecord:
        """Lock and return the current row for ``claim``, or raise
        LeaseLostError if that claim is no longer the task's current one.
        """
        task = await self._session.scalar(
            select(TaskRecord)
            .where(
                TaskRecord.id == claim.id,
                TaskRecord.status == TaskStatus.RUNNING.value,
                TaskRecord.leaseOwner == claim.leaseOwner,
                TaskRecord.totalAttemptCount == claim.totalAttemptCount,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if task is None:
            raise LeaseLostError(claim.id)
        return task

    async def recordSuccess(
        self, claim: TaskRecord, result: dict[str, object], completedAt: datetime
    ) -> None:
        """Complete the task, or raise LeaseLostError if ``claim`` is stale."""
        task = await self._lockHeldClaim(claim)
        task.status = applyTransition(TaskStatus(task.status), TaskEvent.HANDLER_SUCCEEDED)
        task.result = result
        task.completedAt = completedAt
        task.updatedAt = completedAt
        task.leaseOwner = None
        task.leaseExpiresAt = None
        await self._session.commit()

    async def recordFailure(
        self,
        claim: TaskRecord,
        errorCode: str,
        errorMessage: str,
        failedAt: datetime,
        isPermanent: bool,
        baseDelaySeconds: float,
        maxDelaySeconds: float,
    ) -> AttemptOutcome:
        """Apply a failed attempt's consequence and return which one:

        - ``isPermanent`` -> ``failed``, regardless of attempts remaining
          (ADR 0004: a handler raises PermanentTaskError for this).
        - attempts exhausted -> ``dead_letter``.
        - otherwise -> back to ``queued``, with bounded exponential
          backoff plus jitter (``domain/retryPolicy.py``) before it's
          eligible to be claimed again.

        Raises LeaseLostError, changing nothing, if ``claim`` is stale.
        """
        task = await self._lockHeldClaim(claim)
        task.lastErrorCode = errorCode
        task.lastErrorMessage = errorMessage
        task.updatedAt = failedAt
        task.leaseOwner = None
        task.leaseExpiresAt = None

        if isPermanent:
            task.status = applyTransition(TaskStatus(task.status), TaskEvent.PERMANENT_FAILURE)
            outcome = AttemptOutcome.FAILED
        elif task.attemptCount >= task.maxAttempts:
            task.status = applyTransition(TaskStatus(task.status), TaskEvent.RETRY_LIMIT_EXHAUSTED)
            outcome = AttemptOutcome.DEAD_LETTER
        else:
            task.status = applyTransition(
                TaskStatus(task.status), TaskEvent.RETRYABLE_FAILURE_WITH_ATTEMPTS_REMAINING
            )
            delaySeconds = computeRetryDelaySeconds(
                nextAttemptNumber=task.attemptCount + 1,
                baseDelaySeconds=baseDelaySeconds,
                maxDelaySeconds=maxDelaySeconds,
            )
            task.scheduledAt = failedAt + timedelta(seconds=delaySeconds)
            outcome = AttemptOutcome.RETRIED

        await self._session.commit()
        return outcome


class TaskAttemptRepository:
    """Owns all SQL for the ``task_attempts`` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def startAttempt(
        self, taskId: uuid.UUID, attemptNumber: int, workerId: str, startedAt: datetime
    ) -> TaskAttemptRecord:
        attempt = TaskAttemptRecord(
            id=uuid.uuid4(),
            taskId=taskId,
            attemptNumber=attemptNumber,
            workerId=workerId,
            startedAt=startedAt,
        )
        self._session.add(attempt)
        await self._session.commit()
        return attempt

    async def finishAttempt(
        self,
        attempt: TaskAttemptRecord,
        outcome: AttemptOutcome,
        endedAt: datetime,
        errorCode: str | None = None,
        errorMessage: str | None = None,
    ) -> None:
        self._applyOutcome(attempt, outcome, endedAt, errorCode, errorMessage)
        await self._session.commit()

    @staticmethod
    def _applyOutcome(
        attempt: TaskAttemptRecord,
        outcome: AttemptOutcome,
        endedAt: datetime,
        errorCode: str | None = None,
        errorMessage: str | None = None,
    ) -> None:
        attempt.endedAt = endedAt
        attempt.outcome = outcome.value
        attempt.errorCode = errorCode
        attempt.errorMessage = errorMessage
        attempt.durationMs = int((endedAt - attempt.startedAt).total_seconds() * 1000)

    async def closeOrphanedAttempt(
        self, taskId: uuid.UUID, attemptNumber: int, endedAt: datetime
    ) -> None:
        """Close out the still-open attempt row for a task whose lease
        expired - the worker that opened it never got to call
        ``finishAttempt`` itself. A no-op if there isn't one (e.g. the
        worker finished and committed just as the lease was being
        recovered) - recovery never overwrites a real outcome.

        Does not commit: the caller commits it together with the task's
        own change, so the two can never disagree.
        """
        attempt = await self._session.scalar(
            select(TaskAttemptRecord)
            .where(
                TaskAttemptRecord.taskId == taskId,
                TaskAttemptRecord.attemptNumber == attemptNumber,
                TaskAttemptRecord.outcome.is_(None),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if attempt is None:
            return
        self._applyOutcome(
            attempt,
            AttemptOutcome.LEASE_EXPIRED,
            endedAt=endedAt,
            errorMessage="Worker lease expired before the attempt finished",
        )
