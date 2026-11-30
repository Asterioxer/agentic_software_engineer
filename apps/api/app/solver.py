from __future__ import annotations

import ast
import difflib
import json
import logging
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .code_context import (
    IGNORED_DIRS,
    MAX_FILE_BYTES,
    retrieve_relevant_context,
    sanitize_code_context,
)
from .codegraph import CodeGraph
from .command_runner import CommandRunner
from .critic import review_diff
from .domain import PlanStep, StepStatus, TaskSpec
from .llm.base import ModelClient
from .llm.factory import get_model_client
from .llm.repair import extract_code_block
from .patch import PatchApplier
from .verification import verify_syntax

logger = logging.getLogger("agent.solver")


@dataclass(frozen=True)
class SolveDiagnosis:
    target_files: list[str]
    baseline_test_command: str | None
    baseline_test_output: str
    baseline_passed: bool
    syntax_errors: list[str] = field(default_factory=list)
    affected_tests: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SolvePlanResult:
    plan: list[PlanStep]
    repository_summary: dict[str, Any]
    diagnosis: SolveDiagnosis
    synthesized_diff: str | None
    critic_approved: bool
    critic_findings: list[str] = field(default_factory=list)


SOURCE_EXTENSIONS = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".json",
        ".toml",
        ".yaml",
        ".yml",
        ".md",
        ".txt",
        ".css",
        ".html",
    }
)


def _validate_rel_path(root: Path, raw_path: str) -> str | None:
    if not raw_path or "\0" in raw_path:
        return None
    clean = raw_path.replace("\\", "/").strip().lstrip("./")
    if ".." in clean.split("/"):
        return None
    candidate = root / clean
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve()
        rel = resolved.relative_to(root).as_posix()
    except ValueError:
        return None
    if any(part.startswith((".git", ".env")) or part in IGNORED_DIRS for part in Path(rel).parts):
        return None
    if rel.lower().endswith(("-wal", "-shm", ".db", ".sqlite", ".pyc")):
        return None
    return rel


def _detect_test_command(summary: dict[str, Any], root: Path) -> str | None:
    frameworks = set(summary.get("frameworks", []))
    manifests = summary.get("manifests", {})
    if "Pytest" in frameworks or (root / "pytest.ini").is_file() or any(root.rglob("test_*.py")):
        return "python.tests"
    pkg_manifest = manifests.get("package.json")
    if (
        isinstance(pkg_manifest, dict)
        and "test" in pkg_manifest.get("scripts", [])
        and (root / "node_modules").is_dir()
    ):
        return "npm.test"
    return None


def _collect_syntax_errors(root: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    broken_files: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if any(part in IGNORED_DIRS for part in path.parts):
            continue
        if path.suffix.lower() not in {".py", ".json", ".toml"}:
            continue
        if path.stat().st_size > MAX_FILE_BYTES:
            continue
        res = verify_syntax(path)
        if res and not res.passed:
            rel = path.relative_to(root).as_posix()
            errors.append(f"{rel}: {res.detail}")
            broken_files.append(rel)
    return errors, broken_files


def _validate_generated_syntax(rel_path: str, code: str) -> tuple[bool, str | None]:
    suffix = Path(rel_path).suffix.lower()
    if suffix == ".py":
        try:
            ast.parse(code)
            return True, None
        except SyntaxError as exc:
            return False, f"SyntaxError line {exc.lineno}: {exc.msg}"
    if suffix == ".json":
        try:
            json.loads(code)
            return True, None
        except json.JSONDecodeError as exc:
            return False, f"JSONDecodeError line {exc.lineno}: {exc.msg}"
    if suffix == ".toml":
        try:
            tomllib.loads(code)
            return True, None
        except tomllib.TOMLDecodeError as exc:
            return False, f"TOMLDecodeError: {exc}"
    return bool(code.strip()), None if code.strip() else "Empty output"


def diagnose_repository_problem(
    task: TaskSpec, root: Path, summary: dict[str, Any]
) -> SolveDiagnosis:
    """Inspect syntax health, run baseline tests, and trace faulty modules via CodeGraph."""
    syntax_errors, broken_syntax_files = _collect_syntax_errors(root)
    test_cmd = _detect_test_command(summary, root)

    baseline_output = ""
    baseline_passed = True
    if test_cmd and not syntax_errors:
        try:
            cmd_res = CommandRunner(str(root)).run(test_cmd, timeout_seconds=45.0)
            baseline_passed = cmd_res.exit_code == 0 and not cmd_res.timed_out
            baseline_output = (cmd_res.stdout + "\n" + cmd_res.stderr).strip()
        except (ValueError, OSError) as exc:
            baseline_passed = False
            baseline_output = str(exc)

    graph = CodeGraph(root).build()
    ordered_targets: list[str] = []

    def _add_target(candidate: str) -> None:
        rel = _validate_rel_path(root, candidate)
        if rel and rel not in ordered_targets:
            ordered_targets.append(rel)

    for tf in task.target_files:
        _add_target(tf)
    for bf in broken_syntax_files:
        _add_target(bf)

    # Extract file references from traceback and task description
    trace_and_desc = f"{task.description}\n{baseline_output}"
    for match in re.findall(r"([\w./\\-]+\.(?:py|ts|tsx|js|jsx|json|toml))", trace_and_desc):
        rel = _validate_rel_path(root, match)
        if not rel or not (root / rel).is_file():
            continue
        is_test = "test" in Path(rel).name.lower() or rel.startswith("tests/")
        if not is_test:
            _add_target(rel)
        else:
            # Map failing test back to source modules it imports via CodeGraph
            for dep in sorted(graph.file_dependencies.get(rel, set())):
                if "test" not in Path(dep).name.lower():
                    _add_target(dep)

    # Semantic snippet retrieval fallback
    if not ordered_targets:
        snippets = retrieve_relevant_context(
            str(root), f"{task.title}\n{task.description}", max_snippets=3
        )
        for snip in snippets:
            if (
                Path(snip.path).suffix.lower() in SOURCE_EXTENSIONS
                and "test" not in Path(snip.path).name.lower()
            ):
                _add_target(snip.path)
        for snip in snippets:
            if Path(snip.path).suffix.lower() in SOURCE_EXTENSIONS:
                _add_target(snip.path)

    # Support creating missing expected files if requested
    for exp in task.expected_files:
        rel = _validate_rel_path(root, exp)
        if rel and not (root / rel).exists():
            _add_target(rel)

    affected_tests_set: set[str] = set()
    for tf in ordered_targets[:5]:
        affected_tests_set.update(graph.get_blast_radius(tf).affected_tests)

    return SolveDiagnosis(
        target_files=ordered_targets[:5],
        baseline_test_command=test_cmd,
        baseline_test_output=baseline_output[-4000:],
        baseline_passed=baseline_passed,
        syntax_errors=syntax_errors,
        affected_tests=sorted(affected_tests_set),
    )


def _synthesize_single_file_patch(
    rel_path: str,
    original_code: str,
    context_bundle: str,
    client: ModelClient,
) -> str | None:
    """Ask the configured/local model client for a complete surgical fix of one file."""
    system_instruction = (
        "You are an autonomous principal software engineer. Fix ONLY the specific target file requested, "
        "making the smallest surgical change needed to satisfy the requirements and failing tests. "
        "Preserve existing module docstrings, imports, signatures, and unrelated code. "
        "Do NOT invent or copy functions that belong in other modules into this file. "
        "Return ONLY the complete updated file content inside a single ```python``` code block."
    )
    action_kind = "EXISTING FILE" if original_code else "NEW FILE TO CREATE"
    prompt = (
        f"### TARGET FILE: {rel_path} ({action_kind})\n"
        f"```\n{sanitize_code_context(original_code)}\n```\n\n"
        f"{context_bundle}\n"
        "Return only the complete fixed file content."
    )

    resp = client.generate(prompt=prompt, system_instruction=system_instruction, temperature=0.1)
    candidate = extract_code_block(resp.content, default="").rstrip()
    if not candidate:
        return None
    if (
        "def resolve_issue" in candidate
        and "def resolve_issue" not in original_code
        and "resolve_issue" not in context_bundle
    ):
        return None
    candidate_with_nl = candidate + "\n"
    if original_code and candidate_with_nl.strip() == original_code.strip():
        return None

    valid, err = _validate_generated_syntax(rel_path, candidate_with_nl)
    if not valid:
        logger.warning("Synthesized code for %s failed syntax check: %s", rel_path, err)
        return None

    orig_lines = original_code.splitlines() if original_code else []
    new_lines = candidate_with_nl.splitlines()
    from_file = "/dev/null" if not original_code else f"a/{rel_path}"
    to_file = f"b/{rel_path}"
    diff_lines = list(
        difflib.unified_diff(
            orig_lines,
            new_lines,
            fromfile=from_file,
            tofile=to_file,
            lineterm="",
        )
    )
    if not diff_lines:
        return None
    return "\n".join(diff_lines) + "\n"


def _build_context_bundle(
    task: TaskSpec,
    root: Path,
    diagnosis: SolveDiagnosis,
    guidance: list[str] | None,
) -> str:
    parts: list[str] = [f"### TASK:\n{task.title}\n{task.description}"]
    if task.constraints:
        parts.append("### CONSTRAINTS:\n" + "\n".join(f"- {c}" for c in task.constraints))
    if guidance:
        parts.append("### OPERATOR STEERING GUIDANCE:\n" + "\n".join(f"- {g}" for g in guidance))
    if diagnosis.syntax_errors:
        parts.append("### SYNTAX ERRORS:\n" + "\n".join(diagnosis.syntax_errors[:5]))
    if diagnosis.baseline_test_output and not diagnosis.baseline_passed:
        parts.append(
            f"### FAILING TEST OUTPUT:\n```\n{diagnosis.baseline_test_output[-2000:]}\n```"
        )
    if diagnosis.affected_tests:
        test_snippets: list[str] = []
        for t_rel in diagnosis.affected_tests[:2]:
            t_path = root / t_rel
            if t_path.is_file() and t_path.stat().st_size <= 8000:
                t_text = sanitize_code_context(t_path.read_text(encoding="utf-8", errors="replace"))
                test_snippets.append(f"# {t_rel}\n{t_text}")
        if test_snippets:
            parts.append("### RELEVANT TESTS:\n" + "\n\n".join(test_snippets))
    return "\n\n".join(parts)


def build_solve_plan(
    task: TaskSpec,
    repository_summary: dict[str, Any],
    model_client: ModelClient | None = None,
    guidance: list[str] | None = None,
) -> SolvePlanResult:
    """Diagnose repository defects and construct a Critic-checked executable PlanStep DAG."""
    if not task.repository:
        raise ValueError("Autonomous solve mode requires a valid repository path.")

    root = Path(task.repository).resolve()
    diagnosis = diagnose_repository_problem(task, root, repository_summary)
    client = model_client or get_model_client(provider=task.model_provider, model=task.model_name)

    synthesized_diff: str | None = None
    critic_approved = True
    critic_findings: list[str] = []

    use_model = model_client is not None or client.provider_name != "deterministic"
    if (
        use_model
        and diagnosis.target_files
        and (not diagnosis.baseline_passed or diagnosis.syntax_errors or not task.dry_run)
    ):
        context_bundle = _build_context_bundle(task, root, diagnosis, guidance)
        diff_chunks: list[str] = []
        for rel in diagnosis.target_files[:3]:
            target_path = root / rel
            orig_text = (
                target_path.read_text(encoding="utf-8", errors="replace")
                if target_path.is_file()
                else ""
            )
            file_diff = _synthesize_single_file_patch(rel, orig_text, context_bundle, client)
            if file_diff:
                diff_chunks.append(file_diff.rstrip("\n"))

        if diff_chunks:
            candidate_diff = "\n".join(diff_chunks) + "\n"
            dry_patch_res = PatchApplier(str(root), dry_run=True).apply_diff(candidate_diff)
            if dry_patch_res.applied or not dry_patch_res.error:
                review = review_diff(candidate_diff)
                critic_approved = review.approved
                critic_findings = [
                    f"[{f.severity}] {f.rule_id}: {f.description}" for f in review.findings
                ]
                if critic_approved:
                    synthesized_diff = candidate_diff
                else:
                    logger.warning("Security Critic blocked synthesized diff: %s", review.summary)
                    raise ValueError(
                        f"Policy violation: Security Critic rejected synthesized patch: {'; '.join(critic_findings)}"
                    )

    steps: list[PlanStep] = [
        PlanStep(
            id="understand",
            description=f"Diagnose task intent: {task.title}",
            tool=None,
            inputs={
                "title": task.title,
                "description": task.description,
                "constraints": task.constraints,
                "target_files": diagnosis.target_files,
                "baseline_passed": diagnosis.baseline_passed,
            },
            expected_outputs=["diagnosis", "target_files"],
            validation_criteria=["Target files contained inside workspace boundary."],
            success_criteria=["Target scope diagnosed."],
            depends_on=[],
            preconditions=["task_title_valid", "task_description_valid"],
            postconditions=["diagnosis_available"],
            status=StepStatus.PENDING,
            requires_approval=False,
        ),
        PlanStep(
            id="inspect",
            description="Inspect repository context and symbol dependencies.",
            tool="repository.inspect",
            inputs={"repository": task.repository, "query": task.title},
            expected_outputs=["repository_metadata", "relevant_snippets", "languages"],
            validation_criteria=["Repository context is bounded and accessible."],
            success_criteria=["Repository context is bounded and available."],
            depends_on=["understand"],
            preconditions=["workspace_directory_exists"],
            postconditions=["repository_summary_available"],
            status=StepStatus.PENDING,
            requires_approval=False,
        ),
    ]

    last_step_id = "inspect"
    is_real_mutation = not task.dry_run

    if synthesized_diff:
        steps.append(
            PlanStep(
                id="implement",
                description=f"Apply surgical unified patch targeting {len(diagnosis.target_files)} module(s).",
                tool="workspace.patch",
                inputs={
                    "repository": task.repository,
                    "diff": synthesized_diff,
                    "dry_run": task.dry_run,
                },
                expected_outputs=["applied", "modified_files", "file_hashes"],
                validation_criteria=[
                    "Unified diff satisfies PatchApplier boundary checks.",
                    "Diff cleared AST Security Critic review.",
                ],
                success_criteria=["Surgical patch applied atomically."],
                depends_on=[last_step_id],
                preconditions=["workspace_directory_exists", "approval_granted_if_required"],
                postconditions=["mutation_applied_or_previewed", "checksum_verified"],
                status=StepStatus.PENDING,
                requires_approval=is_real_mutation and not task.auto_approve,
            )
        )
        last_step_id = "implement"
    else:
        steps.append(
            PlanStep(
                id="implement",
                description="Execute bounded workspace mutation or dry-run plan.",
                tool="workspace.plan",
                inputs={
                    "repository": task.repository,
                    "dry_run": task.dry_run,
                    "kind": "write",
                    "path": "agent-plan.txt",
                    "content": f"# Plan: {task.title}\n\n{task.description}\n",
                },
                expected_outputs=["action_result", "mutation_status"],
                validation_criteria=["Action paths stay within workspace boundary."],
                success_criteria=["Actions are explicit and bounded."],
                depends_on=[last_step_id],
                preconditions=["workspace_directory_exists", "approval_granted_if_required"],
                postconditions=["mutation_applied_or_previewed", "checksum_verified"],
                status=StepStatus.PENDING,
                requires_approval=is_real_mutation and not task.auto_approve,
            )
        )
        last_step_id = "implement"

    if diagnosis.baseline_test_command and (task.run_tests or task.mode == "solve"):
        steps.append(
            PlanStep(
                id="test",
                description=f"Run repository test suite ({diagnosis.baseline_test_command}).",
                tool="command.run",
                inputs={
                    "repository": task.repository,
                    "command_id": diagnosis.baseline_test_command,
                    "timeout_seconds": 45.0,
                },
                expected_outputs=["exit_code", "stdout", "stderr"],
                validation_criteria=["Test runner exits cleanly with status 0."],
                success_criteria=["Zero test failures or regressions."],
                depends_on=[last_step_id],
                preconditions=["implementation_step_completed"],
                postconditions=["tests_passed"],
                status=StepStatus.PENDING,
                requires_approval=False,
            )
        )
        last_step_id = "test"

    verify_expected = sorted(
        {
            f
            for f in (list(task.expected_files) + diagnosis.target_files)
            if (root / f).exists() or f in task.expected_files
        }
    )
    steps.append(
        PlanStep(
            id="verify",
            description="Run independent deterministic checks.",
            tool="verification.run",
            inputs={"repository": task.repository, "expected_files": verify_expected},
            expected_outputs=["verification_evidence", "gate_status"],
            validation_criteria=["All verification gates evaluate to true."],
            success_criteria=["Mandatory checks pass."],
            depends_on=[last_step_id],
            preconditions=["implementation_step_completed"],
            postconditions=["independent_verification_passed"],
            status=StepStatus.PENDING,
            requires_approval=False,
        )
    )

    return SolvePlanResult(
        plan=steps,
        repository_summary=repository_summary,
        diagnosis=diagnosis,
        synthesized_diff=synthesized_diff,
        critic_approved=critic_approved,
        critic_findings=critic_findings,
    )
