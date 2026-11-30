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
