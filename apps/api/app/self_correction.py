from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .code_context import IGNORED_DIRS
from .codegraph import CodeGraph
from .critic import review_diff
from .domain import FailureCategory
from .llm.base import ModelClient
from .llm.factory import get_model_client
from .llm.repair import repair_code

logger = logging.getLogger("agent.self_correction")


@dataclass
class StrategyAttempt:
    strategy_id: str
    failure_signature: str
    category: str
    target_file: str | None
    proposed_fix_hash: str
    attempt_number: int
    timestamp: str


@dataclass
class CorrectionPlan:
    category: FailureCategory
    target_file: str | None
    explanation: str
    proposed_code: str | None
    risk_score: float
    approved: bool
    is_loop: bool = False
    rejection_reason: str | None = None


class SelfCorrectionEngine:
    """Disciplined autonomous debugging, failure classification, and repair loop.

    Enforces:
    - Multi-category failure classification (syntax, dependency, test, type, runtime, regression)
    - Anti-cycling detection: prevents repeating identical failed repair strategies
    - Security critic gating on all proposed code corrections
    - Bounded retry tracking
    """

    def __init__(
        self,
        max_strategy_repeats: int = 1,
        model_client: ModelClient | None = None,
    ) -> None:
        self.max_strategy_repeats = max_strategy_repeats
        self.model_client = model_client
        self._history: list[StrategyAttempt] = []

    @staticmethod
    def compute_failure_signature(
        category: str, check_or_msg: str, target_file: str | None = None
    ) -> str:
        """Deterministic fingerprint of a failure."""
        stabilized = re.sub(r"\bin \d+\.\d+s\b", "", check_or_msg.strip().lower())
        normalized = f"{category.strip().lower()}::{stabilized}::{target_file or 'none'}"
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]

    def is_cycling(self, failure_signature: str, proposed_fix: str) -> bool:
        """Detect whether this exact repair fix has already been attempted for this failure signature."""
        fix_hash = hashlib.sha256(proposed_fix.encode("utf-8")).hexdigest()[:16]
        matches = [
            att
            for att in self._history
            if att.failure_signature == failure_signature and att.proposed_fix_hash == fix_hash
        ]
        return len(matches) >= self.max_strategy_repeats

    def record_attempt(
        self,
        failure_signature: str,
        category: str,
        target_file: str | None,
        proposed_fix: str,
    ) -> StrategyAttempt:
        fix_hash = hashlib.sha256(proposed_fix.encode("utf-8")).hexdigest()[:16]
        prior_count = sum(1 for att in self._history if att.failure_signature == failure_signature)
        attempt = StrategyAttempt(
            strategy_id=f"strat_{len(self._history) + 1}",
            failure_signature=failure_signature,
            category=category,
            target_file=target_file,
            proposed_fix_hash=fix_hash,
            attempt_number=prior_count + 1,
            timestamp=datetime.now(UTC).isoformat(),
        )
        self._history.append(attempt)
        return attempt

    def classify_detailed_failure(
        self, error_message: str, check_name: str = ""
    ) -> FailureCategory:
        """Classify failure into specific operational failure categories."""
        msg = f"{check_name} {error_message}".lower()

        if "syntaxerror" in msg or "invalid syntax" in msg or "syntax:" in msg:
            return FailureCategory.SYNTAX_ERROR
        if "modulenotfounderror" in msg or "no module named" in msg or "importerror" in msg:
            return FailureCategory.DEPENDENCY_MISSING
        if "policy violation" in msg or "not allowlisted" in msg or "forbidden" in msg:
            return FailureCategory.POLICY_VIOLATION
        if (
            "approval invalidated" in msg
            or "fingerprint mismatch" in msg
            or "approval mismatch" in msg
        ):
            return FailureCategory.APPROVAL_INVALIDATED
        if "strategy loop" in msg or "cycling detected" in msg:
            return FailureCategory.STRATEGY_LOOP
        if "cancelled" in msg:
            return FailureCategory.CANCELLED
        if "timed out" in msg or "timeout" in msg:
            return FailureCategory.TIMEOUT
        if "assertionerror" in msg or "failed test" in msg or "proof_of_test" in msg:
            return FailureCategory.VALIDATION_FAILURE
        return FailureCategory.EXECUTION_ERROR

    def _resolve_target_path(self, root_path: Path, target_file: str) -> tuple[str, Path] | None:
        candidate = (root_path / target_file).resolve()
        try:
            rel = candidate.relative_to(root_path).as_posix()
        except ValueError:
            return None
        if candidate.exists() and candidate.is_file():
            return rel, candidate

        # Fallback: locate nested file by basename (e.g. from check 'syntax:pricing.py')
        target_name = Path(target_file).name
        for found in root_path.rglob(target_name):
            if not found.is_file():
                continue
            if any(part in IGNORED_DIRS for part in found.parts):
                continue
            resolved = found.resolve()
            try:
                rel = resolved.relative_to(root_path).as_posix()
                return rel, resolved
            except ValueError:
                continue
        return None

    _CONFIG_BASENAMES = frozenset(
        {
            "pyproject.toml",
            "pytest.ini",
            "setup.cfg",
            "package.json",
            "package-lock.json",
            "tsconfig.json",
        }
    )

    def _infer_target_from_trace(
        self,
        root_path: Path,
        combined_trace: str,
        category: FailureCategory,
        candidate_targets: list[str] | None = None,
    ) -> str | None:
        matches = re.findall(r"([\w./\\-]+\.(?:py|json|toml|ts|tsx|js|jsx))", combined_trace)
        non_test_sources: list[str] = []
        test_files: list[str] = []
        config_files: list[str] = []

        for match_str in matches:
            norm = match_str.replace("\\", "/").lstrip("./")
            pair = self._resolve_target_path(root_path, norm)
            if not pair:
                continue
            rel = pair[0]
            base_name = Path(rel).name.lower()
            if base_name.startswith("test_") or rel.startswith("tests/") or ".test." in base_name:
                if rel not in test_files:
                    test_files.append(rel)
            elif base_name in self._CONFIG_BASENAMES or rel.endswith((".toml", ".json")):
                if rel not in config_files:
                    config_files.append(rel)
            elif rel not in non_test_sources:
                non_test_sources.append(rel)

        # Prefer non-test source files mentioned directly (last frame is deepest call site)
        if non_test_sources:
            return non_test_sources[-1]

        # When only a test file appears (e.g. pytest.raises failure inside test_*.py), map via CodeGraph
        if test_files and category != FailureCategory.SYNTAX_ERROR:
            try:
                graph = CodeGraph(str(root_path)).build()
                trace_tokens = set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", combined_trace))
                file_symbols: dict[str, set[str]] = {}
                for sym_name, nodes in graph.definitions.items():
                    for sym_node in nodes:
                        file_symbols.setdefault(sym_node.file_path, set()).add(sym_name)

                candidate_pool: list[str] = []
                for tf in test_files:
                    for dep in sorted(graph.file_dependencies.get(tf, set())):
                        if dep not in candidate_pool:
                            candidate_pool.append(dep)
                for cand in candidate_targets or []:
                    pair = self._resolve_target_path(root_path, cand)
                    if pair and pair[0] not in candidate_pool:
                        candidate_pool.append(pair[0])

                best_rel: str | None = None
                best_score = -1
                for cand_rel in candidate_pool:
                    sym_names = file_symbols.get(cand_rel, set())
                    score = len(sym_names & trace_tokens)
                    if score > best_score:
                        best_score = score
                        best_rel = cand_rel
                if best_rel:
                    return best_rel
            except OSError:
                pass

        for cand in candidate_targets or []:
            pair = self._resolve_target_path(root_path, cand)
            if pair:
                return pair[0]

        if category == FailureCategory.SYNTAX_ERROR and config_files:
            return config_files[0]
        return test_files[0] if test_files else None

    def generate_corrective_plan(
        self,
        failing_check: str,
        error_detail: str,
        workspace_root: str | Path | None = None,
        test_output: str = "",
        guidance: list[str] | None = None,
        candidate_targets: list[str] | None = None,
    ) -> CorrectionPlan:
        """Diagnose failure, extract target file, synthesize repair, check for loops and security."""
        category = self.classify_detailed_failure(error_detail, failing_check)

        # Extract target file from check name (e.g. 'syntax:main.py', 'file:test_api.py')
        target_file: str | None = None
        if ":" in failing_check:
            parts = failing_check.split(":", 1)
            candidate_name = parts[1].strip()
            if not candidate_name.startswith(("git.", "python.", "npm.", "node.")):
                target_file = candidate_name

        if not target_file and workspace_root:
            combined_trace = f"{error_detail}\n{test_output}"
            target_file = self._infer_target_from_trace(
                Path(workspace_root).resolve(),
                combined_trace,
                category,
                candidate_targets=candidate_targets,
            )

        failure_sig = self.compute_failure_signature(category.value, error_detail, target_file)

        # If missing target file or unrepairable category, exit early
        if not target_file or not workspace_root:
            return CorrectionPlan(
                category=category,
                target_file=target_file,
                explanation=f"Cannot autonomously repair: {error_detail}",
                proposed_code=None,
                risk_score=0.0,
                approved=False,
                is_loop=False,
                rejection_reason="No target source file could be resolved for autonomous repair.",
            )

        root_path = Path(workspace_root).resolve()
        resolved_pair = self._resolve_target_path(root_path, target_file)
        if not resolved_pair:
            return CorrectionPlan(
                category=category,
                target_file=target_file,
                explanation=f"Target file '{target_file}' not found in workspace.",
                proposed_code=None,
                risk_score=0.0,
                approved=False,
                is_loop=False,
                rejection_reason=f"Target file '{target_file}' does not exist on disk.",
            )
        target_file, target_path = resolved_pair
        failure_sig = self.compute_failure_signature(category.value, error_detail, target_file)

        try:
            original_code = target_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return CorrectionPlan(
                category=category,
                target_file=target_file,
                explanation=f"Failed to read target file: {exc}",
                proposed_code=None,
                risk_score=0.0,
                approved=False,
                is_loop=False,
                rejection_reason=str(exc),
            )

        enriched_error = error_detail
        if guidance:
            enriched_error += "\n\nOperator guidance:\n" + "\n".join(f"- {g}" for g in guidance)

        # Synthesize repair using configured/local model client
        repair_res = repair_code(
            broken_code=original_code,
            error_message=enriched_error,
            test_output=test_output,
            model_client=self.model_client or get_model_client(),
        )

        proposed_code = repair_res.repaired_code
        if not repair_res.syntax_valid:
            return CorrectionPlan(
                category=FailureCategory.SYNTAX_ERROR,
                target_file=target_file,
                explanation=f"Synthesized repair failed syntax validation: {repair_res.error}",
                proposed_code=proposed_code,
                risk_score=0.5,
                approved=False,
                is_loop=False,
                rejection_reason=f"Invalid syntax in synthesized repair: {repair_res.error}",
            )

        # Check for Strategy Looping (Anti-Cycling)
        if self.is_cycling(failure_sig, proposed_code):
            logger.warning(
                "Strategy loop detected for failure %s on %s. Refusing to repeat identical repair.",
                failure_sig,
                target_file,
            )
            return CorrectionPlan(
                category=FailureCategory.STRATEGY_LOOP,
                target_file=target_file,
                explanation="Strategy loop detected: agent attempted the exact same code repair strategy repeatedly.",
                proposed_code=None,
                risk_score=0.0,
                approved=False,
                is_loop=True,
                rejection_reason="Anti-cycling safety gate blocked identical repeated repair strategy.",
            )

        # Record this strategy attempt
        self.record_attempt(failure_sig, category.value, target_file, proposed_code)

        # Security Critic Review of proposed change
        # Create synthetic diff with added lines prefixed by +
        diff_lines = "\n".join(f"+{line}" for line in proposed_code.splitlines())
        diff_text = f"--- a/{target_file}\n+++ b/{target_file}\n@@ -0,0 +1,{len(proposed_code.splitlines())} @@\n{diff_lines}\n"
        review = review_diff(diff_text)

        if not review.approved:
            logger.warning(
                "Security critic rejected proposed self-correction for %s (risk: %.1f): %s",
                target_file,
                review.risk_score,
                review.summary,
            )
            return CorrectionPlan(
                category=category,
                target_file=target_file,
                explanation=f"Proposed fix rejected by Security Critic: {review.summary}",
                proposed_code=proposed_code,
                risk_score=review.risk_score,
                approved=False,
                is_loop=False,
                rejection_reason=f"Security Critic rejection (risk: {review.risk_score})",
            )

        return CorrectionPlan(
            category=category,
            target_file=target_file,
            explanation=repair_res.explanation,
            proposed_code=proposed_code,
            risk_score=review.risk_score,
            approved=True,
            is_loop=False,
        )
