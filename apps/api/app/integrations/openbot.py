from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Literal

from ..domain import TaskSpec

logger = logging.getLogger("agent.integrations.openbot")


@dataclass(frozen=True)
class OpenBotDirective:
    """Normalized command or task extracted from an OpenBot webhook routine event."""

    action: Literal["execute", "approve", "reject", "steer", "cancel", "ping", "ignore"]
    event_type: str
    task: TaskSpec | None = None
    run_id: str | None = None
    plan_fingerprint: str | None = None
    guidance: str | None = None
    callback_url: str | None = None
    session_id: str | None = None
    routine_id: str | None = None
    async_mode: bool = True
    enqueue: bool = False
    reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _compute_hmac_hex(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def sign_openbot_payload(
    payload_bytes: bytes,
    secret: str,
    timestamp: str | None = None,
) -> dict[str, str]:
    """Produce OpenBot HMAC-SHA256 webhook headers for outbound event notifications."""
    ts = timestamp or str(int(time.time()))
    signed_bytes = f"{ts}.".encode() + payload_bytes
    sig_hex = _compute_hmac_hex(secret, signed_bytes)
    return {
        "X-OpenBot-Timestamp": ts,
        "X-OpenBot-Signature": f"sha256={sig_hex}",
    }


def verify_openbot_signature(
    payload_bytes: bytes,
    signature_header: str | None,
    secret: str,
    timestamp_header: str | None = None,
    max_skew_seconds: int = 300,
) -> bool:
    """Verify OpenBot webhook signature with optional timestamp replay-window guard."""
    if not secret:
        return True
    if not signature_header:
        return False

    if timestamp_header:
        try:
            ts_val = float(timestamp_header)
        except ValueError:
            return False
        if abs(time.time() - ts_val) > max_skew_seconds:
            return False

    clean_sig = signature_header.strip()
    if clean_sig.lower().startswith("sha256="):
        provided_hex = clean_sig[7:].strip()
    else:
        return False

    raw_digest = _compute_hmac_hex(secret, payload_bytes)
    if hmac.compare_digest(raw_digest, provided_hex):
        return True

    if timestamp_header:
        ts_digest = _compute_hmac_hex(secret, f"{timestamp_header}.".encode() + payload_bytes)
        if hmac.compare_digest(ts_digest, provided_hex):
            return True

    return False


def parse_openbot_event(event_type: str, payload: dict[str, Any]) -> OpenBotDirective:
    """Translate an inbound OpenBot routine, chat, CI, or approval webhook into a directive."""
    ev = event_type.strip().lower()
    session_id = str(payload.get("session_id") or payload.get("channel_id") or "") or None
    routine_id = str(payload.get("routine_id") or "") or None
    callback_url = str(payload.get("callback_url") or "") or None

    if ev == "ping":
        return OpenBotDirective(
            action="ping",
            event_type=event_type,
            session_id=session_id,
            routine_id=routine_id,
        )

    if ev in ("approval.decision", "run.decision"):
        run_id = str(payload.get("run_id") or "").strip() or None
        decision = str(
            payload.get("decision") or ("approve" if payload.get("approved") else "reject")
        )
        dec_lower = decision.lower()
        action: Literal["approve", "reject", "cancel"] = (
            "approve"
            if dec_lower in ("approve", "approved", "true")
            else "cancel"
            if dec_lower == "cancel"
            else "reject"
        )
        return OpenBotDirective(
            action=action,
            event_type=event_type,
            run_id=run_id,
            plan_fingerprint=str(payload.get("plan_fingerprint") or "") or None,
            reason=str(payload.get("reason") or "") or None,
            callback_url=callback_url,
            session_id=session_id,
            routine_id=routine_id,
        )

    if ev in ("operator.steer", "chat.steer"):
        return OpenBotDirective(
            action="steer",
            event_type=event_type,
            run_id=str(payload.get("run_id") or "").strip() or None,
            guidance=str(payload.get("guidance") or payload.get("message") or "").strip() or None,
            callback_url=callback_url,
            session_id=session_id,
            routine_id=routine_id,
        )

    if ev in (
        "routine.triggered",
        "task.assigned",
        "chat.command",
        "ci.failed",
        "issue.opened",
    ):
        raw_task = payload.get("task")
        task_obj: dict[str, Any] = raw_task if isinstance(raw_task, dict) else {}
        title = str(
            task_obj.get("title")
            or payload.get("title")
            or payload.get("summary")
            or f"OpenBot Task ({ev})"
        ).strip()
        if len(title) < 3:
            title = f"OpenBot: {title}"

        description = str(
            task_obj.get("description")
            or payload.get("description")
            or payload.get("prompt")
            or payload.get("message")
            or payload.get("command")
            or title
        ).strip()

        repo_raw = (
            task_obj.get("repository") or payload.get("repository") or payload.get("workspace")
        )
        repo_path = str(repo_raw).strip() if repo_raw else None

        raw_targets = task_obj.get("target_files") or payload.get("target_files") or []
        target_files = [str(f) for f in raw_targets if isinstance(f, str)]
        raw_constraints = task_obj.get("constraints") or payload.get("constraints") or []
        constraints = [str(c) for c in raw_constraints if isinstance(c, str)]

        explicit_mode = task_obj.get("mode") or payload.get("mode")
        mode: Literal["auto", "plan", "solve"] = (
            explicit_mode
            if explicit_mode in ("auto", "plan", "solve")
            else ("solve" if repo_path else "auto")
        )
        dry_run = bool(
            task_obj["dry_run"]
            if "dry_run" in task_obj
            else payload.get("dry_run", repo_path is None)
        )
        auto_approve = bool(task_obj.get("auto_approve", payload.get("auto_approve", False)))
        use_worktree = bool(
            task_obj.get("use_worktree", payload.get("use_worktree", bool(repo_path)))
        )

        spec = TaskSpec(
            title=title[:200],
            description=description[:10_000],
            repository=repo_path,
            constraints=constraints[:30],
            dry_run=dry_run,
            auto_approve=auto_approve,
            mode=mode,
            target_files=target_files[:50],
            model_provider=task_obj.get("model_provider") or payload.get("model_provider"),
            model_name=task_obj.get("model_name") or payload.get("model_name"),
            use_worktree=use_worktree,
            run_tests=bool(task_obj.get("run_tests", payload.get("run_tests", mode == "solve"))),
            callback_url=callback_url,
            external_source="openbot",
            external_session_id=session_id,
        )
        return OpenBotDirective(
            action="execute",
            event_type=event_type,
            task=spec,
            callback_url=callback_url,
            session_id=session_id,
            routine_id=routine_id,
            async_mode=bool(payload.get("async", True)),
            enqueue=bool(payload.get("enqueue", False)),
            metadata={
                k: v
                for k, v in payload.items()
                if k in ("actor", "channel", "thread_id", "branch", "issue_number")
            },
        )

    return OpenBotDirective(
        action="ignore",
        event_type=event_type,
        reason=f"Unsupported OpenBot event type '{event_type}'.",
    )


def notify_openbot_callback(
    callback_url: str,
    event_type: str,
    payload: dict[str, Any],
    secret: str | None = None,
    timeout_seconds: float = 10.0,
) -> bool:
    """Emit a signed JSON webhook notification to an OpenBot callback URL."""
    parsed = urllib.parse.urlparse(callback_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        logger.warning("Refusing invalid OpenBot callback URL scheme: %s", callback_url)
        return False

    body = json.dumps({"event_type": event_type, "payload": payload}).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-OpenBot-Event": event_type,
    }
    signing_secret = secret if secret is not None else os.getenv("OPENBOT_WEBHOOK_SECRET", "")
    if signing_secret:
        headers.update(sign_openbot_payload(body, signing_secret))

    req = urllib.request.Request(callback_url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            return 200 <= int(resp.status) < 300
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.warning("OpenBot callback notification to %s failed: %s", callback_url, exc)
        return False


def build_openbot_manifest(base_url: str = "http://localhost:8000") -> dict[str, Any]:
    """Return OpenBot / ACP capability descriptor and webhook routine template."""
    clean_base = base_url.rstrip("/")
    return {
        "schema_version": "1.0",
        "agent_id": "agentic-software-engineer",
        "name": "Agentic Software Engineer",
        "description": (
            "Guarded autonomous software engineering agent supporting diagnosis, multi-file "
            "patch synthesis, Security Critic gating, worktree isolation, and live steering."
        ),
        "protocol": "openbot-acp-v1",
        "capabilities": [
            "autonomous_solve",
            "worktree_isolation",
            "security_critic",
            "call_graph_analysis",
            "council_deliberation",
            "durable_task_queue",
            "websocket_steering",
            "sse_telemetry",
            "distillation_export",
        ],
        "endpoints": {
            "webhook": f"{clean_base}/api/v1/integrations/openbot/webhook",
            "manifest": f"{clean_base}/api/v1/integrations/openbot/manifest",
            "run_async": f"{clean_base}/api/v1/runs/async",
            "solve": f"{clean_base}/api/v1/solve",
            "enqueue": f"{clean_base}/api/v1/queue/enqueue",
            "resume": f"{clean_base}/api/v1/runs/{{run_id}}/resume",
            "sse_stream": f"{clean_base}/api/v1/runs/{{run_id}}/stream",
            "ws_stream": clean_base.replace("http", "ws", 1) + "/api/v1/ws/runs/{run_id}",
            "openapi": f"{clean_base}/openapi.json",
        },
        "auth": {
            "webhook_headers": [
                "X-OpenBot-Event",
                "X-OpenBot-Timestamp",
                "X-OpenBot-Signature",
            ],
            "signature_algorithm": "hmac-sha256",
            "env_secret": "OPENBOT_WEBHOOK_SECRET",
        },
        "supported_events": [
            "routine.triggered",
            "task.assigned",
            "chat.command",
            "ci.failed",
            "issue.opened",
            "approval.decision",
            "operator.steer",
            "ping",
        ],
        "openbot_routine_template": {
            "name": "Autonomous Repo Fixer",
            "trigger": "webhook",
            "target_url": f"{clean_base}/api/v1/integrations/openbot/webhook",
            "headers": {"X-OpenBot-Event": "routine.triggered"},
            "sample_payload": {
                "title": "Fix failing billing tests",
                "description": "Investigate failing tests and generate verified patch",
                "repository": "/workspace/repo",
                "mode": "solve",
                "use_worktree": True,
                "async": True,
                "callback_url": "http://localhost:3000/api/webhooks/agentic-callback",
            },
        },
    }


class OpenBotClient:
    """Outbound REST connector to register webhook routines or message a connected OpenBot host."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.base_url = (base_url or os.getenv("OPENBOT_API_URL") or "").rstrip("/")
        self.api_key = api_key or os.getenv("OPENBOT_API_KEY") or ""
        self.timeout_seconds = timeout_seconds

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.configured:
            raise RuntimeError("OpenBot client requires OPENBOT_API_URL and OPENBOT_API_KEY.")
        url = f"{self.base_url}/{path.lstrip('/')}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            raw = resp.read().decode("utf-8")
            result: dict[str, Any] = json.loads(raw) if raw else {"status": int(resp.status)}
            return result

    def register_webhook_routine(
        self,
        name: str,
        callback_url: str,
        events: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._post_json(
            "/api/routines/webhook",
            {
                "name": name,
                "callback_url": callback_url,
                "events": events or ["routine.triggered", "chat.command", "ci.failed"],
            },
        )

    def send_channel_update(
        self,
        channel_id: str,
        message: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._post_json(
            "/api/messages",
            {
                "channel_id": channel_id,
                "content": message,
                "metadata": metadata or {},
            },
        )
