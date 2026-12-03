# System Architecture & Technical Specifications

**Autonomous Control Lifecycle:**
$$\text{TaskSpec} \longrightarrow \text{CodeGraph} \longrightarrow \text{Planner (DAG)} \longrightarrow \text{Cryptographic Approval} \longrightarrow \text{WAL Journal} \longrightarrow \text{Guarded Exec} \longrightarrow \text{Verification} \longrightarrow \text{Self-Correction}$$

---

## 1. Subsystems

### A. Repository Intelligence (`apps/api/app/codegraph.py`, `code_context.py`)
- Source file discovery with ignore list (`.git`, `node_modules`, `venv`, `__pycache__`).
- Symbol definition extraction (AST classes, functions, async functions, TypeScript interfaces).
- Import resolution (external and intra-package relative imports).
- Dependency graph with bidirectional edges (`file_dependencies`, `file_dependents`).
- Transitive blast radius computation with affected test file discovery.
- Cycle detection across modular import graphs.

### B. Structured Planning (`apps/api/app/planner.py`)
- Typed `PlanStep` sequence with inputs, outputs, validation criteria, and DAG dependencies (`depends_on`).
- Explicit preconditions and postconditions.
- Mutation steps marked with `requires_approval = True`.

### C. Cryptographic Approval Gate (`apps/api/app/runner.py`)
- Fingerprint: $\text{SHA-256}(\text{Canonical Plan} \parallel \text{Unified Diff})$.
- Pre-state hash: $\text{SHA-256}(\text{Target Files Content})$ at time of approval request.
- Strict TOCTOU validation upon `resume_run`: disk state divergence triggers immediate `APPROVAL_INVALIDATED`.
- Time-To-Live expiration timestamp (`expires_at`).

### D. Durable Execution & Operation Journaling (`apps/api/app/store.py`)
- SQLite database in Write-Ahead Logging (`WAL`) mode with `busy_timeout=5000`.
- Operation journal tracking each tool step (`operation_id`, `idempotency_key`, `input_hash`, `precondition_hash`, `postcondition_hash`, `state`).
- Reconciles interrupted operations upon runner boot without repeating completed work (idempotent replay).

### E. Guarded Tool Execution (`apps/api/app/execution.py`, `patch.py`, `command_runner.py`)
- `WorkspaceExecutor`: atomic writes and deletes with path containment, symlink escape rejection, UNC and NTFS stream defenses.
- `PatchApplier`: unified diff parser with transactional rollback, pre/post-condition hashing, and strict VCS/`.env` protection.
- `CommandRunner`: allowlisted structured command execution with `shell=False`, timeout cap (60s), output limit (32 KiB), and recursive process tree termination.

### F. Multi-Stage Independent Verification (`apps/api/app/verification.py`)
- AST syntax checking across Python, JSON, and TOML plus JS/TS brace/delimiter validation.
- Proof of test validation across Python (`test_*.py`) and JS/TS (`.test.*` / `.spec.*`) test definitions with real assertions.
- AST Security Critic scanning for credential secrets, dynamic execution (`eval`, `exec`), shell calls, and SQL injections.
- Workspace boundary containment checks.

### G. Self-Correction & Anti-Cycling Engine (`apps/api/app/self_correction.py`)
- Multi-category failure classification and nested/relative target path resolution.
- `CodeGraph`-backed test-to-source resolution when test assertions occur inside test modules without source stack frames (skipping config headers such as `pyproject.toml`).
- Stabilized failure signature fingerprinting ($\text{category} \parallel \text{error message} \parallel \text{target file}$).
- Anti-cycling detection halts identical repair repeats with `STRATEGY_LOOP`.
- Proposed code gated by syntax checks and AST Security Critic.

### H. End-to-End Autonomous Solver (`apps/api/app/solver.py`, `worktree.py`)
- `diagnose_repository_problem` runs syntax checks, `CodeGraph` blast-radius lookup, and baseline test execution via `CommandRunner`.
- `build_solve_plan` synthesizes surgical multi-file unified diffs with configured/local LLMs (`OpenAICompatibleClient`, `AnthropicClient`, local Ollama), validates dry-run patch applicability (`PatchApplier`), and fails closed on Security Critic rejection.
- Optional `WorktreeManager` creates isolated git worktrees when `use_worktree=True`, preserving the caller's main checkout on unapproved or experimental runs.

### I. Async Control Plane, WebSocket Steering & Dashboard (`apps/api/app/main.py`, `apps/web/app/page.tsx`)
- Non-blocking `POST /api/v1/runs/async` (`202`) backed by managed daemon threads, synchronous `POST /api/v1/solve`, and `POST /api/v1/deliberate`.
- Threadpool-offloaded WebSocket actions (`approve` with TOCTOU fingerprint validation, `cancel`, and `steer` persisting `operator_guidance` to SQLite).
- Next.js 15 Operator Console supporting Solve/Auto/Plan modes, provider/model selection, worktree toggle, inline diff approval preview, Cross-File Call Graph inspection, Fleet Queue & SWE-bench tabs, OpenBot integration, Ollama Modelfile export, and live WebSocket steering.

### J. Durable Fleet Queue & OpenBot Integration (`apps/api/app/queue.py`, `integrations/openbot.py`)
- SQLite `jobs` queue (`store.py`) with `BEGIN IMMEDIATE` atomic claims, priority ordering, heartbeat lease renewal, stale-lease crash recovery, and dead-letter tracking.
- `openbot-acp-v1` manifest (`/.well-known/agent.json`), HMAC-SHA256 + timestamp-verified webhook gateway (`/api/v1/integrations/openbot/webhook`), signed outbound callbacks (`X-OpenBot-Event`, `X-OpenBot-Timestamp`, `X-OpenBot-Signature`), and `OpenBotClient` routine registration.
