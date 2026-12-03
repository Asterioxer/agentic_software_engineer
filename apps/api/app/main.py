from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .change_analysis import analyze_diff
from .codegraph import CodeGraph
from .critic import review_diff, review_workspace
from .deliberation import DeliberationCouncil
from .distillation import DatasetExporter
from .domain import QueuedJob, RunCheckpoint, RunStatus, TaskSpec
from .evaluation import IndependentEvaluator, SWEBenchRunner
from .integrations import (
    OpenBotClient,
    build_openbot_manifest,
    format_github_pr_comment,
    notify_openbot_callback,
    parse_github_event,
    parse_openbot_event,
    verify_github_signature,
    verify_openbot_signature,
)
from .llm import build_advisor
from .policy import ToolPolicy
from .providers import DeterministicProvider, PlanRequest
from .queue import TaskQueueManager
from .runner import AgentRun, resume_run
from .security import SecurityHeadersMiddleware, allowed_origins
from .store import get_default_store
from .telemetry import RunEvent, get_event_bus
from .tools import build_default_registry

logger = logging.getLogger("agentic_software_engineer")

app = FastAPI(
    title="Agentic Software Engineer",
    version="0.6.0",
    description="A guarded, auditable agentic software-engineering control plane.",
)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins(),
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    if isinstance(exc, HTTPException):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    logger.exception(
        "Unhandled server exception on %s %s: %s", request.method, request.url.path, exc
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "An internal server error occurred while processing the request."},
    )


_registry = build_default_registry()
_policy = ToolPolicy()
_store = get_default_store()
_queue = TaskQueueManager(store=_store, registry=_registry, policy=_policy)
_BACKGROUND_THREADS: set[threading.Thread] = set()


def _launch_background(fn: Callable[[], None]) -> None:
    def _runner() -> None:
        try:
            fn()
        finally:
            _BACKGROUND_THREADS.discard(threading.current_thread())

    thread = threading.Thread(target=_runner, daemon=True)
    _BACKGROUND_THREADS.add(thread)
    thread.start()


def _launch_async_run(task: TaskSpec) -> str:
    run_id = uuid.uuid4().hex[:12]
    initial_cp = RunCheckpoint(
        run_id=run_id,
        task=task,
        status=RunStatus.INTAKE,
        max_retries=task.max_retries,
    )
    _store.save_checkpoint(initial_cp)

    def _run_background() -> None:
        res = AgentRun(
            task,
            _registry,
            _policy,
            run_id=run_id,
            store=_store,
            existing_checkpoint=initial_cp,
        ).execute()
        _emit_openbot_result_callback(task, res)

    _launch_background(_run_background)
    return run_id


def _emit_openbot_result_callback(task: TaskSpec, result: dict[str, Any]) -> None:
    cb = task.callback_url or os.getenv("OPENBOT_CALLBACK_URL")
    if not cb:
        return
    status = str(result.get("status", "unknown"))
    notify_openbot_callback(
        callback_url=cb,
        event_type=f"run.{status}",
        payload={
            "run_id": result.get("run_id"),
            "status": status,
            "task_title": task.title,
            "session_id": task.external_session_id,
            "approval_request": result.get("approval_request"),
            "failure_diagnosis": result.get("failure_diagnosis"),
        },
    )


class RunRequest(BaseModel):
    task: TaskSpec


class ResumeRequest(BaseModel):
    approved: bool = Field(default=False)
    plan_fingerprint: str | None = Field(default=None)


class CancelRequest(BaseModel):
    reason: str = Field(default="Operator requested cancellation", max_length=200)


class DiffRequest(BaseModel):
    diff: str


class AdvisoryRequest(BaseModel):
    task: str
    repository_context: str = ""


class CriticDiffRequest(BaseModel):
    diff: str = Field(min_length=1, max_length=200_000)


class CriticWorkspaceRequest(BaseModel):
    repository: str = Field(min_length=1, max_length=500)
    files: list[str] = Field(default_factory=list, max_length=50)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "agentic-software-engineer-api", "version": "0.6.0"}


@app.post("/api/v1/runs")
def create_run(request: RunRequest) -> dict[str, object]:
    return AgentRun(request.task, _registry, _policy, store=_store).execute()


@app.post("/api/v1/runs/async")
async def create_run_async(request: RunRequest) -> JSONResponse:
    run_id = _launch_async_run(request.task)
    return JSONResponse(
        status_code=202, content={"run_id": run_id, "status": RunStatus.INTAKE.value}
    )


@app.post("/api/v1/solve")
def solve_task(request: RunRequest) -> dict[str, object]:
    solve_spec = request.task.model_copy(update={"mode": "solve", "run_tests": True})
    return AgentRun(solve_spec, _registry, _policy, store=_store).execute()


@app.get("/api/v1/runs")
def list_runs(limit: int = 50) -> list[dict[str, Any]]:
    return _store.list_runs(limit=limit)


@app.get("/api/v1/runs/{run_id}")
def get_run(run_id: str) -> dict[str, Any]:
    checkpoint = _store.get_checkpoint(run_id)
    if not checkpoint:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")
    data = checkpoint.model_dump()
    data["operations"] = [op.model_dump() for op in _store.list_operations_for_run(run_id)]
    return data


@app.get("/api/v1/runs/{run_id}/stream")
async def stream_run_events(run_id: str) -> StreamingResponse:
    checkpoint = _store.get_checkpoint(run_id)
    if not checkpoint:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")

    bus = get_event_bus()

    async def event_generator() -> AsyncGenerator[str, None]:
        # 1. Replay past events
        for ev in bus.get_history(run_id):
            yield ev.to_sse()

        # 2. If already in terminal status, complete stream
        terminal_statuses = (
            RunStatus.COMPLETED.value,
            RunStatus.FAILED.value,
            RunStatus.AWAITING_APPROVAL.value,
            RunStatus.RECONCILIATION_REQUIRED.value,
        )
        if checkpoint.status.value in terminal_statuses:
            return

        # 3. Stream live events
        queue: asyncio.Queue[RunEvent | None] = asyncio.Queue(maxsize=100)
        bus.register_queue(run_id, queue)
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=10.0)
                    if event is None:
                        break
                    yield event.to_sse()
                    if event.payload.get("status") in terminal_statuses:
                        break
                except TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            bus.unregister_queue(run_id, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.websocket("/api/v1/ws/runs/{run_id}")
async def websocket_run_endpoint(websocket: WebSocket, run_id: str) -> None:
    checkpoint = _store.get_checkpoint(run_id)
    if not checkpoint:
        await websocket.close(code=4004, reason=f"Run '{run_id}' not found.")
        return

    await websocket.accept()
    bus = get_event_bus()

    # 1. Replay historical events
    for ev in bus.get_history(run_id):
        await websocket.send_text(ev.to_json())

    # 2. Live subscription queue
    queue: asyncio.Queue[RunEvent | None] = asyncio.Queue(maxsize=200)
    bus.register_queue(run_id, queue)

    async def sender() -> None:
        try:
            while True:
                ev = await queue.get()
                if ev is None:
                    await websocket.send_json({"event_type": "stream_closed", "run_id": run_id})
                    break
                await websocket.send_text(ev.to_json())
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass

    sender_task = asyncio.create_task(sender())

    try:
        while True:
            data = await websocket.receive_json()
            action = data.get("action")
            if action == "ping":
                await websocket.send_json({"event_type": "pong", "timestamp": time.time()})
            elif action == "approve":
                try:
                    res = await asyncio.to_thread(
                        resume_run,
                        run_id=run_id,
                        approved=True,
                        registry=_registry,
                        policy=_policy,
                        store=_store,
                        expected_fingerprint=data.get("plan_fingerprint"),
                    )
                    cp_after = _store.get_checkpoint(run_id)
                    if cp_after:
                        await asyncio.to_thread(_emit_openbot_result_callback, cp_after.task, res)
                    await websocket.send_json(
                        {
                            "event_type": "action_result",
                            "action": "approve",
                            "status": res.get("status"),
                        }
                    )
                except ValueError as exc:
                    await websocket.send_json(
                        {
                            "event_type": "action_result",
                            "action": "approve",
                            "status": "rejected",
                            "error": str(exc),
                        }
                    )
            elif action == "cancel":
                checkpoint = _store.cancel_run(run_id, reason="Cancelled via WebSocket")
                bus.publish(
                    run_id=run_id,
                    event_type="status:failed",
                    payload={"status": "failed", "message": "Cancelled via WebSocket"},
                )
                await websocket.send_json(
                    {"event_type": "action_result", "action": "cancel", "status": "cancelled"}
                )
                break
            elif action == "steer":
                guidance = str(data.get("guidance", "")).strip()
                if guidance:
                    current_cp = _store.get_checkpoint(run_id)
                    if current_cp:
                        current_cp.operator_guidance.append(guidance)
                        _store.save_checkpoint(current_cp)
                    bus.publish(
                        run_id=run_id,
                        event_type="operator:guidance",
                        payload={"guidance": guidance, "timestamp": time.time()},
                    )
                    await websocket.send_json(
                        {
                            "event_type": "action_result",
                            "action": "steer",
                            "status": "guidance_recorded",
                            "guidance": guidance,
                        }
                    )
    except WebSocketDisconnect:
        pass
    finally:
        sender_task.cancel()
        bus.unregister_queue(run_id, queue)


@app.post("/api/v1/runs/{run_id}/resume")
def resume(run_id: str, request: ResumeRequest) -> dict[str, object]:
    try:
        res = resume_run(
            run_id=run_id,
            approved=request.approved,
            registry=_registry,
            policy=_policy,
            store=_store,
            expected_fingerprint=request.plan_fingerprint,
        )
        cp_after = _store.get_checkpoint(run_id)
        if cp_after:
            _emit_openbot_result_callback(cp_after.task, res)
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/v1/runs/{run_id}/cancel")
def cancel_run_endpoint(run_id: str, request: CancelRequest | None = None) -> dict[str, Any]:
    reason = request.reason if request else "Operator requested cancellation"
    checkpoint = _store.cancel_run(run_id, reason=reason)
    if not checkpoint:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")
    bus = get_event_bus()
    bus.publish(
        run_id=run_id,
        event_type="status:failed",
        payload={"status": "failed", "message": f"Cancelled: {reason}"},
    )
    return {"run_id": run_id, "status": "failed", "cancelled": True, "reason": reason}


@app.post("/api/v1/analyze-diff")
def analyze(request: DiffRequest) -> dict[str, object]:
    result = analyze_diff(request.diff)
    return {
        "risk": result.risk,
        "total_additions": result.total_additions,
        "total_deletions": result.total_deletions,
        "files": [item.__dict__ for item in result.files],
    }


@app.post("/api/v1/critic/review-diff")
def critic_review_diff(request: CriticDiffRequest) -> dict[str, Any]:
    review = review_diff(request.diff)
    return review.to_dict()


@app.post("/api/v1/critic/review-workspace")
def critic_review_workspace(request: CriticWorkspaceRequest) -> dict[str, Any]:
    review = review_workspace(request.repository, request.files)
    return review.to_dict()


@app.post("/api/v1/advisory")
def advisory(request: AdvisoryRequest) -> dict[str, str]:
    provider, name = build_advisor()
    try:
        text = provider.plan(PlanRequest(request.task, request.repository_context))
        return {"provider": name, "advisory": text}
    except Exception:  # noqa: BLE001
        fallback = DeterministicProvider()
        return {
            "provider": "deterministic",
            "advisory": fallback.plan(PlanRequest(request.task, request.repository_context)),
        }


@app.post("/api/v1/evaluations/run")
def run_evaluations() -> dict[str, Any]:
    evaluator = IndependentEvaluator()
    report = evaluator.run_all()
    result: dict[str, Any] = asdict(report)
    return result


@app.get("/api/v1/evaluations/latest")
def get_latest_evaluation() -> dict[str, Any]:
    report_file = Path("evaluation_reports/evaluation_report.json")
    if not report_file.exists():
        raise HTTPException(status_code=404, detail="No evaluation report generated yet.")
    data: dict[str, Any] = json.loads(report_file.read_text(encoding="utf-8"))
    return data


@app.post("/api/v1/deliberate")
def deliberate(request: RunRequest) -> dict[str, Any]:
    council = DeliberationCouncil()
    res = council.deliberate(request.task, repo_root=request.task.repository)
    target_files = list(res.architect_proposal.target_files)
    steps_out: list[dict[str, Any]] = []
    for raw_step in res.architect_proposal.proposed_steps:
        step_dict = dict(raw_step)
        if "expected_files" not in step_dict:
            step_target = step_dict.get("target")
            step_dict["expected_files"] = [str(step_target)] if step_target else []
        steps_out.append(step_dict)

    findings_out = [
        {
            "rule_id": f.rule_id,
            "severity": f.severity,
            "description": f.description,
        }
        for f in res.critic_verdict.findings
    ]
    return {
        "task_title": res.task_title,
        "consensus_reached": res.consensus_reached,
        "iterations_used": res.iterations_used,
        "rounds_taken": res.iterations_used,
        "summary": res.summary,
        "critic_summary": res.critic_verdict.critique_notes,
        "architect_notes": res.architect_proposal.architecture_notes,
        "target_files": target_files,
        "steps": steps_out,
        "risk_score": res.critic_verdict.risk_score,
        "critic_risk_score": res.critic_verdict.risk_score,
        "critic_approved": res.critic_verdict.approved,
        "critic_findings": findings_out,
    }


@app.get("/api/v1/evaluations/swe-bench/latest")
def get_latest_swe_bench() -> dict[str, Any]:
    report_file = Path("evaluation_reports/swe_bench_report.json")
    if not report_file.exists():
        raise HTTPException(status_code=404, detail="No SWE-bench evaluation report generated yet.")
    data: dict[str, Any] = json.loads(report_file.read_text(encoding="utf-8"))
    return data


@app.post("/api/v1/integrations/github/webhook")
async def github_webhook(request: Request) -> dict[str, Any]:
    secret = os.getenv("GITHUB_WEBHOOK_SECRET", "")
    sig_header = request.headers.get("X-Hub-Signature-256")
    body_bytes = await request.body()

    if secret and not verify_github_signature(body_bytes, sig_header, secret):
        raise HTTPException(status_code=401, detail="Invalid GitHub webhook signature.")

    event_type = request.headers.get("X-GitHub-Event", "issues")
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.") from exc

    task = parse_github_event(event_type, payload)
    if not task:
        return {"status": "ignored", "event": event_type, "reason": "No actionable trigger"}

    run = AgentRun(task, _registry, _policy, store=_store)
    result = run.execute()
    comment = format_github_pr_comment(result)

    return {
        "status": "processed",
        "event": event_type,
        "run_id": run.run_id,
        "run_status": result.get("status"),
        "github_comment": comment,
    }


@app.post("/api/v1/distillation/export")
def export_dataset(limit: int = 1000) -> dict[str, Any]:
    exporter = DatasetExporter(_store)
    records = exporter.extract_training_records(limit=limit)
    return {"total_records": len(records), "records": records}


@app.get("/api/v1/distillation/modelfile")
def export_ollama_modelfile(base_model: str = "qwen2.5-coder:7b", limit: int = 5) -> dict[str, Any]:
    exporter = DatasetExporter(_store)
    content = exporter.generate_ollama_modelfile(base_model=base_model, limit=limit)
    return {"base_model": base_model, "limit": limit, "modelfile": content}


class EnqueueRequest(BaseModel):
    task: TaskSpec
    priority: int = Field(default=5, ge=0, le=10)
    source: str = Field(default="api", max_length=64)
    callback_url: str | None = Field(default=None, max_length=1000)
    max_attempts: int = Field(default=3, ge=1, le=20)


class ProcessNextRequest(BaseModel):
    worker_id: str = Field(default="worker-api", max_length=64)
    lease_seconds: int = Field(default=120, ge=5, le=3600)


@app.post("/api/v1/queue/enqueue")
def enqueue_job_endpoint(request: EnqueueRequest) -> JSONResponse:
    job: QueuedJob = _queue.enqueue(
        task=request.task,
        priority=request.priority,
        source=request.source,
        callback_url=request.callback_url,
        max_attempts=request.max_attempts,
    )
    return JSONResponse(status_code=202, content=job.model_dump())


@app.get("/api/v1/queue/jobs")
def list_queued_jobs(status: str | None = None, limit: int = 50) -> dict[str, Any]:
    jobs = _store.list_jobs(status=status, limit=limit)
    return {
        "stats": _store.queue_stats(),
        "jobs": [j.model_dump() for j in jobs],
    }


@app.get("/api/v1/queue/stats")
def queue_stats_endpoint() -> dict[str, int]:
    return _store.queue_stats()


@app.post("/api/v1/queue/process-next")
def process_next_job_endpoint(request: ProcessNextRequest | None = None) -> dict[str, Any]:
    req = request or ProcessNextRequest()
    processed = _queue.process_next(worker_id=req.worker_id, lease_seconds=req.lease_seconds)
    if not processed:
        return {"processed": False, "detail": "No eligible queued jobs available."}
    job, res = processed
    return {"processed": True, "job": job.model_dump(), "run_status": res.get("status")}


@app.get("/api/v1/integrations/openbot/manifest")
@app.get("/.well-known/agent.json")
def openbot_manifest(request: Request) -> dict[str, Any]:
    base_url = str(request.base_url).rstrip("/")
    return build_openbot_manifest(base_url=base_url)


@app.post("/api/v1/integrations/openbot/webhook")
async def openbot_webhook(request: Request) -> JSONResponse:
    secret = os.getenv("OPENBOT_WEBHOOK_SECRET", "")
    sig_header = request.headers.get("X-OpenBot-Signature")
    ts_header = request.headers.get("X-OpenBot-Timestamp")
    body_bytes = await request.body()

    if secret and not verify_openbot_signature(
        body_bytes, sig_header, secret, timestamp_header=ts_header
    ):
        raise HTTPException(status_code=401, detail="Invalid OpenBot webhook signature.")

    event_type = request.headers.get("X-OpenBot-Event", "routine.triggered")
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.") from exc

    directive = parse_openbot_event(event_type, payload)
    if directive.action == "ping":
        return JSONResponse(
            status_code=200,
            content={"status": "pong", "agent": "agentic-software-engineer", "event": event_type},
        )
    if directive.action == "ignore":
        return JSONResponse(
            status_code=200,
            content={"status": "ignored", "event": event_type, "reason": directive.reason},
        )
    if directive.action in ("approve", "reject"):
        if not directive.run_id:
            raise HTTPException(
                status_code=400, detail="run_id is required for approval decisions."
            )
        try:
            res = resume_run(
                run_id=directive.run_id,
                approved=(directive.action == "approve"),
                registry=_registry,
                policy=_policy,
                store=_store,
                expected_fingerprint=directive.plan_fingerprint,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if directive.callback_url:
            cp = _store.get_checkpoint(directive.run_id)
            if cp:
                _emit_openbot_result_callback(
                    cp.task.model_copy(update={"callback_url": directive.callback_url}),
                    res,
                )
        return JSONResponse(
            status_code=200,
            content={
                "status": "processed",
                "action": directive.action,
                "run_id": directive.run_id,
                "run_status": res.get("status"),
            },
        )
    if directive.action == "cancel":
        if not directive.run_id:
            raise HTTPException(status_code=400, detail="run_id is required for cancel.")
        _store.cancel_run(directive.run_id, reason=directive.reason or "Cancelled by OpenBot")
        get_event_bus().publish(
            run_id=directive.run_id,
            event_type="status:failed",
            payload={"status": "failed", "message": "Cancelled via OpenBot webhook"},
        )
        return JSONResponse(
            status_code=200,
            content={"status": "cancelled", "run_id": directive.run_id},
        )
    if directive.action == "steer":
        if not directive.run_id or not directive.guidance:
            raise HTTPException(
                status_code=400, detail="run_id and guidance are required for steer."
            )
        cp = _store.get_checkpoint(directive.run_id)
        if not cp:
            raise HTTPException(status_code=404, detail=f"Run '{directive.run_id}' not found.")
        cp.operator_guidance.append(directive.guidance)
        _store.save_checkpoint(cp)
        get_event_bus().publish(
            run_id=directive.run_id,
            event_type="operator:guidance",
            payload={"guidance": directive.guidance, "source": "openbot", "timestamp": time.time()},
        )
        return JSONResponse(
            status_code=200,
            content={
                "status": "guidance_recorded",
                "run_id": directive.run_id,
                "guidance": directive.guidance,
            },
        )

    task_spec = directive.task
    if task_spec is None:
        raise HTTPException(status_code=400, detail="Missing task specification.")

    if directive.enqueue:
        job = _queue.enqueue(
            task=task_spec,
            source="openbot",
            callback_url=directive.callback_url,
        )
        return JSONResponse(
            status_code=202,
            content={
                "status": "queued",
                "job_id": job.job_id,
                "run_id": job.run_id,
                "event": event_type,
                "ws_path": f"/api/v1/ws/runs/{job.run_id}",
                "sse_path": f"/api/v1/runs/{job.run_id}/stream",
            },
        )

    if directive.async_mode:
        run_id = _launch_async_run(task_spec)
        return JSONResponse(
            status_code=202,
            content={
                "status": "accepted",
                "run_id": run_id,
                "event": event_type,
                "ws_path": f"/api/v1/ws/runs/{run_id}",
                "sse_path": f"/api/v1/runs/{run_id}/stream",
            },
        )

    res = AgentRun(task_spec, _registry, _policy, store=_store).execute()
    _emit_openbot_result_callback(task_spec, res)
    return JSONResponse(
        status_code=200,
        content={
            "status": "processed",
            "event": event_type,
            "run_id": res.get("run_id"),
            "run_status": res.get("status"),
            "pr_comment": format_github_pr_comment(res),
        },
    )


class OpenBotRegisterRequest(BaseModel):
    openbot_api_url: str | None = None
    openbot_api_key: str | None = None
    name: str = "Agentic Software Engineer"
    callback_url: str
    events: list[str] = Field(
        default_factory=lambda: ["routine.triggered", "chat.command", "ci.failed"]
    )


@app.post("/api/v1/integrations/openbot/register")
def register_with_openbot(request: OpenBotRegisterRequest) -> dict[str, Any]:
    client = OpenBotClient(
        base_url=request.openbot_api_url,
        api_key=request.openbot_api_key,
    )
    if not client.configured:
        raise HTTPException(
            status_code=400,
            detail="OpenBot API URL and API key are required (pass in request or set OPENBOT_API_URL / OPENBOT_API_KEY).",
        )
    try:
        res = client.register_webhook_routine(
            name=request.name,
            callback_url=request.callback_url,
            events=request.events,
        )
        return {"registered": True, "response": res}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"OpenBot registration failed: {exc}") from exc


class SWEBenchRunRequest(BaseModel):
    dataset_path: str
    workspace_dir: str
    limit: int = Field(default=5, ge=1, le=100)
    auto_approve: bool = True
    model_provider: str | None = None
    model_name: str | None = None
    isolate_worktree: bool = True


@app.post("/api/v1/evaluations/swe-bench/run")
def run_swe_bench_endpoint(request: SWEBenchRunRequest) -> dict[str, Any]:
    ds_path = Path(request.dataset_path).resolve()
    ws_path = Path(request.workspace_dir).resolve()
    if not ds_path.is_file():
        raise HTTPException(status_code=400, detail="SWE-bench dataset file does not exist.")
    if not ws_path.is_dir():
        raise HTTPException(status_code=400, detail="Target workspace directory does not exist.")

    instances = SWEBenchRunner.load_instances_from_file(ds_path)[: request.limit]
    runner = SWEBenchRunner()
    report = runner.run_benchmark(
        instances=instances,
        workspace_dir=ws_path,
        auto_approve=request.auto_approve,
        model_provider=request.model_provider,
        model_name=request.model_name,
        isolate_worktree=request.isolate_worktree,
    )
    return report.to_dict()


class BlastRadiusRequest(BaseModel):
    repository: str
    target_file: str


class CallGraphRequest(BaseModel):
    repository: str
    target: str
    max_depth: int = Field(default=3, ge=1, le=8)


@app.post("/api/v1/repository/call-graph")
def calculate_call_graph(request: CallGraphRequest) -> dict[str, Any]:
    repo_path = Path(request.repository).resolve()
    if not repo_path.is_dir():
        raise HTTPException(status_code=400, detail="Repository path does not exist.")
    graph = CodeGraph(repo_path).build()
    trace = graph.get_call_trace(request.target, max_depth=request.max_depth)
    return {
        **trace,
        "call_edges": graph.summary().get("call_edges", 0),
    }


@app.post("/api/v1/repository/blast-radius")
def calculate_blast_radius(request: BlastRadiusRequest) -> dict[str, Any]:
    repo_path = Path(request.repository).resolve()
    if not repo_path.is_dir():
        raise HTTPException(status_code=400, detail="Repository path does not exist.")
    graph = CodeGraph(repo_path)
    radius = graph.get_blast_radius(request.target_file)
    return {
        "target_file": radius.target_file,
        "direct_dependents": radius.direct_dependents,
        "transitive_dependents": radius.transitive_dependents,
        "affected_tests": radius.affected_tests,
        "impact_level": radius.impact_level,
        "total_impacted_files": radius.total_impacted_files,
    }
