from datetime import datetime, timedelta
from typing import Literal

from psycopg.pq import TransactionStatus
from pydantic import BaseModel, ConfigDict

from desk.db import DB, ID

LEASE = timedelta(minutes=1)
MAX_ATTEMPTS = 3


class Claim(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    id: ID
    attempt: int
    status: Literal["running", "succeeded", "failed"]


def _claim(db: DB, now: datetime) -> Claim | None:
    if now.utcoffset() is None:
        raise ValueError("lease requires an instant")
    if db.info.transaction_status != TransactionStatus.IDLE:
        raise ValueError("worker needs an idle connection to commit its lease")
    with db.transaction():
        row = db.execute(
            """
            SELECT id, attempts, completed_at FROM job
            WHERE (status = 'queued' AND (retry_at IS NULL OR retry_at <= %s))
               OR (status = 'running' AND lease_until <= %s)
            ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1
            """,
            (now, now),
        ).fetchone()
        if row is None:
            return None
        job_id, attempts, completed_at = row
        if completed_at is not None:
            db.execute(
                """UPDATE job SET status = 'succeeded', lease_until = NULL,
                    last_error = NULL WHERE id = %s""",
                (job_id,),
            )
            return Claim(id=job_id, attempt=attempts, status="succeeded")
        if attempts == MAX_ATTEMPTS:
            db.execute(
                """UPDATE job SET status = 'failed', lease_until = NULL,
                    last_error = 'lease expired' WHERE id = %s""",
                (job_id,),
            )
            return Claim(id=job_id, attempt=attempts, status="failed")
        db.execute(
            """UPDATE job SET status = 'running', attempts = attempts + 1,
                lease_until = %s, retry_at = NULL WHERE id = %s""",
            (now + LEASE, job_id),
        )
        return Claim(id=job_id, attempt=attempts + 1, status="running")


def _mark_completed(db: DB, claim: Claim, now: datetime) -> None:
    """Fence the domain transaction itself, before its effects can commit."""
    if db.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("completion requires a domain transaction")
    result = db.execute(
        """UPDATE job SET completed_at = %s
           WHERE id = %s AND attempts = %s AND status = 'running'
             AND lease_until > %s AND completed_at IS NULL""",
        (now, claim.id, claim.attempt, now),
    )
    if result.rowcount != 1:
        raise ValueError("job lease lost or already completed")


def _finish(db: DB, claim: Claim, now: datetime) -> bool:
    with db.transaction():
        result = db.execute(
            """
            UPDATE job SET lease_until = NULL,
                status = CASE WHEN completed_at IS NOT NULL THEN 'succeeded'
                              WHEN attempts = %s THEN 'failed' ELSE 'queued' END,
                retry_at = CASE WHEN completed_at IS NULL AND attempts < %s THEN %s END,
                last_error = CASE WHEN completed_at IS NULL THEN 'unsupported work' END
            WHERE id = %s AND attempts = %s AND status = 'running' AND lease_until > %s
            """,
            (MAX_ATTEMPTS, MAX_ATTEMPTS, now + LEASE, claim.id, claim.attempt, now),
        )
        return result.rowcount == 1


def run_one(db: DB, now: datetime) -> bool:
    """Handle at most one eligible job. True means work was claimed, not success."""
    claim = _claim(db, now)
    if claim is None:
        return False
    if claim.status == "running":
        _finish(db, claim, now)
    return True
