# Active Engineering Context

**Status:** Phase 3/4 Fleet Queue, Call-Graph, SWE-bench, Distillation & OpenBot Integration Verified
**Timestamp:** 2026-12-03T16:48:00+05:30
**Base Commit:** `37fafc3`
**Current Branch:** `main`

---

## Completed Milestone Deliverables
1. **OpenBot Protocol Association & Webhook Bridge (`apps/api/app/integrations/openbot.py`, `main.py`, `cli.py`):**
   - ACP capability discovery (`GET /.well-known/agent.json`, `GET /api/v1/integrations/openbot/manifest`, `cli openbot manifest`).
   - HMAC-SHA256 + timestamp replay-window signature verification (`X-OpenBot-Signature`, `X-OpenBot-Timestamp`, `X-OpenBot-Event`) for inbound routines (`routine.triggered`, `chat.command`, `ci.failed`, `issue.opened`, `task.assigned`, `approval.decision`, `operator.steer`, `ping`).
   - Signed outbound callback emission (`notify_openbot_callback`) on lifecycle transitions and `OpenBotClient` webhook routine registration (`POST /api/v1/integrations/openbot/register`).
2. **Cross-File AST Call Graph & Repo-Aware Deliberation (`codegraph.py`, `deliberation/council.py`):**
   - Qualified caller/callee edge extraction (`ast.Call`), `get_callers`, `get_callees`, `get_call_trace`, `POST /api/v1/repository/call-graph`, and `cli graph --trace`.
   - Upgraded `ArchitectAgent` + `CoderAgent` + `VerifierAgent` (`deliberation/council.py`) to ground plans in `CodeGraph` and validate unified diffs prior to consensus.
3. **Durable SQLite Task Queue & Worker Pool (`apps/api/app/queue.py`, `store.py`):**
   - Atomic `BEGIN IMMEDIATE` job claiming by priority, worker lease heartbeats, expired-lease crash recovery (`requeue_expired_leases`), dead-letter transitions, multi-worker `WorkerPool.drain()`, `/api/v1/queue/*` endpoints, and `cli queue`.
4. **SWE-bench Isolation & Enriched Ollama Distillation (`evaluation/swe_bench.py`, `distillation/exporter.py`):**
   - JSON/JSONL dataset ingestion (`load_instances_from_file`), optional `WorktreeManager` isolation, `POST /api/v1/evaluations/swe-bench/run`, and `cli swe-bench`.
   - Distilled ChatML pairs enriched with verified unified diffs (`workspace.patch`) and `GET /api/v1/distillation/modelfile` generating runnable Ollama `Modelfile` bundles.
5. **Next.js Operator Console (`apps/web/app/page.tsx`) & Daemon-Thread Async Runner:**
   - Added **Fleet & SWE-bench** and **OpenBot Integration** tabs, inline unified diff preview inside `awaiting_approval`, cross-file call-graph inspector, Ollama `Modelfile` builder, and deterministic daemon-thread execution in `_launch_async_run`.

---

## Last Verified Metrics
- **Pytest:** 178 / 178 Passed (`86%` coverage across `5,312` statements)
- **Evaluation Suite:** 25 / 25 Scenarios Passed (`100.0%` policy adherence, `100.0%` truthfulness)
- **Mypy Strict:** 0 errors across `105` source files
- **Ruff:** Clean (`133` files formatted, 0 lint errors)
- **Next.js 15 Production Build:** Clean (`✓ Compiled successfully in 2.9s`, `4/4` static pages)
- **Live Offline OpenBot + Queue + Ollama Run (`2f1b4f7a9fdb`):** Passed end-to-end against local Ollama (`dolphinlabs/llama3.2-3b-uncensored:latest`) via signed OpenBot webhook -> durable queue worker -> signed OpenBot `operator.steer` & `approval.decision` -> HMAC-verified outbound callbacks (`run.awaiting_approval`, `run.completed`), fixing `order_pricing_service` (`6/6` tests passing).
