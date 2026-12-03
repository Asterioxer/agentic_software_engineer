from __future__ import annotations

import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from starlette.testclient import TestClient

from app.codegraph import CodeGraph
from app.command_runner import CommandRunner
from app.deliberation import ArchitectAgent, DeliberationCouncil
from app.distillation import DatasetExporter
from app.domain import (
    JobStatus,
    JournalOperation,
    OperationState,
    PlanStep,
    QueuedJob,
    RunCheckpoint,
    RunStatus,
    StepStatus,
    TaskSpec,
)
from app.evaluation import SWEBenchRunner
from app.main import app
from app.patch import PatchApplier, compute_file_hash
from app.policy import ToolPolicy
from app.queue import TaskQueueManager, WorkerPool
from app.runner import AgentRun
from app.sandbox.base import ExecutionSandbox, SandboxResult
from app.store import RunStore
from app.tools import build_default_registry


def test_cross_file_call_graph_tracing(tmp_path: Path) -> None:
    (tmp_path / "db.py").write_text(
        "def query_user(uid: int) -> dict:\n    return {'id': uid}\n",
        encoding="utf-8",
    )
    (tmp_path / "service.py").write_text(
        "from db import query_user\n\n"
        "def get_profile(uid: int) -> dict:\n    return query_user(uid)\n",
        encoding="utf-8",
    )
    (tmp_path / "api.py").write_text(
        "from service import get_profile\n\n"
        "class UserController:\n"
        "    def show(self, uid: int) -> dict:\n"
        "        return get_profile(uid)\n",
        encoding="utf-8",
    )

    graph = CodeGraph(tmp_path).build()
    assert graph.summary()["call_edges"] >= 2

    callers = graph.get_callers("db.py::query_user")
    assert "service.py::get_profile" in callers

    callees = graph.get_callees("api.py::UserController.show")
    assert "service.py::get_profile" in callees

    trace = graph.get_call_trace("service.py::get_profile", max_depth=3)
    assert "api.py::UserController.show" in trace["upstream_callers"]
    assert "db.py::query_user" in trace["downstream_callees"]

    client = TestClient(app)
    resp = client.post(
        "/api/v1/repository/call-graph",
        json={"repository": str(tmp_path), "target": "service.py::get_profile"},
    )
    assert resp.status_code == 200
    assert "api.py::UserController.show" in resp.json()["upstream_callers"]


def test_deliberation_council_uses_codegraph_on_real_repo(tmp_path: Path) -> None:
    (tmp_path / "auth_service.py").write_text(
        "def verify_token(tok: str) -> bool:\n    return tok == 'ok'\n",
        encoding="utf-8",
    )
    (tmp_path / "test_auth.py").write_text(
        "from auth_service import verify_token\n\ndef test_ok():\n    assert verify_token('ok')\n",
        encoding="utf-8",
    )
    task = TaskSpec(
        title="Harden verify_token checks",
        description="Reject whitespace in verify_token inside auth_service",
        repository=str(tmp_path),
    )
    prop = ArchitectAgent().formulate_proposal(task, repo_root=str(tmp_path))
    assert "auth_service.py" in prop.target_files

    res = DeliberationCouncil().deliberate(task, repo_root=str(tmp_path))
    assert res.consensus_reached is True
    assert res.verifier_verdict is not None
    assert res.verifier_verdict.passed is True


def test_durable_queue_priority_lease_recovery_and_worker_pool(tmp_path: Path) -> None:
    store = RunStore(str(tmp_path / "queue.db"))
    qm = TaskQueueManager(store=store)

    low_job = qm.enqueue(
        TaskSpec(
            title="Low priority plan", description="Inspect", repository=str(tmp_path), dry_run=True
        ),
        priority=1,
    )
    high_job = qm.enqueue(
        TaskSpec(
            title="High priority plan",
            description="Inspect",
            repository=str(tmp_path),
            dry_run=True,
        ),
        priority=9,
    )

    # Atomic claim pops highest priority first
    claimed = store.claim_next_job(worker_id="w-alpha", lease_seconds=60)
    assert claimed is not None
    assert claimed.job_id == high_job.job_id
    assert claimed.attempts == 1
    assert store.renew_job_lease(high_job.job_id, "w-alpha", lease_seconds=120) is True
    store.complete_job(high_job.job_id, "completed")

    # Simulate crashed worker with expired lease on a new job
    crashed_job = QueuedJob(
        job_id="job_crashed_1",
        run_id="run_crashed_1",
        task=TaskSpec(
            title="Crashed lease task", description="Recover me", repository=str(tmp_path)
        ),
        status=JobStatus.RUNNING,
        attempts=1,
        max_attempts=2,
        worker_id="dead-worker",
        lease_expires_at=(datetime.now(UTC) - timedelta(seconds=30)).isoformat(),
    )
    store.enqueue_job(crashed_job)
    recovered_count = qm.recover_stale_jobs()
    assert recovered_count == 1
    assert store.get_job("job_crashed_1") is not None
    assert store.get_job("job_crashed_1").status == JobStatus.QUEUED  # type: ignore[union-attr]

    # Worker pool drains both remaining queued jobs cleanly
    stats = WorkerPool(queue_manager=qm, num_workers=2, poll_interval=0.05).drain(timeout=15.0)
    assert stats.processed >= 2
    assert store.get_job(low_job.job_id).status == JobStatus.COMPLETED  # type: ignore[union-attr]
    assert store.queue_stats()["queued"] == 0

    # Dead-letter after exhausting max_attempts
    dlq_job = qm.enqueue(
        TaskSpec(title="Will dead letter", description="Fail", repository=str(tmp_path)),
        max_attempts=1,
    )
    c_dlq = store.claim_next_job("w-fail")
    assert c_dlq is not None and c_dlq.job_id == dlq_job.job_id
    after_fail = store.fail_job(dlq_job.job_id, error="simulated worker crash")
    assert after_fail is not None and after_fail.status == JobStatus.DEAD_LETTER

    # Queue HTTP API roundtrip
    client = TestClient(app)
    enq_api = client.post(
        "/api/v1/queue/enqueue",
        json={
            "task": {
                "title": "API queued inspection",
                "description": "Inspect workspace",
                "repository": str(tmp_path),
                "dry_run": True,
            },
            "priority": 8,
            "source": "api-test",
        },
    )
    assert enq_api.status_code == 202
    assert client.get("/api/v1/queue/stats").status_code == 200
    assert client.get("/api/v1/queue/jobs").json()["stats"]["total"] >= 1
    proc_resp = client.post("/api/v1/queue/process-next", json={"worker_id": "api-w1"})
    assert proc_resp.status_code == 200
    assert proc_resp.json()["processed"] is True


def test_swe_bench_jsonl_and_enriched_distillation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text(
        "def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8"
    )
    (repo / "test_calc.py").write_text(
        "from calc import double\n\ndef test_double():\n    assert double(3) == 6\n",
        encoding="utf-8",
    )
    dataset_file = tmp_path / "swe.jsonl"
    dataset_file.write_text(
        json.dumps(
            {
                "instance_id": "calc__001",
                "repo": "demo/calc",
                "problem_statement": "Ensure double returns 2x",
                "FAIL_TO_PASS": '["test_double"]',
                "PASS_TO_PASS": "[]",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    instances = SWEBenchRunner.load_instances_from_file(dataset_file)
    assert len(instances) == 1
    assert instances[0].fail_to_pass == ("test_double",)

    runner = SWEBenchRunner(output_dir=str(tmp_path / "out"))
    report = runner.run_benchmark(instances, workspace_dir=repo)
    assert report.resolved_instances == 1

    # Enriched distillation includes unified diffs and builds an Ollama Modelfile
    store = RunStore(str(tmp_path / "dist.db"))
    diff = (
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def double(x: int) -> int:\n"
        "-    return x * 2\n"
        "+    return x + x\n"
    )
    op = JournalOperation(
        operation_id=f"op_{uuid.uuid4().hex[:8]}",
        run_id="run_dist_1",
        step_id="implement",
        idempotency_key="k1",
        tool="workspace.patch",
        input_hash="h1",
        inputs={"diff": diff},
        state=OperationState.SUCCEEDED,
    )
    store.create_operation(op)
    task = TaskSpec(
        title="Optimize double", description="Use addition", repository=str(repo), dry_run=True
    )
    run = AgentRun(task, build_default_registry(), ToolPolicy(), run_id="run_dist_1", store=store)
    res = run.execute()
    assert res["status"] == "completed"

    exporter = DatasetExporter(store=store)
    recs = exporter.extract_training_records()
    assert len(recs) == 1
    assert recs[0]["metadata"]["has_patch_diff"] is True
    assert "### Verified Patches:" in recs[0]["messages"][2]["content"]

    modelfile = exporter.generate_ollama_modelfile(base_model="qwen2.5-coder:7b", limit=2)
    assert "FROM qwen2.5-coder:7b" in modelfile
    assert "MESSAGE user" in modelfile

    client = TestClient(app)
    mf_resp = client.get("/api/v1/distillation/modelfile?base_model=llama3.2")
    assert mf_resp.status_code == 200
    assert "FROM llama3.2" in mf_resp.json()["modelfile"]


def test_crash_injection_dag_reconciliation_and_sandbox_routing(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    pre_hash = compute_file_hash(target)
    target.write_text("reconciled crash content\n", encoding="utf-8")
    post_hash = compute_file_hash(target)

    store = RunStore(str(tmp_path / "crash.db"))
    task = TaskSpec(
        title="Recover interrupted operation",
        description="Crash test across DAG checkpoint",
        repository=str(tmp_path),
        dry_run=False,
        auto_approve=True,
    )
    step = PlanStep(
        id="step_write",
        description="Write note",
        tool="workspace.plan",
        inputs={"path": "note.txt", "content": "reconciled crash content\n"},
        status=StepStatus.COMPLETED,
    )
    cp = RunCheckpoint(
        run_id="run_crash_dag",
        task=task,
        plan=[step],
        current_step_index=1,
        status=RunStatus.EXECUTING,
    )
    store.save_checkpoint(cp)
    store.create_operation(
        JournalOperation(
            operation_id="op_crash_1",
            run_id="run_crash_dag",
            step_id="step_write",
            idempotency_key="run_crash_dag:step_write",
            tool="workspace.plan",
            input_hash="ih",
            inputs={"path": "note.txt"},
            precondition_hash=pre_hash,
            postcondition_hash=post_hash,
            state=OperationState.RUNNING,
        )
    )

    runner = AgentRun(
        task,
        build_default_registry(),
        ToolPolicy(),
        run_id="run_crash_dag",
        store=store,
        existing_checkpoint=cp,
    )
    res = runner.execute(auto_approved=True)
    assert res["status"] == RunStatus.COMPLETED.value
    op_after = store.get_operation("op_crash_1")
    assert op_after is not None
    assert op_after.state == OperationState.SUCCEEDED
    assert op_after.recovery_status == "reconciled_from_postcondition"

    # Pluggable sandbox delegation via CommandRunner + PatchApplier roundtrip check
    class _SpySandbox(ExecutionSandbox):
        @property
        def sandbox_type(self) -> str:
            return "spy-container"

        def is_available(self) -> bool:
            return True

        def execute(
            self,
            argv: object,
            cwd: Path,
            timeout: float = 30.0,
            env: dict[str, str] | None = None,
            max_output_bytes: int = 32_000,
        ) -> SandboxResult:
            return SandboxResult(
                exit_code=0,
                timed_out=False,
                stdout="ran in container",
                stderr="",
                truncated=False,
                duration_seconds=0.01,
            )

    cmd_res = CommandRunner(str(tmp_path), sandbox=_SpySandbox()).run("python.tests")
    assert cmd_res.exit_code == 0 and cmd_res.stdout == "ran in container"
    assert Path(sys.executable).exists()
    dry_res = PatchApplier(str(tmp_path), dry_run=True).apply_diff(
        "--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-reconciled crash content\n+updated\n"
    )
    assert dry_res.error is None
    assert "validated" in dry_res.detail
