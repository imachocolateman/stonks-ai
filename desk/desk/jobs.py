from datetime import datetime, timedelta
from time import monotonic
from typing import Literal

from psycopg import Error
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict

from desk.db import DB, ID
from desk.imports import approve
from desk.journal import post

LEASE = timedelta(minutes=1)
MAX_ATTEMPTS = 3


class Claim(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    id: ID
    attempt: int
    status: Literal["running", "succeeded", "failed"]


def _check_import_proof(db: DB, job_id: ID) -> None:
    if db.execute(
        """SELECT 1 FROM job j WHERE j.id=%s AND j.work_key LIKE 'import:%%'
        AND NOT EXISTS (SELECT 1 FROM journal_batch b JOIN job receipt
            ON receipt.work_key='journal:'||b.batch_id::text
            WHERE j.work_key='import:'||b.batch_id::text
            AND receipt.status='succeeded' AND receipt.checkpoint=j.checkpoint
            AND j.checkpoint=jsonb_build_object('revision',b.revision))""",
        (job_id,),
    ).fetchone():
        raise ValueError("missing import commit proof")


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
            ORDER BY (
                SELECT a.revision FROM import_approval a
                WHERE job.work_key = 'import:' || a.id::text
            ) NULLS LAST, id
            FOR UPDATE SKIP LOCKED LIMIT 1
            """,
            (now, now),
        ).fetchone()
        if row is None:
            return None
        job_id, attempts, completed_at = row
        if completed_at is not None:
            _check_import_proof(db, job_id)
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
    if now.utcoffset() is None:
        raise ValueError("lease requires an instant")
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
    if now.utcoffset() is None:
        raise ValueError("lease requires an instant")
    with db.transaction():
        result = db.execute(
            """
            UPDATE job SET lease_until = NULL,
                status = CASE WHEN completed_at IS NOT NULL THEN 'succeeded'
                              WHEN attempts = %s THEN 'failed' ELSE 'queued' END,
                retry_at = CASE WHEN completed_at IS NULL AND attempts < %s THEN %s END,
                last_error = CASE WHEN completed_at IS NULL THEN 'work failed' END
            WHERE id = %s AND attempts = %s AND status = 'running' AND lease_until > %s
            """,
            (MAX_ATTEMPTS, MAX_ATTEMPTS, now + LEASE, claim.id, claim.attempt, now),
        )
        return result.rowcount == 1


def _post_import(db: DB, claim: Claim, now: datetime, started: float) -> None:
    with db.transaction():
        db.execute("SET LOCAL TIME ZONE 'UTC'")
        key = db.execute(
            "SELECT work_key FROM job WHERE id=%s", (claim.id,)
        ).fetchone()[0]
        if not key.startswith("import:"):
            return
        batch_id = ID(key.removeprefix("import:"))
        stored = db.execute(
            """SELECT p.id,p.revision,o.revision FROM import_approval a
            JOIN import_preview p ON p.id=a.preview_id JOIN owner o ON o.id=a.owner_id
            WHERE a.id=%s FOR UPDATE OF o""",
            (batch_id,),
        ).fetchone()
        if not stored or key != f"import:{batch_id}":
            raise ValueError("unknown approval")
        preview_id, preview_revision, current_revision = stored
        # An explicit opening replacement is already terminal. Never retry it as
        # a normal post; both operations require the same durable journal proof.
        prior = db.execute(
            "SELECT revision FROM journal_batch WHERE batch_id=%s", (batch_id,)
        ).fetchone()
        if prior:
            revision = prior[0]
        else:
            batch = approve(db, preview_id, preview_revision)
            revision = post(db, batch, current_revision)
        db.execute(
            "UPDATE job SET checkpoint=%s WHERE id=%s",
            (Jsonb({"revision": revision}), claim.id),
        )
        _check_import_proof(db, claim.id)
        _mark_completed(db, claim, now + timedelta(seconds=monotonic() - started))


def run_one(db: DB, now: datetime) -> bool:
    """Handle at most one eligible job. True means work was claimed, not success."""
    started = monotonic()
    claim = _claim(db, now)
    if claim is None:
        return False
    if claim.status == "running":
        try:
            _post_import(db, claim, now, started)
        except (ValueError, Error, OSError):
            # The domain transaction rolled back. Do not persist private diagnostics.
            pass
        if monotonic() - started < LEASE.total_seconds():
            _finish(db, claim, now)
    return True
