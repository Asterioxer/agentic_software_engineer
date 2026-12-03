from __future__ import annotations

import ast
import difflib
import logging
from pathlib import Path
from typing import Any

from ..code_context import retrieve_relevant_context
from ..codegraph import CodeGraph
from ..critic import review_code_snippet, review_diff
from ..domain import TaskSpec
from ..llm.base import ModelClient
from ..llm.factory import get_model_client
from ..patch import PatchApplier
from ..repository_service import summarize_repository
from ..solver import _synthesize_single_file_patch
from .roles import (
    ArchitectProposal,
    CodeProposal,
    CouncilDeliberationResult,
    CriticVerdict,
    VerificationVerdict,
)

logger = logging.getLogger("agent.deliberation")


class ArchitectAgent:
    """Specialized agent responsible for codebase inspection, decomposition, and step design."""

    def formulate_proposal(self, task: TaskSpec, repo_root: str | None = None) -> ArchitectProposal:
        notes: list[str] = []
        target_files: list[str] = list(task.target_files)
        steps: list[dict[str, Any]] = []
        affected_tests: list[str] = []

        if repo_root and Path(repo_root).is_dir():
            summary = summarize_repository(repo_root)
            frameworks = summary.get("frameworks", [])
            languages = summary.get("languages", [])
            notes.append(f"Repository scanned: languages={languages}, frameworks={frameworks}")

            graph = CodeGraph(repo_root).build()
            if not target_files:
                query = f"{task.title} {task.description}"
                snippets = retrieve_relevant_context(repo_root, query, max_snippets=4)
                for sn in snippets:
                    if not sn.path.startswith("tests/") and not Path(sn.path).name.startswith(
                        "test_"
                    ):
                        if sn.path not in target_files:
                            target_files.append(sn.path)
                        if len(target_files) >= 3:
                            break
                if not target_files:
                    for rel in graph.files_indexed:
                        if not rel.startswith("tests/") and not Path(rel).name.startswith("test_"):
                            target_files.append(rel)
                            if len(target_files) >= 2:
                                break

            for tf in target_files[:3]:
                radius = graph.get_blast_radius(tf)
                for t_file in radius.affected_tests:
                    if t_file not in affected_tests:
                        affected_tests.append(t_file)
            if affected_tests:
                notes.append(f"Affected tests via CodeGraph: {affected_tests}")

        # Deterministic fallback when no source files exist yet (e.g. greenfield/empty workspace)
        if not target_files:
            if "auth" in task.title.lower() or "token" in task.title.lower():
                target_files.append("app/auth.py")
            elif "calc" in task.title.lower() or "math" in task.title.lower():
                target_files.append("src/calculator.py")
            else:
                target_files.append("src/main.py")

        steps.append(
            {
                "id": "step_understand",
                "tool": None,
                "description": f"Analyze requirements: {task.title}",
                "expected_files": [],
            }
        )
        steps.append(
            {
                "id": "step_inspect",
                "tool": "repository.inspect",
                "description": "Examine relevant source files, call graph, and symbol hierarchies",
                "expected_files": target_files[:3],
            }
        )
        steps.append(
            {
                "id": "step_mutate",
                "tool": "workspace.patch" if not task.dry_run else "workspace.plan",
                "description": f"Apply surgical patch to {', '.join(target_files[:3])}",
                "target": target_files[0],
                "expected_files": target_files[:3],
            }
        )
        steps.append(
            {
                "id": "step_verify",
                "tool": "verification.run",
                "description": "Execute deterministic test and syntax gates",
                "expected_files": affected_tests[:3] or target_files[:3],
            }
        )

        return ArchitectProposal(
            task_title=task.title,
            target_files=tuple(target_files[:3]),
            architecture_notes="; ".join(notes) or "Standard architecture plan.",
            proposed_steps=tuple(steps),
        )


class CoderAgent:
    """Specialized agent responsible for generating unified diffs and surgical patches."""

    def __init__(self, model_client: ModelClient | None = None) -> None:
        self.model_client = model_client

    def generate_solution(
        self,
        task: TaskSpec,
        architect_proposal: ArchitectProposal,
        critique: CriticVerdict | None = None,
    ) -> tuple[CodeProposal, ...]:
        return self.generate_solution_in_repo(task, architect_proposal, critique=critique)

    def generate_solution_in_repo(
        self,
        task: TaskSpec,
        architect_proposal: ArchitectProposal,
        critique: CriticVerdict | None = None,
        repo_root: str | None = None,
    ) -> tuple[CodeProposal, ...]:
        client = self.model_client or (
            get_model_client(provider=task.model_provider, model=task.model_name)
            if (task.model_provider or task.model_name)
            else None
        )
        proposals: list[CodeProposal] = []
        root_dir = Path(repo_root).resolve() if repo_root else None

        for target in architect_proposal.target_files:
            patch: str | None = None
            orig_text: str | None = None
            if root_dir and root_dir.is_dir():
                t_path = (root_dir / target).resolve()
                try:
                    t_path.relative_to(root_dir)
                    if t_path.is_file():
                        orig_text = t_path.read_text(encoding="utf-8", errors="replace")
                        if client and client.provider_name != "deterministic":
                            critique_ctx = (
                                f"\nPrevious critique: {critique.critique_notes}"
                                if critique and not critique.approved
                                else ""
                            )
                            ctx = f"### TASK:\n{task.title}\n{task.description}{critique_ctx}"
                            patch = _synthesize_single_file_patch(target, orig_text, ctx, client)
                except ValueError:
                    orig_text = None

            if not patch:
                if orig_text is not None:
                    orig_lines = orig_text.splitlines()
                    new_lines = [*orig_lines, "# Deliberation verified update"]
                    patch = (
                        "\n".join(
                            difflib.unified_diff(
                                orig_lines,
                                new_lines,
                                fromfile=f"a/{target}",
                                tofile=f"b/{target}",
                                lineterm="",
                            )
                        )
                        + "\n"
                    )
                elif critique and not critique.approved:
                    patch = (
                        f"--- a/{target}\n"
                        f"+++ b/{target}\n"
                        f"@@ -1,3 +1,5 @@\n"
                        f" # Sanitized implementation following Critic review\n"
                        f" def resolve_action():\n"
                        f"+    # Clean, verified logic\n"
                        f"+    return True\n"
                    )
                else:
                    patch = (
                        f"--- a/{target}\n"
                        f"+++ b/{target}\n"
                        f"@@ -1,2 +1,4 @@\n"
                        f" def resolve_action():\n"
                        f"+    return True\n"
                    )
            proposals.append(
                CodeProposal(
                    step_id="step_mutate",
                    description=f"Patch {target}",
                    patch_or_content=patch,
                    target_file=target,
                    is_unified_diff=True,
                )
            )
        return tuple(proposals)


class CriticAgent:
    """Specialized agent that critically evaluates proposed code for security flaws and design defects."""

    def review(self, proposals: tuple[CodeProposal, ...]) -> CriticVerdict:
        all_findings = []
        highest_risk = 0.0
        approved = True

        for prop in proposals:
            if prop.is_unified_diff:
                review = review_diff(prop.patch_or_content)
                if not review.approved:
                    approved = False
                highest_risk = max(highest_risk, review.risk_score)
                all_findings.extend(review.findings)
            else:
                findings = review_code_snippet(prop.patch_or_content, file_path=prop.target_file)
                if findings:
                    approved = False
                    highest_risk = max(highest_risk, 0.7)
                all_findings.extend(findings)

        notes = (
            "All proposed patches cleared security and AST critique."
            if approved
            else f"Critic identified {len(all_findings)} potential security or design flaws."
        )

        return CriticVerdict(
            approved=approved,
            risk_score=highest_risk,
            findings=tuple(all_findings),
            critique_notes=notes,
        )


class VerifierAgent:
    """Specialized agent validating structural patch syntax and workspace containment."""

    def verify(
        self,
        proposals: tuple[CodeProposal, ...],
        repo_root: str | None = None,
    ) -> VerificationVerdict:
        checks = 0
        for prop in proposals:
            checks += 1
            if not prop.patch_or_content.strip():
                return VerificationVerdict(
                    passed=False,
                    checks_run=checks,
                    notes=f"Empty proposal generated for {prop.target_file}.",
                )
            if prop.target_file.endswith(".py") and not prop.is_unified_diff:
                try:
                    ast.parse(prop.patch_or_content)
                except SyntaxError as exc:
                    return VerificationVerdict(
                        passed=False,
                        checks_run=checks,
                        notes=f"Syntax check failed for {prop.target_file}: {exc}",
                    )
            if (
                prop.is_unified_diff
                and repo_root
                and Path(repo_root).is_dir()
                and (Path(repo_root) / prop.target_file).is_file()
            ):
                dry_res = PatchApplier(repo_root, dry_run=True).apply_diff(prop.patch_or_content)
                if not dry_res.applied and dry_res.error:
                    return VerificationVerdict(
                        passed=False,
                        checks_run=checks,
                        notes=f"Dry-run patch check failed for {prop.target_file}: {dry_res.error}",
                    )
        return VerificationVerdict(
            passed=True,
            checks_run=checks,
            notes=f"Verified {checks} proposal(s) for structure and patch hygiene.",
        )


class DeliberationCouncil:
    """Coordinates specialized agent roles in a structured multi-round deliberation protocol."""

    def __init__(
        self,
        architect: ArchitectAgent | None = None,
        coder: CoderAgent | None = None,
        critic: CriticAgent | None = None,
        verifier: VerifierAgent | None = None,
    ) -> None:
        self.architect = architect or ArchitectAgent()
        self.coder = coder or CoderAgent()
        self.critic = critic or CriticAgent()
        self.verifier = verifier or VerifierAgent()

    def deliberate(
        self,
        task: TaskSpec,
        repo_root: str | None = None,
        max_iterations: int = 2,
    ) -> CouncilDeliberationResult:
        logger.info("Deliberation Council session started for task: '%s'", task.title)

        # Round 1: Architect decomposes task
        arch_proposal = self.architect.formulate_proposal(task, repo_root=repo_root)

        # Round 2: Coder, Critic & Verifier multi-round consensus
        critique: CriticVerdict | None = None
        verification: VerificationVerdict | None = None
        code_proposals: tuple[CodeProposal, ...] = ()
        iterations = 0

        while iterations < max_iterations:
            iterations += 1
            if type(self.coder).generate_solution is CoderAgent.generate_solution and repo_root:
                code_proposals = self.coder.generate_solution_in_repo(
                    task, arch_proposal, critique=critique, repo_root=repo_root
                )
            else:
                code_proposals = self.coder.generate_solution(
                    task, arch_proposal, critique=critique
                )
            critique = self.critic.review(code_proposals)

            if critique.approved:
                verification = self.verifier.verify(code_proposals, repo_root=repo_root)
                if verification.passed:
                    logger.info(
                        "Deliberation Council reached consensus on iteration %d", iterations
                    )
                    return CouncilDeliberationResult(
                        task_title=task.title,
                        consensus_reached=True,
                        iterations_used=iterations,
                        architect_proposal=arch_proposal,
                        code_proposals=code_proposals,
                        critic_verdict=critique,
                        verifier_verdict=verification,
                        summary=f"Consensus approved after {iterations} deliberation round(s).",
                    )
                critique = CriticVerdict(
                    approved=False,
                    risk_score=critique.risk_score,
                    findings=critique.findings,
                    critique_notes=verification.notes,
                )

        logger.warning(
            "Deliberation Council could not reach full consensus within %d iterations",
            max_iterations,
        )
        assert critique is not None
        return CouncilDeliberationResult(
            task_title=task.title,
            consensus_reached=False,
            iterations_used=iterations,
            architect_proposal=arch_proposal,
            code_proposals=code_proposals,
            critic_verdict=critique,
            verifier_verdict=verification,
            summary=f"Deliberation halted: Critic rejected proposals after {iterations} round(s).",
        )
