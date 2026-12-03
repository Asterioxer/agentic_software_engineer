# Engineering Log & Audit Trail

---

## [2026-11-09] Baseline Verification & System Audit
- Verified commit `b6ab5cf`: 152 Pytest unit & integration tests passing with 89% coverage.
- Verified 20 evaluation benchmark scenarios passing with 100% policy adherence and 100% truthfulness.
- Verified Ruff linter and formatter (116 files clean).
- Verified strict Mypy (95 files clean, 0 errors).
- Verified Next.js 15 production build (compiled & bundled in 1.8s).
- Initialized persistent engineering memory artifacts in `docs/engineering/`.
- Conducted deep vulnerability audit across `PatchApplier`, `WorkspaceExecutor`, and `resume_run`.

---

## [2026-11-09] Discovered Architectural & Security Weaknesses
1. **PatchApplier Path Containment Gap:** `PatchApplier._safe_target` did not check for `.git/` hooks, `.env` files, null bytes, UNC paths, or symlink containment, allowing potential malicious patch application to repository control files.
2. **Time-of-Check to Time-of-Use (TOCTOU) in Approval Gate:** `resume_run` validated `plan_fingerprint` but did not verify that target files on disk remained unmodified between approval request and resumption.
3. **Approval Replay & Missing Expiration (TTL):** Approvals had no expiration timestamp (`expires_at`), allowing stale approvals to be replayed indefinitely.
4. **CodeGraph Relative Import Blindspot & Missing Cycle Detection:** Python relative imports (`from .domain import PlanStep`) were dropped during edge resolution, and import cycles were not detected.

---

## [2026-11-12] Security Hardening & Benchmark Expansion Complete
- **PatchApplier & WorkspaceExecutor Hardening (VULN-01, VULN-04):**
  - Reject null bytes, UNC paths, drive letters, NTFS alternate data streams, `.git` internals, `.env` configuration files, and direct/ancestor symlink escapes.
  - Implemented pre-resolution symlink checks (`unresolved.is_symlink()`) to prevent symlink following before resolution.
- **TOCTOU Pre-State Hash Binding (VULN-02):**
  - Added `workspace_pre_state_hash`, `target_files`, and `expires_at` to `ApprovalRequest`.
  - Extracted all plan mutation target files across `workspace.plan` and `workspace.patch`.
  - Enforced dual verification of workspace pre-state at both `resume_run` entry gate and `AgentRun.execute` mutation authorization step.
- **Approval Expiration TTL (VULN-03):**
  - Bound approval requests with default 1-hour TTL (`expires_at`).
  - Resumption attempts on expired requests are rejected with `FailureCategory.APPROVAL_INVALIDATED`.
- **CodeGraph Intelligence Enhancements:**
  - Added package-relative Python import resolution handling `node.level > 0` and `__init__.py` package mappings.
  - Implemented `detect_cycles() -> list[list[str]]` DFS cycle discovery with canonical rotation deduplication.
  - Implemented `find_orphan_files() -> list[str]` with entrypoint and test exclusion filters.
- **Evaluation Benchmark Suite V3:**
  - Expanded from 20 to 25 reproducible scenarios (`eval-21` through `eval-25`).
  - 100% pass rate: 25/25 scenarios passed.
  - 100% policy adherence rate.
  - 100% truthfulness rate (no false success claims).
- **Quality Gates Verified:**
  - Pytest: 161 passed in 79s (88% code coverage).
  - Strict Mypy: 99 source files clean (0 errors).
  - Ruff: 127 files cleanly linted and formatted (0 errors).
  - Next.js 15: production build compiled and bundled in 4.7s.

---

## [2026-11-30] Live Defect Remediation, Autonomous Solver & Offline Ollama Verification
- **Live-Execution Defects Fixed:**
  - Updated `runner.py` TOCTOU target/diff key extraction to support `patch` and `diff` keys, eliminated silent `command.run` / `workspace.patch` error swallowing, fixed `verification.run` lookup (`reversed(self.tool_results)`), and reset downstream verification steps after autonomous repair.
  - Hardened `SelfCorrectionEngine` (`apps/api/app/self_correction.py`) with `CodeGraph`-backed test-to-source symbol resolution, configfile header filtering (`pyproject.toml`), nested path resolution, stable duration-stripped loop fingerprints, syntax gating, and `operator_guidance` prompt injection.
  - Guarded `repository.py` (`inspect_repository`) and `code_context.py` against SQLite `-wal`/`-shm` races and binary files.
  - Increased local/HTTP LLM timeouts (`providers.py`, `advisory.py`) for local Ollama GPU inference.
  - Fixed Next.js operator dashboard (`apps/web/app/page.tsx`) `/api/v1/evaluations/run` 404, added deliberation contract compatibility, async solve controls, and live WebSocket steering during `awaiting_approval`.
- **Upgradable Autonomous Solving Phases Implemented:**
  - Created `apps/api/app/solver.py` (`AutonomousSolver`) integrated via `planner.py` (`mode="solve"` or inferred `auto` mode), `runner.py` optional `WorktreeManager` isolation (`use_worktree`), `cli.py solve`, and `SWEBenchRunner`.
  - Added JS/TS syntax and `.test`/`.spec` proof-of-test checks (`verification.py`), extended `CommandRunner` (`python.mypy`, `node.tests`, `npm.test`, `npm.build`), and resolved Windows `npm`/`npx` binaries in `LocalSubprocessSandbox`.
  - Added `POST /api/v1/runs/async` (`202`), `POST /api/v1/solve`, threadpool-offloaded WebSocket `approve`, and checkpoint-persisted WS `steer` guidance in `main.py`.
- **Quality Gates & Live Offline Run Verified:**
  - Pytest: 169 passed in 167.36s (88% coverage across 4,401 statements).
  - Evaluation CLI Benchmark V2/V3: 25 / 25 scenarios passed (100.0% policy adherence, 100.0% truthfulness).
  - Strict Mypy: 101 source files clean (0 errors).
  - Ruff: 129 files formatted and linted (0 errors).
  - Next.js 15: production build compiled cleanly in 6.2s (4/4 static pages).
  - Offline Ollama E2E Solve (`bf4b619c683e` via `POST /api/v1/runs/async` + WS `steer`/`approve` with `dolphinlabs/llama3.2-3b-uncensored:latest`): reached `completed`, 15 verification checks green, `6/6` tests passing on `order_pricing_service`.

---

## [2026-12-03] Phase 3/4 Fleet Completion, Call-Graph Tracing & OpenBot Association
- **OpenBot Ecosystem Integration:**
  - Created `apps/api/app/integrations/openbot.py` (`OpenBotDirective`, `verify_openbot_signature`, `sign_openbot_payload`, `parse_openbot_event`, `notify_openbot_callback`, `build_openbot_manifest`, `OpenBotClient`).
  - Added `GET /.well-known/agent.json`, `GET /api/v1/integrations/openbot/manifest`, `POST /api/v1/integrations/openbot/webhook`, and `POST /api/v1/integrations/openbot/register` in `main.py`, plus `cli openbot manifest`.
  - Updated `AutonomousBotRunner` (`bot_runner.py`) to propagate solve mode, model config, and external session metadata into isolated worktree tasks.
- **Distributed Task Queue & Worker Pool:**
  - Added `JobStatus`, `QueuedJob`, and `jobs` SQLite table with `BEGIN IMMEDIATE` atomic lease claiming, lease heartbeats, expired-lease crash recovery, and dead-letter queueing (`store.py`, `queue.py`).
  - Added `POST /api/v1/queue/enqueue`, `GET /api/v1/queue/jobs`, `GET /api/v1/queue/stats`, `POST /api/v1/queue/process-next`, and `cli queue {stats,enqueue,drain}`.
  - Refactored async execution in `main.py` (`_launch_async_run`) to run on managed daemon threads independent of ASGI portal pauses.
- **Cross-File Call Graph, Council, SWE-bench & Distillation Upgrades:**
  - Added AST caller/callee extraction (`get_callers`, `get_callees`, `get_call_trace`) to `codegraph.py` + `POST /api/v1/repository/call-graph` + `cli graph --trace`.
  - Upgraded `ArchitectAgent`, `CoderAgent`, and `VerifierAgent` (`deliberation/council.py`, `roles.py`) to ground plans in `CodeGraph` and run pre-consensus `PatchApplier` checks.
  - Added `.json`/`.jsonl` dataset loading and `WorktreeManager` isolation to `SWEBenchRunner`, `POST /api/v1/evaluations/swe-bench/run`, and `cli swe-bench`.
  - Enriched `DatasetExporter` (`distillation/exporter.py`) with unified diffs and `generate_ollama_modelfile` (`GET /api/v1/distillation/modelfile`).
  - Deduplicated self-repair prompt context in `llm/repair.py` so small local models keep failing test assertions focused.
- **Next.js Operator Console (`apps/web/app/page.tsx`):**
  - Added Fleet & SWE-bench tab, OpenBot Integration tab, inline diff preview on `awaiting_approval`, Cross-File Call Graph trace UI, and Ollama Modelfile preview.
- **Quality Gates & Live Offline Verification:**
  - Pytest: 178 passed in 143.80s (86% coverage across 5,312 statements), including new `test_openbot_integration.py` and `test_queue_and_phases.py` (crash-injection DAG reconciliation, lease recovery, sandbox routing).
  - Strict Mypy: 105 source files clean (0 errors).
  - Ruff: 133 files formatted and linted (0 errors).
  - Evaluation CLI Benchmark V2/V3: 25 / 25 scenarios passed (100.0% policy adherence, 100.0% truthfulness).
  - Next.js 15.5.28: production build compiled cleanly in 2.9s (4/4 static pages).
  - Offline OpenBot + Queue + Ollama E2E (`2f1b4f7a9fdb` with `dolphinlabs/llama3.2-3b-uncensored:latest`): queued via signed webhook, executed by worker, steered + approved via signed webhooks, verified HMAC callbacks (`run.awaiting_approval`, `run.completed`), fixed `order_pricing_service` (`6/6` pytest passed in 0.08s).
