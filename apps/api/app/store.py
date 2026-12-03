from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .domain import (
    EvidenceRecord,
    FailureCategory,
    FailureDiagnosis,
    JobStatus,
    JournalOperation,
    OperationState,
    QueuedJob,
    RunCheckpoint,
    RunEvent,
    RunStatus,
    TaskSpec,
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class RunStore:
    """Thread-safe SQLite store for run checkpoints, operation journal, and audit evidence."""

    def __init__(self, db_path: str | None = None) -> None:
        if db_path is None:
            raw_url = os.getenv("DATABASE_URL", "sqlite:///./agentic_engineer.db")
            if raw_url.startswith("sqlite:///"):
                db_path = raw_url.replace("sqlite:///", "", 1)
            else:
                db_path = "agentic_engineer.db"
        self.db_path = Path(db_path).resolve()
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._get_connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    repository TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    checkpoint_json TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    message TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS evidence (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    category TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    passed INTEGER NOT NULL,
                    data_json TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS operations (
                    operation_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    tool TEXT NOT NULL,
                    input_hash TEXT NOT NULL,
                    precondition_hash TEXT,
                    postcondition_hash TEXT,
                    state TEXT NOT NULL,
                    execution_attempt INTEGER NOT NULL DEFAULT 1,
                    inputs_json TEXT NOT NULL,
                    result_json TEXT,
                    error TEXT,
                    recovery_status TEXT,
                    started_at TEXT,
                    completed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ops_run_id ON operations(run_id);")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ops_idempotency ON operations(idempotency_key);"
            )
            conn.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    task_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 5,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    worker_id TEXT,
                    lease_expires_at TEXT,
                    available_at TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'api',
                    callback_url TEXT,
                    last_error TEXT,
                    result_status TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_status_prio ON jobs(status, priority DESC, created_at ASC);"
            )
            conn.commit()

    # --- Run Checkpoint APIs ---

    def save_checkpoint(self, checkpoint: RunCheckpoint) -> None:
        now = _utc_now_iso()
        if not checkpoint.created_at:
            checkpoint.created_at = now
        checkpoint.updated_at = now

        checkpoint_json = checkpoint.model_dump_json()
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO runs (run_id, title, description, repository, status, created_at, updated_at, checkpoint_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status=excluded.status,
                    updated_at=excluded.updated_at,
                    checkpoint_json=excluded.checkpoint_json
            """,
                (
                    checkpoint.run_id,
                    checkpoint.task.title,
                    checkpoint.task.description,
                    checkpoint.task.repository,
                    checkpoint.status.value,
                    checkpoint.created_at,
                    checkpoint.updated_at,
                    checkpoint_json,
                ),
            )
            conn.commit()

    def get_checkpoint(self, run_id: str) -> RunCheckpoint | None:
        with self._get_connection() as conn:
            cursor = conn.execute("SELECT checkpoint_json FROM runs WHERE run_id = ?", (run_id,))
            row = cursor.fetchone()
            if not row:
                return None
            data = json.loads(row["checkpoint_json"])
            return RunCheckpoint.model_validate(data)

    def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT run_id, title, description, repository, status, created_at, updated_at
                FROM runs
                ORDER BY updated_at DESC
                LIMIT ?
            """,
                (limit,),
            )
            rows = cursor.fetchall()
            return [dict(row) for row in rows]

    def cancel_run(
        self, run_id: str, reason: str = "Operator requested cancellation"
    ) -> RunCheckpoint | None:
        checkpoint = self.get_checkpoint(run_id)
        if not checkpoint:
            return None
        checkpoint.cancellation_requested = True
        checkpoint.status = RunStatus.FAILED
        checkpoint.failure_diagnosis = FailureDiagnosis(
            category=FailureCategory.CANCELLED,
            message=reason,
            recoverable=False,
            suggested_recovery="Task was cancelled by operator request.",
        )
        self.save_checkpoint(checkpoint)
        return checkpoint

    def append_event(self, run_id: str, event: RunEvent) -> None:
        timestamp = event.timestamp or _utc_now_iso()
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO events (run_id, sequence, status, message, timestamp)
                VALUES (?, ?, ?, ?, ?)
            """,
                (run_id, event.sequence, event.status.value, event.message, timestamp),
            )
            conn.commit()

    def append_evidence(self, run_id: str, record: EvidenceRecord) -> None:
        timestamp = record.timestamp or _utc_now_iso()
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO evidence (run_id, source, category, summary, passed, data_json, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    run_id,
                    record.source,
                    record.category,
                    record.summary,
                    1 if record.passed else 0,
                    json.dumps(record.data),
                    timestamp,
                ),
            )
            conn.commit()

    # --- Operation Journal APIs ---

    def create_operation(self, op: JournalOperation) -> None:
        now = _utc_now_iso()
        created = op.created_at or now
        updated = op.updated_at or now
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO operations (
                    operation_id, run_id, step_id, idempotency_key, tool, input_hash,
                    precondition_hash, postcondition_hash, state, execution_attempt,
                    inputs_json, result_json, error, recovery_status, started_at,
                    completed_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    execution_attempt = operations.execution_attempt + 1,
                    state = excluded.state,
                    updated_at = excluded.updated_at
            """,
                (
                    op.operation_id,
                    op.run_id,
                    op.step_id,
                    op.idempotency_key,
                    op.tool,
                    op.input_hash,
                    op.precondition_hash,
                    op.postcondition_hash,
                    op.state.value,
                    op.execution_attempt,
                    json.dumps(op.inputs),
                    json.dumps(op.result) if op.result else None,
                    op.error,
                    op.recovery_status,
                    op.started_at,
                    op.completed_at,
                    created,
                    updated,
                ),
            )
            conn.commit()

    def update_operation_state(
        self,
        operation_id: str,
        state: OperationState,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        postcondition_hash: str | None = None,
        recovery_status: str | None = None,
        completed_at: str | None = None,
        execution_attempt: int | None = None,
    ) -> None:
        now = _utc_now_iso()
        with self._get_connection() as conn:
            conn.execute(
                """
                UPDATE operations SET
                    state = ?,
                    result_json = CASE WHEN ? IS NOT NULL THEN ? ELSE result_json END,
                    error = CASE WHEN ? IS NOT NULL THEN ? ELSE error END,
                    postcondition_hash = CASE WHEN ? IS NOT NULL THEN ? ELSE postcondition_hash END,
                    recovery_status = CASE WHEN ? IS NOT NULL THEN ? ELSE recovery_status END,
                    completed_at = CASE WHEN ? IS NOT NULL THEN ? ELSE completed_at END,
                    execution_attempt = CASE WHEN ? IS NOT NULL THEN ? ELSE execution_attempt END,
                    updated_at = ?
                WHERE operation_id = ?
            """,
                (
                    state.value,
                    json.dumps(result) if result is not None else None,
                    json.dumps(result) if result is not None else None,
                    error,
                    error,
                    postcondition_hash,
                    postcondition_hash,
                    recovery_status,
                    recovery_status,
                    completed_at or now,
                    completed_at or now,
                    execution_attempt,
                    execution_attempt,
                    now,
                    operation_id,
                ),
            )
            conn.commit()

    def get_operation(self, operation_id: str) -> JournalOperation | None:
        with self._get_connection() as conn:
            cursor = conn.execute(
                "SELECT * FROM operations WHERE operation_id = ?", (operation_id,)
            )
            row = cursor.fetchone()
            if not row:
                return None
            return self._row_to_operation(row)

    def get_operation_by_idempotency_key(self, idempotency_key: str) -> JournalOperation | None:
        with self._get_connection() as conn:
            cursor = conn.execute(
                "SELECT * FROM operations WHERE idempotency_key = ?", (idempotency_key,)
            )
            row = cursor.fetchone()
            if not row:
                return None
            return self._row_to_operation(row)

    def list_operations_for_run(self, run_id: str) -> list[JournalOperation]:
        with self._get_connection() as conn:
            cursor = conn.execute(
                "SELECT * FROM operations WHERE run_id = ? ORDER BY created_at ASC", (run_id,)
            )
            rows = cursor.fetchall()
            return [self._row_to_operation(row) for row in rows]

    def mark_interrupted_operations(self, run_id: str) -> list[JournalOperation]:
        """Scan for operations that were left in PREPARED or RUNNING and mark them INTERRUPTED."""
        now = _utc_now_iso()
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT operation_id FROM operations
                WHERE run_id = ? AND state IN ('prepared', 'running')
            """,
                (run_id,),
            )
            ids = [row["operation_id"] for row in cursor.fetchall()]
            if ids:
                placeholders = ",".join("?" * len(ids))
                conn.execute(
                    f"""
                    UPDATE operations
                    SET state = 'interrupted',
                        recovery_status = 'detected_unclean_termination',
                        updated_at = ?
                    WHERE operation_id IN ({placeholders})
                """,
                    [now, *ids],
                )
                conn.commit()

        return [op for op_id in ids if (op := self.get_operation(op_id))]

    @staticmethod
    def _row_to_operation(row: sqlite3.Row) -> JournalOperation:
        return JournalOperation(
            operation_id=row["operation_id"],
            run_id=row["run_id"],
            step_id=row["step_id"],
            idempotency_key=row["idempotency_key"],
            tool=row["tool"],
            input_hash=row["input_hash"],
            precondition_hash=row["precondition_hash"],
            postcondition_hash=row["postcondition_hash"],
            state=OperationState(row["state"]),
            execution_attempt=row["execution_attempt"],
            inputs=json.loads(row["inputs_json"]) if row["inputs_json"] else {},
            result=json.loads(row["result_json"]) if row["result_json"] else None,
            error=row["error"],
            recovery_status=row["recovery_status"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # --- Durable Distributed Job Queue APIs ---

    def enqueue_job(self, job: QueuedJob) -> QueuedJob:
        now = _utc_now_iso()
        job.created_at = job.created_at or now
        job.updated_at = now
        job.available_at = job.available_at or now
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, run_id, task_json, status, priority, attempts, max_attempts,
                    worker_id, lease_expires_at, available_at, source, callback_url,
                    last_error, result_status, created_at, updated_at, completed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.job_id,
                    job.run_id,
                    job.task.model_dump_json(),
                    job.status.value,
                    job.priority,
                    job.attempts,
                    job.max_attempts,
                    job.worker_id,
                    job.lease_expires_at,
                    job.available_at,
                    job.source,
                    job.callback_url,
                    job.last_error,
                    job.result_status,
                    job.created_at,
                    job.updated_at,
                    job.completed_at,
                ),
            )
            conn.commit()
        return job

    def get_job(self, job_id: str) -> QueuedJob | None:
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row else None

    def list_jobs(self, status: str | None = None, limit: int = 100) -> list[QueuedJob]:
        with self._get_connection() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_job(row) for row in rows]

    def requeue_expired_leases(self) -> int:
        now = _utc_now_iso()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            rows = conn.execute(
                """
                SELECT job_id, attempts, max_attempts FROM jobs
                WHERE status IN ('leased', 'running')
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at < ?
                """,
                (now,),
            ).fetchall()
            requeued = 0
            for row in rows:
                next_status = (
                    JobStatus.DEAD_LETTER.value
                    if row["attempts"] >= row["max_attempts"]
                    else JobStatus.QUEUED.value
                )
                conn.execute(
                    """
                    UPDATE jobs SET status = ?, worker_id = NULL, lease_expires_at = NULL,
                        last_error = 'Worker lease expired before completion.', updated_at = ?
                    WHERE job_id = ?
                    """,
                    (next_status, now, row["job_id"]),
                )
                if next_status == JobStatus.QUEUED.value:
                    requeued += 1
            conn.commit()
            return requeued

    def claim_next_job(self, worker_id: str, lease_seconds: int = 120) -> QueuedJob | None:
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        lease_exp = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE status = 'queued' AND available_at <= ?
                ORDER BY priority DESC, created_at ASC
                LIMIT 1
                """,
                (now,),
            ).fetchone()
            if not row:
                conn.commit()
                return None

            job_id = row["job_id"]
            new_attempts = int(row["attempts"]) + 1
            conn.execute(
                """
                UPDATE jobs
                SET status = 'running', worker_id = ?, lease_expires_at = ?,
                    attempts = ?, updated_at = ?
                WHERE job_id = ? AND status = 'queued'
                """,
                (worker_id, lease_exp, new_attempts, now, job_id),
            )
            updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            conn.commit()
            return self._row_to_job(updated) if updated else None

    def renew_job_lease(self, job_id: str, worker_id: str, lease_seconds: int = 120) -> bool:
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        lease_exp = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
        with self._get_connection() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET lease_expires_at = ?, updated_at = ?
                WHERE job_id = ? AND worker_id = ? AND status = 'running'
                """,
                (lease_exp, now, job_id, worker_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def complete_job(self, job_id: str, result_status: str) -> None:
        now = _utc_now_iso()
        with self._get_connection() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, result_status = ?, lease_expires_at = NULL,
                    updated_at = ?, completed_at = ?
                WHERE job_id = ?
                """,
                (JobStatus.COMPLETED.value, result_status, now, now, job_id),
            )
            conn.commit()

    def fail_job(
        self, job_id: str, error: str, retry_delay_seconds: float = 0.0
    ) -> QueuedJob | None:
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        next_avail = (now_dt + timedelta(seconds=max(0.0, retry_delay_seconds))).isoformat()
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row:
                return None
            attempts = int(row["attempts"])
            max_attempts = int(row["max_attempts"])
            next_status = (
                JobStatus.DEAD_LETTER.value if attempts >= max_attempts else JobStatus.QUEUED.value
            )
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, worker_id = NULL, lease_expires_at = NULL,
                    available_at = ?, last_error = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (next_status, next_avail, error[:2000], now, job_id),
            )
            updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            conn.commit()
            return self._row_to_job(updated) if updated else None

    def queue_stats(self) -> dict[str, int]:
        counts: dict[str, int] = {status.value: 0 for status in JobStatus}
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) as cnt FROM jobs GROUP BY status"
            ).fetchall()
            for row in rows:
                counts[row["status"]] = int(row["cnt"])
        counts["total"] = sum(counts.values())
        return counts

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> QueuedJob:
        return QueuedJob(
            job_id=row["job_id"],
            run_id=row["run_id"],
            task=TaskSpec.model_validate_json(row["task_json"]),
            status=JobStatus(row["status"]),
            priority=int(row["priority"]),
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            worker_id=row["worker_id"],
            lease_expires_at=row["lease_expires_at"],
            available_at=row["available_at"],
            source=row["source"],
            callback_url=row["callback_url"],
            last_error=row["last_error"],
            result_status=row["result_status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
        )


_default_store: RunStore | None = None


def get_default_store() -> RunStore:
    global _default_store
    if _default_store is None:
        _default_store = RunStore()
    return _default_store
