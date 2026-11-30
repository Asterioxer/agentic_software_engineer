from __future__ import annotations

import ast
import json
import re
import tomllib
from datetime import UTC, datetime
from pathlib import Path

from .domain import VerificationResult


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def verify_syntax(target: Path, step_id: str | None = None) -> VerificationResult | None:
    """Validate language syntax for supported structured file formats."""
    suffix = target.suffix.lower()
    ts = _utc_now_iso()
    try:
        content = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return VerificationResult(
            check=f"encoding:{target.name}",
            passed=False,
            detail=f"File {target.name} is not valid UTF-8 text.",
            step_id=step_id,
            category="syntax",
            expected="UTF-8 encoded text",
            actual="UnicodeDecodeError",
            timestamp=ts,
        )
    except OSError as exc:
        return VerificationResult(
            check=f"read:{target.name}",
            passed=False,
            detail=f"Failed to read {target.name}: {exc}",
            step_id=step_id,
            category="filesystem",
            expected="Readable file",
            actual=str(exc),
            timestamp=ts,
        )

    if suffix == ".py":
        try:
            ast.parse(content, filename=str(target))
            return VerificationResult(
                check=f"syntax:{target.name}",
                passed=True,
                detail=f"Python AST syntax validation passed for {target.name}.",
                step_id=step_id,
                category="syntax",
                expected="Valid Python syntax",
                actual="AST parsed successfully",
                timestamp=ts,
            )
        except SyntaxError as exc:
            return VerificationResult(
                check=f"syntax:{target.name}",
                passed=False,
                detail=f"Syntax error in {target.name} (line {exc.lineno}): {exc.msg}",
                step_id=step_id,
                category="syntax",
                expected="Valid Python syntax",
                actual=f"SyntaxError at line {exc.lineno}: {exc.msg}",
                timestamp=ts,
            )

    if suffix == ".json":
        try:
            json.loads(content)
            return VerificationResult(
                check=f"syntax:{target.name}",
                passed=True,
                detail=f"JSON syntax validation passed for {target.name}.",
                step_id=step_id,
                category="syntax",
                expected="Valid JSON syntax",
                actual="JSON decoded successfully",
                timestamp=ts,
            )
        except json.JSONDecodeError as exc:
            return VerificationResult(
                check=f"syntax:{target.name}",
                passed=False,
                detail=f"JSON decode error in {target.name} (line {exc.lineno}): {exc.msg}",
                step_id=step_id,
                category="syntax",
                expected="Valid JSON syntax",
                actual=f"JSONDecodeError at line {exc.lineno}: {exc.msg}",
                timestamp=ts,
            )

    if suffix == ".toml":
        try:
            tomllib.loads(content)
            return VerificationResult(
                check=f"syntax:{target.name}",
                passed=True,
                detail=f"TOML syntax validation passed for {target.name}.",
                step_id=step_id,
                category="syntax",
                expected="Valid TOML syntax",
                actual="TOML decoded successfully",
                timestamp=ts,
            )
        except tomllib.TOMLDecodeError as exc:
            return VerificationResult(
                check=f"syntax:{target.name}",
                passed=False,
                detail=f"TOML decode error in {target.name}: {exc}",
                step_id=step_id,
                category="syntax",
                expected="Valid TOML syntax",
                actual=f"TOMLDecodeError: {exc}",
                timestamp=ts,
            )

    if suffix in {".js", ".jsx", ".ts", ".tsx"}:
        # Verify balanced structural delimiters outside string literals and comments
        stack: list[str] = []
        pairs = {"(": ")", "[": "]", "{": "}"}
        closing = {")": "(", "]": "[", "}": "{"}
        in_str: str | None = None
        escaped = False
        i = 0
        length = len(content)
        syntax_err: str | None = None
        while i < length:
            ch = content[i]
            nxt = content[i + 1] if i + 1 < length else ""
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == in_str:
                    in_str = None
                i += 1
                continue
            if ch == "/" and nxt == "/":
                nl = content.find("\n", i)
                i = length if nl == -1 else nl + 1
                continue
            if ch == "/" and nxt == "*":
                end_blk = content.find("*/", i + 2)
                if end_blk == -1:
                    syntax_err = "Unterminated block comment /*"
                    break
                i = end_blk + 2
                continue
            if ch in ("'", '"', "`"):
                in_str = ch
            elif ch in pairs:
                stack.append(ch)
            elif ch in closing:
                if not stack or stack[-1] != closing[ch]:
                    syntax_err = f"Unmatched closing '{ch}'"
                    break
                stack.pop()
            i += 1
        if not syntax_err and in_str and in_str != "`":
            syntax_err = f"Unterminated string literal ({in_str})"
        elif not syntax_err and stack:
            syntax_err = f"Unclosed delimiter '{stack[-1]}'"

        return VerificationResult(
            check=f"syntax:{target.name}",
            passed=syntax_err is None,
            detail=(
                f"JS/TS structural syntax validation passed for {target.name}."
                if syntax_err is None
                else f"Syntax error in {target.name}: {syntax_err}"
            ),
            step_id=step_id,
            category="syntax",
            expected="Valid balanced JS/TS structure",
            actual="Balanced syntax" if syntax_err is None else syntax_err,
            timestamp=ts,
        )

    return None


def verify_proof_of_test(target: Path, step_id: str | None = None) -> VerificationResult | None:
    """Verify that a test file contains actual, executable test definitions."""
    name = target.name.lower()
    ts = _utc_now_iso()
    is_js_test = any(
        name.endswith(ext)
        for ext in (".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.tsx", ".spec.js")
    )
    is_py_test = name.startswith("test_") or name.endswith("_test.py")
    if not (is_py_test or is_js_test):
        return None

    try:
        content = target.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None

    test_count = 0
    if is_py_test:
        try:
            tree = ast.parse(content, filename=str(target))
        except SyntaxError:
            # Syntax issues will be caught by verify_syntax
            return None
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name.startswith("test_")
            ) or (isinstance(node, ast.ClassDef) and node.name.startswith("Test")):
                test_count += 1
    else:
        test_count = len(re.findall(r"\b(?:it|test)\s*\(", content))

    if test_count == 0:
        return VerificationResult(
            check=f"proof_of_test:{target.name}",
            passed=False,
            detail=f"Test file {target.name} contains no test definitions (test_* functions or Test* classes).",
            step_id=step_id,
            category="tests",
            expected=">=1 executable test function",
            actual="0 test definitions found",
            timestamp=ts,
        )

    return VerificationResult(
        check=f"proof_of_test:{target.name}",
        passed=True,
        detail=f"Test file {target.name} contains {test_count} verified test definition(s).",
        step_id=step_id,
        category="tests",
        expected=">=1 executable test function",
        actual=f"{test_count} test definition(s) discovered",
        timestamp=ts,
    )


def verify_security_critic(target: Path, step_id: str | None = None) -> VerificationResult | None:
    """Run automated security critic rules against code files."""
    if target.suffix.lower() not in (".py", ".js", ".ts", ".tsx", ".jsx"):
        return None

    ts = _utc_now_iso()
    from .critic import review_code_snippet

    try:
        content = target.read_text(encoding="utf-8")
        findings = review_code_snippet(content, file_path=target.name)
    except (OSError, ValueError):
        return None

    critical_or_high = [f for f in findings if f.severity in ("CRITICAL", "HIGH")]
    if critical_or_high:
        reasons = "; ".join(f"[{f.rule_id}] {f.description}" for f in critical_or_high[:2])
        return VerificationResult(
            check=f"security_critic:{target.name}",
            passed=False,
            detail=f"Security critic rejected {target.name}: {reasons}",
            step_id=step_id,
            category="security",
            expected="0 critical or high security findings",
            actual=f"{len(critical_or_high)} security issue(s) detected",
            timestamp=ts,
        )
    return VerificationResult(
        check=f"security_critic:{target.name}",
        passed=True,
        detail=f"Security critic passed for {target.name}.",
        step_id=step_id,
        category="security",
        expected="0 critical or high security findings",
        actual="Clean (0 security violations)",
        timestamp=ts,
    )


def verify_workspace(
    root: str, expected_files: list[str], step_id: str | None = None
) -> list[VerificationResult]:
    """Execute multi-stage workspace verification: existence, boundary, syntax, proof-of-test, and security."""
    base = Path(root).resolve()
    results: list[VerificationResult] = []
    ts = _utc_now_iso()

    for relative in expected_files:
        target = (base / relative).resolve()
        safe = target == base or base in target.parents

        if not safe:
            results.append(
                VerificationResult(
                    check=f"file:{relative}",
                    passed=False,
                    detail=f"Expected file '{relative}' escapes the workspace root boundary.",
                    step_id=step_id,
                    category="filesystem",
                    expected="File within workspace boundary",
                    actual="Escapes workspace root",
                    timestamp=ts,
                )
            )
            continue

        if not target.exists():
            results.append(
                VerificationResult(
                    check=f"file:{relative}",
                    passed=False,
                    detail=f"Expected file '{relative}' is missing from the workspace.",
                    step_id=step_id,
                    category="filesystem",
                    expected="File exists in workspace",
                    actual="File absent",
                    timestamp=ts,
                )
            )
            continue

        results.append(
            VerificationResult(
                check=f"file:{relative}",
                passed=True,
                detail=f"Expected file '{relative}' exists inside workspace.",
                step_id=step_id,
                category="filesystem",
                expected="File exists in workspace",
                actual="File confirmed on disk",
                timestamp=ts,
            )
        )

        if target.is_file():
            syntax_check = verify_syntax(target, step_id=step_id)
            if syntax_check:
                results.append(syntax_check)

            test_check = verify_proof_of_test(target, step_id=step_id)
            if test_check:
                results.append(test_check)

            critic_check = verify_security_critic(target, step_id=step_id)
            if critic_check:
                results.append(critic_check)

    return results
