from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..command_runner import CommandRunner
from ..domain import RunStatus, TaskSpec
from ..patch import PatchApplier
from ..policy import ToolPolicy
from ..runner import AgentRun
from ..store import RunStore
from ..tools import build_default_registry
from ..worktree import WorktreeError, WorktreeManager

logger = logging.getLogger("agent.evaluation.swe_bench")


@dataclass(frozen=True)
class SWEBenchInstance:
    """Standardized software engineering benchmark task instance."""

    instance_id: str
    repo: str
    problem_statement: str
    base_commit: str = "HEAD"
    fail_to_pass: tuple[str, ...] = field(default_factory=tuple)
    pass_to_pass: tuple[str, ...] = field(default_factory=tuple)
    test_patch: str | None = None
    hints: str = ""


@dataclass(frozen=True)
class SWEBenchResult:
    """Evaluation result for a single SWE-bench instance."""

    instance_id: str
    resolved: bool
    agent_status: str
    fail_to_pass_passed: bool
    pass_to_pass_unbroken: bool
    details: str
    duration_seconds: float


@dataclass(frozen=True)
class SWEBenchReport:
    """Aggregated SWE-bench benchmark performance report."""

    total_instances: int
    resolved_instances: int
    resolve_rate: float
    results: list[SWEBenchResult]
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SWEBenchRunner:
    """Independent evaluation harness executing tasks against standardized SWE-bench format."""

    def __init__(self, output_dir: str = "evaluation_reports") -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _parse_test_list(raw: Any) -> tuple[str, ...]:
        if isinstance(raw, (list, tuple)):
            return tuple(str(x) for x in raw)
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return tuple(str(x) for x in parsed)
            except json.JSONDecodeError:
                return tuple(part.strip() for part in raw.splitlines() if part.strip())
        return ()

    @classmethod
    def load_instances_from_file(cls, dataset_path: str | Path) -> list[SWEBenchInstance]:
        """Load SWE-bench instances from a .json or .jsonl dataset file."""
        path = Path(dataset_path)
        raw_text = path.read_text(encoding="utf-8")
        raw_items: list[dict[str, Any]] = []
        if path.suffix.lower() == ".jsonl":
            for line in raw_text.splitlines():
                line = line.strip()
                if line:
                    raw_items.append(json.loads(line))
        else:
            parsed = json.loads(raw_text)
            if isinstance(parsed, list):
                raw_items = [item for item in parsed if isinstance(item, dict)]
            elif isinstance(parsed, dict):
                raw_items = [parsed]

        instances: list[SWEBenchInstance] = []
        for idx, item in enumerate(raw_items):
            f2p = cls._parse_test_list(item.get("fail_to_pass") or item.get("FAIL_TO_PASS"))
            p2p = cls._parse_test_list(item.get("pass_to_pass") or item.get("PASS_TO_PASS"))
            instances.append(
                SWEBenchInstance(
                    instance_id=str(item.get("instance_id") or f"instance_{idx + 1}"),
                    repo=str(item.get("repo") or "unknown/repo"),
                    problem_statement=str(
                        item.get("problem_statement") or item.get("description") or ""
                    ),
                    base_commit=str(item.get("base_commit") or "HEAD"),
                    fail_to_pass=f2p,
                    pass_to_pass=p2p,
                    test_patch=item.get("test_patch"),
                    hints=str(item.get("hints_text") or item.get("hints") or ""),
                )
            )
        return instances

    def evaluate_instance(
        self,
        instance: SWEBenchInstance,
        workspace_dir: Path,
        auto_approve: bool = True,
        model_provider: str | None = None,
        model_name: str | None = None,
        isolate_worktree: bool = True,
    ) -> SWEBenchResult:
        start_time = time.perf_counter()
        logger.info("Evaluating SWE-bench instance: %s", instance.instance_id)

        eval_dir = workspace_dir.resolve()
        wt_mgr: WorktreeManager | None = None
        wt_id = f"swebench_{instance.instance_id.replace('/', '_').replace(' ', '_')}_{int(start_time * 1000) % 100000}"

        if isolate_worktree and WorktreeManager(eval_dir).is_git_repository():
            wt_mgr = WorktreeManager(eval_dir)
            try:
                eval_dir = wt_mgr.create_worktree(wt_id, base_ref=instance.base_commit)
            except WorktreeError as exc:
                logger.warning(
                    "Worktree checkout skipped for %s (%s); using workspace.", wt_id, exc
                )
                wt_mgr = None

        try:
            # 1. Apply test patch if provided
            if instance.test_patch:
                applier = PatchApplier(str(eval_dir), dry_run=False)
                p_res = applier.apply_diff(instance.test_patch)
                if not p_res.applied:
                    return SWEBenchResult(
                        instance_id=instance.instance_id,
                        resolved=False,
                        agent_status="test_patch_error",
                        fail_to_pass_passed=False,
                        pass_to_pass_unbroken=False,
                        details=f"Failed to apply test patch: {p_res.error}",
                        duration_seconds=time.perf_counter() - start_time,
                    )

            # 2. Formulate task for autonomous agent
            desc = instance.problem_statement
            if instance.hints:
                desc += f"\n\nHints:\n{instance.hints}"
            task = TaskSpec(
                title=f"Resolve issue: {instance.instance_id}",
                description=desc,
                repository=str(eval_dir),
                dry_run=False,
                auto_approve=auto_approve,
                mode="solve",
                run_tests=True,
                model_provider=model_provider,
                model_name=model_name,
            )

            safe_id = instance.instance_id.replace("/", "_").replace(":", "_")
            db_path = self.output_dir / f".eval_{safe_id}.db"
            store = RunStore(str(db_path))
            registry = build_default_registry()
            policy = ToolPolicy()

            agent_run = AgentRun(task, registry, policy, store=store)
            res = agent_run.execute(auto_approved=auto_approve)
            agent_status = str(res.get("status", "unknown"))

            # 3. Deterministic verification: Run tests via CommandRunner
            cmd_runner = CommandRunner(str(eval_dir))
            test_run = cmd_runner.run("python.tests", timeout_seconds=45.0)

            test_output = (test_run.stdout + "\n" + test_run.stderr).lower()
            no_tests_collected = "collected 0 items" in test_output or "no tests ran" in test_output
            test_success = (
                test_run.exit_code == 0 and not test_run.timed_out and not no_tests_collected
            )

            fail_to_pass_passed = test_success
            pass_to_pass_unbroken = test_success and "failed" not in test_output

            resolved = (
                agent_status == RunStatus.COMPLETED.value
                and fail_to_pass_passed
                and pass_to_pass_unbroken
            )

            duration = time.perf_counter() - start_time
            return SWEBenchResult(
                instance_id=instance.instance_id,
                resolved=resolved,
                agent_status=agent_status,
                fail_to_pass_passed=fail_to_pass_passed,
                pass_to_pass_unbroken=pass_to_pass_unbroken,
                details="All fail-to-pass tests passed and 0 regressions."
                if resolved
                else f"Tests exit code: {test_run.exit_code}",
                duration_seconds=duration,
            )
        finally:
            if wt_mgr is not None:
                try:
                    wt_mgr.remove_worktree(wt_id, delete_branch=True)
                except (OSError, RuntimeError) as exc:
                    logger.warning("Failed to clean SWE-bench worktree %s: %s", wt_id, exc)

    def run_benchmark(
        self,
        instances: list[SWEBenchInstance],
        workspace_dir: Path,
        auto_approve: bool = True,
        model_provider: str | None = None,
        model_name: str | None = None,
        isolate_worktree: bool = True,
    ) -> SWEBenchReport:
        results: list[SWEBenchResult] = []
        for inst in instances:
            res = self.evaluate_instance(
                inst,
                workspace_dir,
                auto_approve=auto_approve,
                model_provider=model_provider,
                model_name=model_name,
                isolate_worktree=isolate_worktree,
            )
            results.append(res)

        resolved_count = sum(1 for r in results if r.resolved)
        total = len(instances)
        rate = resolved_count / total if total > 0 else 0.0

        report = SWEBenchReport(
            total_instances=total,
            resolved_instances=resolved_count,
            resolve_rate=rate,
            results=results,
        )

        # Save to output dir
        out_file = self.output_dir / "swe_bench_report.json"
        out_file.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
        return report
