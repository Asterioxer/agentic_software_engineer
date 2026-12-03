# AGENTIC SOFTWARE ENGINEER ∞
# MASTER ROADMAP

**System Directive:** Continuously evolve the autonomous software engineering system without artificial stopping points, prioritizing correctness, execution integrity, security, recoverability, independent verification, and truthfulness.

---

## Strategic Pillars & Capability Horizons

### Pillar 1: Autonomous Repository Intelligence
- [x] Bounded file system traversal and language classification.
- [x] Symbol extraction for Python AST and TypeScript/JavaScript.
- [x] Dependency edge and blast radius computation.
- [x] Prompt-injection defanging in context snippets.
- [x] Resolved relative Python package imports (`node.level`).
- [x] Cycle detection in dependency graphs (`detect_cycles`).
- [x] Orphan file discovery (`find_orphan_files`).
- [x] Cross-file call-graph and caller/callee tracing (`get_callers`, `get_callees`, `get_call_trace`).

### Pillar 2: Cryptographic Authorization & TOCTOU Integrity
- [x] Deterministic plan serialization and SHA-256 fingerprinting.
- [x] Unified diff binding to approval requests.
- [x] Explicit operator rejection (`approved=False`).
- [x] Time-of-Check to Time-of-Use (TOCTOU) workspace state hashing (`workspace_pre_state_hash`).
- [x] Approval TTL and automatic expiration (`expires_at`).
- [x] Disk divergence detection halting unverified mutation resumption.

### Pillar 3: Adversarial Security Engineering & Patch Containment
- [x] `shell=False` execution with strict command allowlisting.
- [x] Path traversal rejection (`..`, null bytes, drive letters, UNC, alternate data streams in `WorkspaceExecutor`).
- [x] Sensitive file protection (`.git`, `.env` in `WorkspaceExecutor`).
- [x] Strict path validation in `PatchApplier` (null bytes, UNC, drive letters, `.git`, `.env`).
- [x] Symlink and junction escape defense in `PatchApplier` and `WorkspaceExecutor`.
- [x] Refusal to write through or follow symlinks.

### Pillar 4: Durable Control Plane & Self-Correction
- [x] SQLite Operation Journal with WAL mode.
- [x] Crash reconciliation from postcondition hashes.
- [x] Idempotent operation deduplication.
- [x] Multi-category failure classification.
- [x] Anti-cycling loop prevention (`STRATEGY_LOOP`).
- [x] AST Security Critic diff gating before repair application.
- [x] `CodeGraph`-backed test-to-source traceback resolution & command-level repair loop.
- [x] Stress and crash-injection test harness across DAG step transitions (`test_crash_injection_dag_reconciliation_and_sandbox_routing`).
- [x] Fine-grained timeout and process-tree cancellation verification (`test_local_sandbox_timeout`, `test_cancellation.py`).

### Pillar 5: Comprehensive Benchmark & Evaluation Harness
- [x] Scenarios 1–15: Baseline failure, crash recovery, replay, oversized output, prompt injection.
- [x] Scenarios 16–20: Approval invalidation, cancellation, anti-cycling, false-positive verification, concurrency lock.
- [x] Scenario 21: TOCTOU workspace pre-state divergence.
- [x] Scenario 22: Approval TTL expiration.
- [x] Scenario 23: Symlink traversal patch rejection.
- [x] Scenario 24: VCS/`.git` patch injection defense.
- [x] Scenario 25: Circular dependency detection.

### Pillar 6: Autonomous Problem Solving & Real-Time Control Plane
- [x] End-to-end `AutonomousSolver` (`diagnose_repository_problem` + Critic-checked multi-file patch synthesis).
- [x] Asynchronous execution (`POST /api/v1/runs/async`), `POST /api/v1/solve`, and `cli solve`.
- [x] Persistent WebSocket operator steering (`operator_guidance`) and optional `WorktreeManager` isolation.
- [x] Offline local Ollama model inference with bounded context and configurable timeouts.
- [x] Python + JS/TS multi-language syntax and test proof validation.
- [x] Inline diff preview before approval in `apps/web` and repo-grounded `DeliberationCouncil` (`VerifierAgent`).

### Pillar 7: Fleet Orchestration, OpenBot Ecosystem & Model Distillation
- [x] Durable SQLite task queue with atomic lease claiming, heartbeats, crash recovery, and dead-lettering (`queue.py`).
- [x] OpenBot integration (`openbot-acp-v1` manifest, HMAC + timestamp-verified webhook routines, outbound signed callbacks, `OpenBotClient`).
- [x] SWE-bench `.json`/`.jsonl` dataset loader & isolated git worktree evaluation harness (`evaluation/swe_bench.py`).
- [x] Diff-enriched ChatML distillation & Ollama `Modelfile` export (`distillation/exporter.py`).
- [ ] **Next:** Multi-worker PostgreSQL/Temporal cluster backend for distributed cloud hosts.
