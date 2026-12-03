from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .domain import JobStatus, QueuedJob, RunCheckpoint, RunStatus, TaskSpec
from .policy import ToolPolicy
from .runner import AgentRun
from .store import RunStore, get_default_store
from .tools import ToolRegistry, build_default_registry

logger = logging.getLogger("agent.queue")


@dataclass(frozen=True)
class WorkerStats:
    worker_id: str
    processed: int
    completed: int
    failed: int


class TaskQueueManager:
    """Durable SQLite-backed task queue with atomic leases, heartbeats, and crash recovery."""

    def __init__(
        self,
        store: RunStore | None = None,
        registry: ToolRegistry | None = None,
        policy: ToolPolicy | None = None,
    ) -> None:
        self.store = store or get_default_store()
        self.registry = registry or build_default_registry()
        self.policy = policy or ToolPolicy()

    def enqueue(
        self,
        task: TaskSpec,
        priority: int = 5,
        source: str = "api",
        callback_url: str | None = None,
        max_attempts: int = 3,
    ) -> QueuedJob:
        run_id = uuid.uuid4().hex[:12]
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        resolved_cb = callback_url or task.callback_url
        stored_task = task.model_copy(
            update={
                "callback_url": resolved_cb,
                "external_source": task.external_source or source,
            }
        )
        checkpoint = RunCheckpoint(
            run_id=run_id,
            task=stored_task,
            status=RunStatus.INTAKE,
            max_retries=stored_task.max_retries,
        )
        self.store.save_checkpoint(checkpoint)

        job = QueuedJob(
            job_id=job_id,
            run_id=run_id,
            task=stored_task,
            status=JobStatus.QUEUED,
            priority=priority,
            max_attempts=max_attempts,
            source=source,
            callback_url=resolved_cb,
        )
        return self.store.enqueue_job(job)

    def recover_stale_jobs(self) -> int:
        return self.store.requeue_expired_leases()

    def process_next(
        self,
        worker_id: str = "worker-1",
        lease_seconds: int = 120,
        on_complete: Callable[[QueuedJob, dict[str, Any]], None] | None = None,
    ) -> tuple[QueuedJob, dict[str, Any]] | None:
        self.store.requeue_expired_leases()
        job = self.store.claim_next_job(worker_id=worker_id, lease_seconds=lease_seconds)
        if not job:
            return None

        stop_heartbeat = threading.Event()
        heartbeat_interval = max(1.0, min(15.0, lease_seconds / 3.0))

        def _heartbeat() -> None:
            while not stop_heartbeat.wait(heartbeat_interval):
                if not self.store.renew_job_lease(job.job_id, worker_id, lease_seconds):
                    break

        hb_thread = threading.Thread(target=_heartbeat, daemon=True)
        hb_thread.start()

        try:
            existing_cp = self.store.get_checkpoint(job.run_id)
            run = AgentRun(
                task=job.task,
                registry=self.registry,
                policy=self.policy,
                run_id=job.run_id,
                store=self.store,
                existing_checkpoint=existing_cp,
            )
            res = run.execute()
            run_status = str(res.get("status", "failed"))

            if run_status in (
                RunStatus.COMPLETED.value,
                RunStatus.AWAITING_APPROVAL.value,
                RunStatus.PAUSED.value,
            ):
                self.store.complete_job(job.job_id, result_status=run_status)
            else:
                diag = res.get("failure_diagnosis")
                msg = (
                    diag.get("message", "Execution failed")
                    if isinstance(diag, dict)
                    else f"Run ended with status '{run_status}'"
                )
                self.store.fail_job(job.job_id, error=str(msg), retry_delay_seconds=0.0)

            updated_job = self.store.get_job(job.job_id) or job
            if on_complete:
                on_complete(updated_job, res)
            else:
                self._maybe_emit_callback(updated_job, res)
            return updated_job, res
        except Exception as exc:
            logger.exception("Worker %s crashed on job %s", worker_id, job.job_id)
            failed_job = self.store.fail_job(job.job_id, error=str(exc), retry_delay_seconds=1.0)
            return (failed_job or job), {
                "run_id": job.run_id,
                "status": "failed",
                "error": str(exc),
            }
        finally:
            stop_heartbeat.set()
            hb_thread.join(timeout=1.0)

    def _maybe_emit_callback(self, job: QueuedJob, res: dict[str, Any]) -> None:
        cb = job.callback_url or job.task.callback_url or os.getenv("OPENBOT_CALLBACK_URL")
        if not cb:
            return
        try:
            from .integrations.openbot import notify_openbot_callback

            run_status = str(res.get("status", "unknown"))
            notify_openbot_callback(
                callback_url=cb,
                event_type=f"run.{run_status}",
                payload={
                    "job_id": job.job_id,
                    "run_id": job.run_id,
                    "status": run_status,
                    "task_title": job.task.title,
                    "source": job.source,
                    "session_id": job.task.external_session_id,
                    "approval_request": res.get("approval_request"),
                    "failure_diagnosis": res.get("failure_diagnosis"),
                },
            )
        except (ImportError, OSError, ValueError, RuntimeError) as exc:
            logger.warning("Failed emitting webhook callback for job %s: %s", job.job_id, exc)


class WorkerPool:
    """Concurrent multi-worker execution pool draining the durable SQLite job queue."""

    def __init__(
        self,
        queue_manager: TaskQueueManager | None = None,
        num_workers: int = 2,
        poll_interval: float = 0.25,
        lease_seconds: int = 120,
    ) -> None:
        self.queue_manager = queue_manager or TaskQueueManager()
        self.num_workers = max(1, num_workers)
        self.poll_interval = poll_interval
        self.lease_seconds = lease_seconds
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._processed = 0
        self._completed = 0
        self._failed = 0

    def _worker_loop(self, worker_idx: int) -> None:
        worker_id = f"worker-{worker_idx + 1}"
        while not self._stop_event.is_set():
            item = self.queue_manager.process_next(
                worker_id=worker_id, lease_seconds=self.lease_seconds
            )
            if item is None:
                self._stop_event.wait(self.poll_interval)
                continue
            _, res = item
            with self._lock:
                self._processed += 1
                if res.get("status") in (
                    RunStatus.COMPLETED.value,
                    RunStatus.AWAITING_APPROVAL.value,
                ):
                    self._completed += 1
                else:
                    self._failed += 1

    def start(self) -> None:
        self._stop_event.clear()
        self._threads = [
            threading.Thread(target=self._worker_loop, args=(i,), daemon=True)
            for i in range(self.num_workers)
        ]
        for t in self._threads:
            t.start()

    def stop(self, timeout: float = 5.0) -> WorkerStats:
        self._stop_event.set()
        for t in self._threads:
            t.join(timeout=timeout)
        self._threads = []
        with self._lock:
            return WorkerStats(
                worker_id=f"pool-{self.num_workers}",
                processed=self._processed,
                completed=self._completed,
                failed=self._failed,
            )

    def drain(self, timeout: float = 15.0) -> WorkerStats:
        """Process all currently queued/running jobs cleanly before stopping."""
        deadline = time.monotonic() + timeout
        self.start()
        try:
            while time.monotonic() < deadline:
                stats = self.queue_manager.store.queue_stats()
                pending = stats.get("queued", 0) + stats.get("running", 0) + stats.get("leased", 0)
                if pending == 0:
                    break
                time.sleep(0.05)
        finally:
            result_stats = self.stop(timeout=min(5.0, max(1.0, timeout)))
        return result_stats
