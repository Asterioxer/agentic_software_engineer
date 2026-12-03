from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

from app.integrations.openbot import (
    OpenBotClient,
    build_openbot_manifest,
    notify_openbot_callback,
    parse_openbot_event,
    sign_openbot_payload,
    verify_openbot_signature,
)
from app.main import app


def test_openbot_hmac_signature_and_replay_window() -> None:
    secret = "openbot-test-secret-999"
    body = b'{"title": "Fix login bug"}'
    now_ts = str(int(time.time()))
    headers = sign_openbot_payload(body, secret, timestamp=now_ts)

    assert verify_openbot_signature(
        body,
        headers["X-OpenBot-Signature"],
        secret,
        timestamp_header=headers["X-OpenBot-Timestamp"],
    )
    assert not verify_openbot_signature(
        body, "sha256=deadbeef", secret, timestamp_header=headers["X-OpenBot-Timestamp"]
    )
    # Expired timestamp (> 300s skew) must be rejected
    stale_ts = str(int(time.time()) - 900)
    stale_headers = sign_openbot_payload(body, secret, timestamp=stale_ts)
    assert not verify_openbot_signature(
        body,
        stale_headers["X-OpenBot-Signature"],
        secret,
        timestamp_header=stale_headers["X-OpenBot-Timestamp"],
    )


def test_openbot_event_parsing_variants(tmp_path: Path) -> None:
    routine = parse_openbot_event(
        "routine.triggered",
        {
            "title": "Fix unit test failure",
            "prompt": "Repair zero division in pricing.py",
            "repository": str(tmp_path),
            "routine_id": "rt_123",
            "session_id": "ch_abc",
            "callback_url": "http://localhost:9999/cb",
        },
    )
    assert routine.action == "execute"
    assert routine.task is not None
    assert routine.task.mode == "solve"
    assert routine.task.external_source == "openbot"
    assert routine.task.external_session_id == "ch_abc"
    assert routine.task.use_worktree is True

    decision = parse_openbot_event(
        "approval.decision",
        {
            "run_id": "run_abc123",
            "decision": "approve",
            "plan_fingerprint": "fp_xyz",
        },
    )
    assert decision.action == "approve"
    assert decision.run_id == "run_abc123"
    assert decision.plan_fingerprint == "fp_xyz"

    steer = parse_openbot_event(
        "operator.steer",
        {"run_id": "run_abc123", "guidance": "Keep backwards compatibility"},
    )
    assert steer.action == "steer"
    assert steer.guidance == "Keep backwards compatibility"


def test_openbot_manifest_and_webhook_endpoints(tmp_path: Path, monkeypatch: Any) -> None:
    client = TestClient(app)
    manifest = build_openbot_manifest("http://localhost:8000")
    assert manifest["protocol"] == "openbot-acp-v1"
    assert "autonomous_solve" in manifest["capabilities"]

    resp_man = client.get("/.well-known/agent.json")
    assert resp_man.status_code == 200
    assert resp_man.json()["agent_id"] == "agentic-software-engineer"

    # Reject tampered signature when secret configured
    monkeypatch.setenv("OPENBOT_WEBHOOK_SECRET", "super-secret-openbot")
    bad_resp = client.post(
        "/api/v1/integrations/openbot/webhook",
        headers={"X-OpenBot-Event": "ping", "X-OpenBot-Signature": "sha256=wrong"},
        json={"ping": True},
    )
    assert bad_resp.status_code == 401

    # Valid signed ping
    ping_bytes = json.dumps({"ok": True}).encode("utf-8")
    headers = sign_openbot_payload(ping_bytes, "super-secret-openbot")
    headers["X-OpenBot-Event"] = "ping"
    headers["Content-Type"] = "application/json"
    ok_ping = client.post(
        "/api/v1/integrations/openbot/webhook", headers=headers, content=ping_bytes
    )
    assert ok_ping.status_code == 200
    assert ok_ping.json()["status"] == "pong"

    # Enqueue task via OpenBot webhook + steer via OpenBot webhook
    monkeypatch.delenv("OPENBOT_WEBHOOK_SECRET", raising=False)
    (tmp_path / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    enq_resp = client.post(
        "/api/v1/integrations/openbot/webhook",
        headers={"X-OpenBot-Event": "chat.command"},
        json={
            "title": "Inspect mod.py safely",
            "message": "Analyze module structure",
            "repository": str(tmp_path),
            "dry_run": True,
            "mode": "plan",
            "enqueue": True,
        },
    )
    assert enq_resp.status_code == 202
    enq_data = enq_resp.json()
    assert enq_data["status"] == "queued"
    run_id = enq_data["run_id"]

    steer_resp = client.post(
        "/api/v1/integrations/openbot/webhook",
        headers={"X-OpenBot-Event": "operator.steer"},
        json={"run_id": run_id, "guidance": "Use strict type annotations"},
    )
    assert steer_resp.status_code == 200
    assert steer_resp.json()["status"] == "guidance_recorded"

    run_detail = client.get(f"/api/v1/runs/{run_id}").json()
    assert "Use strict type annotations" in run_detail["operator_guidance"]


def test_openbot_outbound_signed_callback_and_client() -> None:
    received: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received.append(
                {
                    "path": self.path,
                    "event": self.headers.get("X-OpenBot-Event"),
                    "sig": self.headers.get("X-OpenBot-Signature"),
                    "ts": self.headers.get("X-OpenBot-Timestamp"),
                    "raw": raw,
                    "auth": self.headers.get("Authorization"),
                }
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"accepted": true}')

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        cb_url = f"http://127.0.0.1:{port}/cb"
        ok = notify_openbot_callback(
            cb_url,
            event_type="run.completed",
            payload={"run_id": "r123", "status": "completed"},
            secret="cb-secret-123",
        )
        assert ok is True
        assert len(received) == 1
        assert verify_openbot_signature(
            received[0]["raw"],
            received[0]["sig"],
            "cb-secret-123",
            timestamp_header=received[0]["ts"],
        )

        ob_client = OpenBotClient(base_url=f"http://127.0.0.1:{port}", api_key="ob_key_test")
        reg = ob_client.register_webhook_routine("My Fixer", cb_url)
        assert reg["accepted"] is True
        assert received[1]["auth"] == "Bearer ob_key_test"
    finally:
        server.shutdown()
        server.server_close()
