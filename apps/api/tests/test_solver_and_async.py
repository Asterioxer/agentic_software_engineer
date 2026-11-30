from __future__ import annotations

import subprocess
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.cli import main as cli_main
from app.domain import PlanStep, RunStatus, StepStatus, TaskSpec
from app.llm.base import ModelClient, ModelResponse, ModelUsage
from app.main import app
from app.policy import ToolPolicy
from app.repository_service import summarize_repository
from app.runner import AgentRun, resume_run
from app.solver import build_solve_plan, diagnose_repository_problem
from app.store import RunStore
from app.tools import build_default_registry
from app.verification import verify_proof_of_test, verify_syntax


class _MockCodingClient(ModelClient):
    def __init__(self, code_output: str) -> None:
        self._code_output = code_output

    @property
    def provider_name(self) -> str:
        return "mock_coder"

    @property
    def model_name(self) -> str:
        return "mock-coder-v1"

    def generate(
        self,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4096,
    ) -> ModelResponse:
        return ModelResponse(
            content=f"```python\n{self._code_output}\n```",
            usage=ModelUsage(prompt_tokens=10, completion_tokens=20, total_tokens=30),
            model=self.model_name,
        )

    async def generate_stream(
        self,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 4096,
    ) -> AsyncGenerator[str, None]:
        yield self.generate(prompt, system_instruction, temperature, max_tokens).content


def test_workspace_patch_toctou_diff_key_extraction(tmp_path: Path) -> None:
    target = tmp_path / "calc.py"
    target.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    diff = (
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a, b):\n"
        "-    return a - b\n"
        "+    return a + b\n"
    )
    store = RunStore(str(tmp_path / "toctou_patch.db"))
    task = TaskSpec(
        title="Fix add",
        description="Fix subtraction bug",
        repository=str(tmp_path),
        dry_run=False,
        auto_approve=False,
    )
    run = AgentRun(task, build_default_registry(), ToolPolicy(), store=store)
    run.checkpoint.plan = [
        PlanStep(
            id="patch_calc",
            description="Patch calc.py",
            tool="workspace.patch",
            inputs={"repository": str(tmp_path), "diff": diff, "dry_run": False},
            requires_approval=True,
            status=StepStatus.PENDING,
        )
    ]
    res = run.execute()
    assert res["status"] == RunStatus.AWAITING_APPROVAL.value

    cp = store.get_checkpoint(run.run_id)
    assert cp is not None
    assert cp.approval_request is not None
    assert cp.approval_request.proposed_diff_hash is not None
    assert cp.approval_request.target_files == ["calc.py"]

    # Mutate calc.py externally after approval was requested -> TOCTOU must abort!
    target.write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="TOCTOU"):
        resume_run(run.run_id, approved=True, store=store)


def test_command_run_failure_is_not_swallowed(tmp_path: Path) -> None:
    (tmp_path / "test_fail.py").write_text(
        "def test_always_fails():\n    assert 1 == 2\n", encoding="utf-8"
    )
    store = RunStore(str(tmp_path / "cmd_fail.db"))
    task = TaskSpec(
        title="Run failing test suite",
        description="Verify failing command.run propagates failure",
        repository=str(tmp_path),
        dry_run=True,
        max_retries=0,
    )
    run = AgentRun(task, build_default_registry(), ToolPolicy(), store=store)
    run.checkpoint.plan = [
        PlanStep(
            id="test_step",
            description="Execute pytest",
            tool="command.run",
            inputs={"repository": str(tmp_path), "command_id": "python.tests"},
            status=StepStatus.PENDING,
        )
    ]
    res = run.execute()
    assert res["status"] == RunStatus.FAILED.value
    assert run.checkpoint.plan[0].status == StepStatus.FAILED


def test_autonomous_solver_diagnoses_and_solves_end_to_end(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='mini'\nversion='0.1.0'\ndependencies=['pytest']\n", encoding="utf-8"
    )
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "math_ops.py").write_text(
        "def divide_safe(a: float, b: float) -> float:\n    return a / b\n", encoding="utf-8"
    )
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_math_ops.py").write_text(
        "from pkg.math_ops import divide_safe\n\n"
        "def test_divide_zero():\n    assert divide_safe(10.0, 0.0) == 0.0\n",
        encoding="utf-8",
    )

    fixed_code = (
        "def divide_safe(a: float, b: float) -> float:\n"
        "    if b == 0:\n"
        "        return 0.0\n"
        "    return a / b"
    )
    task = TaskSpec(
        title="Fix divide_safe zero handling",
        description="Return 0.0 when divisor b is 0 in pkg/math_ops.py",
        repository=str(tmp_path),
        dry_run=False,
        auto_approve=False,
        mode="solve",
        run_tests=True,
    )
    summary = summarize_repository(str(tmp_path))
    diag = diagnose_repository_problem(task, tmp_path, summary)
    assert diag.baseline_passed is False
    assert "pkg/math_ops.py" in diag.target_files
    assert "tests/test_math_ops.py" in diag.affected_tests

    solve_res = build_solve_plan(task, summary, model_client=_MockCodingClient(fixed_code))
    assert solve_res.critic_approved is True
    assert solve_res.synthesized_diff is not None

    with (
        patch("app.planner.get_model_client", create=True),
        patch("app.solver.get_model_client", return_value=_MockCodingClient(fixed_code)),
    ):
        store = RunStore(str(tmp_path / "solve_e2e.db"))
        run = AgentRun(task, build_default_registry(), ToolPolicy(), store=store)
        p1 = run.execute()
        assert p1["status"] == RunStatus.AWAITING_APPROVAL.value

        resumed = resume_run(run.run_id, approved=True, store=store)
        assert resumed["status"] == RunStatus.COMPLETED.value
        assert "if b == 0:" in (pkg / "math_ops.py").read_text(encoding="utf-8")


def test_solver_blocks_critic_rejected_patch(tmp_path: Path) -> None:
    src = tmp_path / "unsafe.py"
    src.write_text("def run(x):\n    return x\n", encoding="utf-8")

    task = TaskSpec(
        title="Update unsafe.py",
        description="Modify unsafe.py",
        repository=str(tmp_path),
        target_files=["unsafe.py"],
        dry_run=False,
        mode="solve",
    )
    summary = summarize_repository(str(tmp_path))
    insecure_client = _MockCodingClient("def run(x):\n    return eval(x)\n")
    with pytest.raises(ValueError, match="Security Critic rejected"):
        build_solve_plan(task, summary, model_client=insecure_client)


def test_worktree_isolated_execution_preserves_main_tree(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=str(tmp_path), check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "t@t.local"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
    )
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=str(tmp_path), check=True, capture_output=True
    )

    store = RunStore(str(tmp_path / "wt.db"))
    task = TaskSpec(
        title="Write plan in worktree",
        description="Create agent plan inside git worktree",
        repository=str(tmp_path),
        dry_run=False,
        auto_approve=True,
        use_worktree=True,
    )
    run = AgentRun(task, build_default_registry(), ToolPolicy(), store=store)
    res = run.execute()
    assert res["status"] == RunStatus.COMPLETED.value
    assert res["worktree_path"] is not None
    assert not (tmp_path / "agent-plan.txt").exists()
    assert (Path(str(res["worktree_path"])) / "agent-plan.txt").exists()


def test_api_async_run_deliberate_and_websocket_steer_persistence(tmp_path: Path) -> None:
    (tmp_path / "service.py").write_text("def ok(): return True\n", encoding="utf-8")
    client = TestClient(app)

    # Async execution endpoint returns 202 with run_id immediately
    async_resp = client.post(
        "/api/v1/runs/async",
        json={
            "task": {
                "title": "Async dry run",
                "description": "Test live async background run",
                "repository": str(tmp_path),
                "dry_run": True,
            }
        },
    )
    assert async_resp.status_code == 202
    run_id = async_resp.json()["run_id"]

    # Poll briefly until background task settles cleanly
    final_status = "intake"
    for _ in range(30):
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        final_status = detail["status"]
        if final_status == "completed":
            break
        time.sleep(0.1)
    assert final_status == "completed"

    # WebSocket steering persists operator guidance onto checkpoint
    with client.websocket_connect(f"/api/v1/ws/runs/{run_id}") as ws:
        ws.send_json({"action": "steer", "guidance": "Always keep strict typing"})
        for _ in range(10):
            msg = ws.receive_json()
            if msg.get("action") == "steer":
                break
    updated = client.get(f"/api/v1/runs/{run_id}").json()
    assert "Always keep strict typing" in updated["operator_guidance"]

    # Deliberation response aligns with Next.js dashboard schema
    delib_resp = client.post(
        "/api/v1/deliberate",
        json={
            "task": {
                "title": "Build auth service",
                "description": "Token guard",
                "repository": str(tmp_path),
            }
        },
    )
    assert delib_resp.status_code == 200
    d_json = delib_resp.json()
    assert "rounds_taken" in d_json
    assert "critic_risk_score" in d_json
    assert "critic_findings" in d_json
    assert all("expected_files" in st for st in d_json["steps"])


def test_cli_solve_and_js_ts_verification(tmp_path: Path) -> None:
    ts_ok = tmp_path / "widget.test.ts"
    ts_ok.write_text(
        'describe("ok", () => { it("works", () => { return 1; }); });\n', encoding="utf-8"
    )
    ts_bad = tmp_path / "broken.ts"
    ts_bad.write_text("export function broken() { return (1 + 2; }\n", encoding="utf-8")

    ok_syn = verify_syntax(ts_ok)
    assert ok_syn is not None and ok_syn.passed is True
    bad_syn = verify_syntax(ts_bad)
    assert bad_syn is not None and bad_syn.passed is False

    pot = verify_proof_of_test(ts_ok)
    assert pot is not None and pot.passed is True

    # Dry-run on workspace with broken syntax truthfully reports failure (exit code 1)
    rc_bad = cli_main(
        [
            "solve",
            "Inspect TS repo",
            "--repo",
            str(tmp_path),
            "--db",
            str(tmp_path / "cli_solve.db"),
        ]
    )
    assert rc_bad == 1

    # On clean TS file, solve verification completes cleanly (exit code 0)
    ts_bad.unlink()
    rc_ok = cli_main(
        [
            "solve",
            "Inspect clean TS repo",
            "--repo",
            str(tmp_path),
            "--db",
            str(tmp_path / "cli_solve_ok.db"),
        ]
    )
    assert rc_ok == 0
