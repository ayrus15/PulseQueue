"""Finds tasks whose worker lease expired and returns them to ``queued``.

Runs from the worker's own poll loop (see workers/worker.py), not as a
separate scheduled job - one code path for "new work" and "abandoned
work," per ADR 0002/0003.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from pulsequeue.persistence.repositories import TaskAttemptRepository, TaskRepository

logger = logging.getLogger(__name__)

MAX_RECOVERIES_PER_PASS = 50


async def recoverExpiredLeases(session: AsyncSession, now: datetime) -> list[uuid.UUID]:
    """Recover tasks whose lease has expired, as of ``now``, up to
    ``MAX_RECOVERIES_PER_PASS``.

    One task per transaction: its row stays locked from the moment it is
    found until it is requeued, so its worker cannot renew or complete it
    in between.

    Returns the recovered task IDs (empty if none were found).
    """
    taskRepository = TaskRepository(session)
    attemptRepository = TaskAttemptRepository(session)

    recoveredIds: list[uuid.UUID] = []
    while len(recoveredIds) < MAX_RECOVERIES_PER_PASS:
        expiredTasks = await taskRepository.findExpiredLeaseTasks(now, batchSize=1)
        if not expiredTasks:
            break
        task = expiredTasks[0]
        # totalAttemptCount, matching what worker.py actually passed to
        # startAttempt - attemptCount would be wrong for a task that was
        # ever requeued from dead_letter (see worker.py's own comment).
        await attemptRepository.closeOrphanedAttempt(task.id, task.totalAttemptCount, now)
        staleLeaseOwner = task.leaseOwner
        await taskRepository.applyLeaseExpired(task, now)
        logger.warning(
            "Recovered task with expired lease",
            extra={"task_id": str(task.id), "stale_lease_owner": staleLeaseOwner},
        )
        recoveredIds.append(task.id)
    return recoveredIds
