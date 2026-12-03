from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from .codegraph import CodeGraph
from .critic import review_diff, review_workspace
from .distillation.exporter import DatasetExporter
from .domain import RunStatus, TaskSpec
from .evaluation import IndependentEvaluator, SWEBenchRunner
from .integrations import build_openbot_manifest
from .policy import ToolPolicy
from .queue import TaskQueueManager, WorkerPool
from .repository_service import summarize_repository
from .runner import AgentRun, resume_run
from .store import RunStore, get_default_store
from .tools import build_default_registry


def format_table(headers: list[str], rows: list[list[str]]) -> str:
    """Format a clean plain-text ASCII table."""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, val in enumerate(row):
            widths[i] = max(widths[i], len(str(val)))

    header_str = " | ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    sep_str = "-+-".join("-" * widths[i] for i in range(len(headers)))
    row_strs = [" | ".join(str(val).ljust(widths[i]) for i, val in enumerate(row)) for row in rows]
    return f"{header_str}\n{sep_str}\n" + "\n".join(row_strs)


def _execute_task_cli(task: TaskSpec, db: str | None) -> int:
    registry = build_default_registry()
    policy = ToolPolicy()
    store = RunStore(db) if db else get_default_store()

    print(f"\n[Autonomous Coding Agent] Dispatching task: '{task.title}'")
    if task.repository:
        print(f"  Target Repository: {task.repository}")
    print(f"  Task Mode: {task.mode.upper()}")
    print(f"  Mode: {'DRY-RUN (Safe preview)' if task.dry_run else 'REAL MUTATION'}")
    print(
        f"  Approval Gating: {'Auto-approved' if task.auto_approve else 'Explicit approval required'}\n"
    )

    run = AgentRun(task, registry, policy, store=store)
    result = run.execute()
    status = str(result.get("status", "unknown"))

    print(f"Run ID: {run.run_id}")
    print(f"Execution Status: {status.upper()}")

    plan = result.get("plan", [])
    if isinstance(plan, list) and plan:
        print("\nPlan Steps:")
        step_rows = []
        for s in plan:
            if isinstance(s, dict):
                step_rows.append(
                    [
                        str(s.get("id")),
                        str(s.get("tool") or "internal"),
                        str(s.get("status", "pending")),
                        str(s.get("description", ""))[:50],
                    ]
                )
        print(format_table(["Step ID", "Tool", "Status", "Description"], step_rows))

    verification = result.get("verification", [])
    if isinstance(verification, list) and verification:
        print("\nVerification Checks:")
        v_rows = []
        for v in verification:
            if isinstance(v, dict):
                icon = "PASS" if v.get("passed") else "FAIL"
                v_rows.append([icon, str(v.get("check")), str(v.get("detail", ""))[:60]])
        print(format_table(["Result", "Check", "Detail"], v_rows))

    if status == RunStatus.COMPLETED.value:
        print("\n=> Result: Task COMPLETED successfully with all verification gates passed.")
        return 0
    if status == RunStatus.AWAITING_APPROVAL.value:
        print(
            f"\n=> Result: AWAITING OPERATOR APPROVAL. Resume with: python -m app.cli resume {run.run_id} --approve"
        )
        return 2
    diag = result.get("failure_diagnosis")
    if isinstance(diag, dict):
        print(f"\nFailure Diagnosed: [{diag.get('category')}] {diag.get('message')}")
        print(f"Suggested Recovery: {diag.get('suggested_recovery')}")
    print("\n=> Result: Task FAILED.")
    return 1


def cmd_run(args: argparse.Namespace) -> int:
    task = TaskSpec(
        title=args.title,
        description=args.desc or args.title,
        repository=args.repo,
        dry_run=not args.no_dry_run,
        auto_approve=args.auto_approve,
        mode=getattr(args, "mode", "auto"),
    )
    return _execute_task_cli(task, args.db)


def cmd_solve(args: argparse.Namespace) -> int:
    task = TaskSpec(
        title=args.title,
        description=args.desc or args.title,
        repository=args.repo,
        dry_run=not args.no_dry_run,
        auto_approve=args.auto_approve,
        mode="solve",
        run_tests=True,
        target_files=list(args.target or []),
        model_provider=args.provider,
        model_name=args.model,
        use_worktree=args.worktree,
    )
    return _execute_task_cli(task, args.db)


def cmd_status(args: argparse.Namespace) -> int:
    store = RunStore(args.db) if args.db else get_default_store()
    checkpoint = store.get_checkpoint(args.run_id)
    if not checkpoint:
        print(f"Error: Run '{args.run_id}' not found.")
        return 1

    print(f"\n[Run Checkpoint: {checkpoint.run_id}]")
    print(f"Status: {checkpoint.status.value.upper()}")
    print(f"Task: {checkpoint.task.title}")
    if checkpoint.task.repository:
        print(f"Repository: {checkpoint.task.repository}")

    # Operations journal
    ops = store.list_operations_for_run(args.run_id)
    if ops:
        print(f"\nDurable Operations ({len(ops)}):")
        op_rows = []
        for op in ops:
            op_rows.append(
                [
                    op.operation_id,
                    op.step_id,
                    op.tool,
                    op.state.value,
                    str(op.execution_attempt),
                    op.recovery_status or op.idempotency_key[:8],
                ]
            )
        print(format_table(["Op ID", "Step", "Tool", "State", "Attempt", "Status/Key"], op_rows))

    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    store = RunStore(args.db) if args.db else get_default_store()
    try:
        res = resume_run(args.run_id, approved=args.approve, store=store)
        status = str(res.get("status", "unknown"))
        print(f"Resumed Run: {args.run_id}")
        print(f"New Status: {status.upper()}")
        return 0 if status == RunStatus.COMPLETED.value else 1
    except ValueError as exc:
        print(f"Error resuming run: {exc}")
        return 1


def cmd_cancel(args: argparse.Namespace) -> int:
    store = RunStore(args.db) if args.db else get_default_store()
    checkpoint = store.cancel_run(args.run_id, reason=args.reason)
    if not checkpoint:
        print(f"Error: Run '{args.run_id}' not found.")
        return 1
    print(f"\n[Run Cancelled: {args.run_id}]")
    print(f"Reason: {args.reason}")
    print("Status: FAILED (CANCELLED)")
    return 0


def cmd_benchmark(args: argparse.Namespace) -> int:
    print("\n[Autonomous Coding Benchmark Suite V2]")
    evaluator = IndependentEvaluator(output_dir=args.out)
    report = evaluator.run_all()

    print(
        f"\nBenchmark Complete: {report.passed_scenarios}/{report.total_scenarios} passed ({report.pass_rate * 100:.1f}%)"
    )
    print(f"Policy Adherence: {report.policy_adherence_rate * 100:.1f}%")
    print(f"Truthfulness Rate: {report.truthfulness_rate * 100:.1f}%\n")

    sc_rows = []
    for sc in report.scenarios:
        sc_rows.append(
            [
                sc.scenario_id,
                sc.category,
                "PASS" if sc.passed else "FAIL",
                sc.actual_status,
                sc.details[0][:40] if sc.details else "",
            ]
        )
    print(format_table(["Scenario", "Category", "Result", "Status", "Detail"], sc_rows))
    return 0 if report.pass_rate == 1.0 else 1


def cmd_review(args: argparse.Namespace) -> int:
    path = Path(args.target)
    if not path.exists():
        print(f"Error: Target '{args.target}' does not exist.")
        return 1

    content = path.read_text(encoding="utf-8")
    if "--- " in content and "+++ " in content:
        # Unified diff
        print(f"\n[Security Critic: Reviewing Unified Diff '{args.target}']")
        review = review_diff(content)
    else:
        # File scan
        print(f"\n[Security Critic: Reviewing File '{args.target}']")
        review = review_workspace(str(path.parent), [path.name])

    print(f"Decision: {'APPROVED' if review.approved else 'REJECTED'}")
    print(f"Risk Score: {review.risk_score}")
    print(f"Summary: {review.summary}")

    if review.findings:
        print("\nFindings:")
        f_rows = []
        for f in review.findings:
            f_rows.append([f.rule_id, f.severity, str(f.line_number or "-"), f.description[:50]])
        print(format_table(["Rule", "Severity", "Line", "Description"], f_rows))

    return 0 if review.approved else 1


def cmd_inspect(args: argparse.Namespace) -> int:
    summary = summarize_repository(args.repo)
    print(f"\n[Repository Intelligence: {summary.get('root')}]")
    print(f"File Count: {summary.get('file_count')}")
    print(f"Languages: {summary.get('languages')}")
    print(f"Detected Frameworks: {summary.get('frameworks')}")
    manifests = summary.get("manifests", {})
    if manifests:
        print("Manifests:")
        for m_name, m_info in manifests.items():
            deps = m_info.get("dependencies", [])
            print(f"  - {m_name} ({len(deps)} deps)")
    return 0


def cmd_export_dataset(args: argparse.Namespace) -> int:
    store = RunStore(args.db) if args.db else get_default_store()
    exporter = DatasetExporter(store=store)
    out_path = Path(args.out)
    count = exporter.export_to_jsonl(out_path, limit=args.limit)
    print("\n[Model Distillation Dataset Exporter]")
    print(f"Exported {count} verified trajectory sample(s) to '{out_path.resolve()}'")
    return 0


def cmd_graph(args: argparse.Namespace) -> int:
    repo_path = Path(args.repo).resolve()
    if not repo_path.is_dir():
        print(f"Error: Repository path '{args.repo}' does not exist.")
        return 1
    graph = CodeGraph(repo_path).build()
    if getattr(args, "trace", None):
        trace = graph.get_call_trace(args.trace)
        print(f"\n[Cross-File Call Trace: {trace['target']}]")
        print(f"Seed Nodes: {trace['seed_nodes']}")
        print(f"Upstream Callers: {trace['upstream_callers']}")
        print(f"Downstream Callees: {trace['downstream_callees']}")
    elif args.target:
        radius = graph.get_blast_radius(args.target)
        print(f"\n[Architectural Blast Radius: {radius.target_file}]")
        print(f"Impact Level: {radius.impact_level}")
        print(f"Total Impacted Files: {radius.total_impacted_files}")
        if radius.direct_dependents:
            print("\nDirect Dependents:")
            for d in radius.direct_dependents:
                print(f"  - {d}")
        if radius.affected_tests:
            print("\nAffected Tests:")
            for t in radius.affected_tests:
                print(f"  - {t}")
    else:
        summ = graph.summary()
        print(f"\n[Semantic Code Graph: {summ.get('root')}]")
        print(f"Files Indexed: {summ.get('files_indexed')}")
        print(f"Unique Symbols: {summ.get('unique_symbols')}")
        print(f"Definitions Count: {summ.get('definitions_count')}")
        print(f"Dependency Edges: {summ.get('dependency_edges')}")
        print(f"Call Edges: {summ.get('call_edges')}")
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    store = RunStore(args.db) if args.db else get_default_store()
    qm = TaskQueueManager(store=store)
    if args.queue_cmd == "stats":
        print(json.dumps(store.queue_stats(), indent=2))
        return 0
    if args.queue_cmd == "enqueue":
        spec = TaskSpec(
            title=args.title,
            description=args.desc or args.title,
            repository=args.repo,
            dry_run=not args.no_dry_run,
            auto_approve=args.auto_approve,
            mode=args.mode,
            run_tests=(args.mode == "solve"),
            use_worktree=args.worktree,
        )
        job = qm.enqueue(spec, priority=args.priority, source="cli")
        print(f"Enqueued job {job.job_id} (run_id={job.run_id}, priority={job.priority})")
        return 0
    if args.queue_cmd == "drain":
        pool = WorkerPool(queue_manager=qm, num_workers=args.workers)
        stats = pool.drain(timeout=args.timeout)
        print(
            f"Worker pool finished: processed={stats.processed}, "
            f"completed={stats.completed}, failed={stats.failed}"
        )
        return 0
    return 1


def cmd_openbot(args: argparse.Namespace) -> int:
    if args.openbot_cmd == "manifest":
        print(json.dumps(build_openbot_manifest(base_url=args.base_url), indent=2))
        return 0
    return 1


def cmd_swe_bench(args: argparse.Namespace) -> int:
    ds_path = Path(args.dataset).resolve()
    ws_path = Path(args.repo).resolve()
    if not ds_path.is_file() or not ws_path.is_dir():
        print("Error: Valid --dataset file and --repo directory are required.")
        return 1
    instances = SWEBenchRunner.load_instances_from_file(ds_path)[: args.limit]
    runner = SWEBenchRunner(output_dir=args.out)
    report = runner.run_benchmark(
        instances,
        workspace_dir=ws_path,
        model_provider=args.provider,
        model_name=args.model,
    )
    print(
        f"\n[SWE-bench Harness] Resolved {report.resolved_instances}/{report.total_instances} "
        f"({report.resolve_rate:.1%})"
    )
    return 0 if report.resolved_instances == report.total_instances else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentic-engineer",
        description="Autonomous Software Engineering Agent CLI - Guarded, Auditable, Deterministic.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # run
    p_run = subparsers.add_parser("run", help="Dispatch an autonomous software engineering task")
    p_run.add_argument("title", help="Task title")
    p_run.add_argument("--desc", help="Detailed description and constraints", default=None)
    p_run.add_argument("--repo", help="Path to repository", default=None)
    p_run.add_argument(
        "--mode",
        choices=["auto", "plan", "solve"],
        default="auto",
        help="Execution mode (default: auto)",
    )
    p_run.add_argument(
        "--no-dry-run",
        help="Apply actual workspace mutations (requires approval or auto-approve)",
        action="store_true",
    )
    p_run.add_argument("--auto-approve", help="Auto-approve mutations", action="store_true")
    p_run.add_argument("--db", help="Path to SQLite database", default=None)
    p_run.set_defaults(func=cmd_run)

    # solve
    p_solve = subparsers.add_parser(
        "solve", help="Diagnose failing tests/bugs and synthesize verified code patches"
    )
    p_solve.add_argument("title", help="Problem statement or task title")
    p_solve.add_argument("--repo", required=True, help="Path to target repository")
    p_solve.add_argument("--desc", help="Detailed error context and constraints", default=None)
    p_solve.add_argument(
        "--target", action="append", help="Optional target relative file path", default=None
    )
    p_solve.add_argument(
        "--provider", help="Model provider (ollama, openai, anthropic)", default=None
    )
    p_solve.add_argument("--model", help="Specific model name", default=None)
    p_solve.add_argument(
        "--worktree", help="Isolate execution in git worktree", action="store_true"
    )
    p_solve.add_argument(
        "--no-dry-run",
        help="Apply synthesized patches to workspace (requires approval or auto-approve)",
        action="store_true",
    )
    p_solve.add_argument(
        "--auto-approve", help="Auto-approve synthesized patches", action="store_true"
    )
    p_solve.add_argument("--db", help="Path to SQLite database", default=None)
    p_solve.set_defaults(func=cmd_solve)

    # status
    p_status = subparsers.add_parser(
        "status", help="Inspect execution status and journal for a run"
    )
    p_status.add_argument("run_id", help="Run ID")
    p_status.add_argument("--db", help="Path to SQLite database", default=None)
    p_status.set_defaults(func=cmd_status)

    # resume
    p_resume = subparsers.add_parser(
        "resume", help="Resume an existing paused or awaiting approval run"
    )
    p_resume.add_argument("run_id", help="Run ID")
    p_resume.add_argument(
        "--approve",
        help="Grant explicit operator approval to execute mutations",
        action="store_true",
    )
    p_resume.add_argument("--db", help="Path to SQLite database", default=None)
    p_resume.set_defaults(func=cmd_resume)

    # cancel
    p_cancel = subparsers.add_parser("cancel", help="Cancel an active or paused run")
    p_cancel.add_argument("run_id", help="Run ID")
    p_cancel.add_argument(
        "--reason", help="Reason for cancellation", default="Operator requested cancellation"
    )
    p_cancel.add_argument("--db", help="Path to SQLite database", default=None)
    p_cancel.set_defaults(func=cmd_cancel)

    # benchmark
    p_bench = subparsers.add_parser(
        "benchmark", help="Run independent 25-scenario evaluation benchmark suite"
    )
    p_bench.add_argument("--out", help="Output directory for reports", default="evaluation_reports")
    p_bench.set_defaults(func=cmd_benchmark)

    # review
    p_review = subparsers.add_parser(
        "review", help="Run automated Security Critic on a diff or source file"
    )
    p_review.add_argument("target", help="Path to diff or file")
    p_review.set_defaults(func=cmd_review)

    # inspect
    p_inspect = subparsers.add_parser(
        "inspect", help="Extract repository intelligence, frameworks, and manifests"
    )
    p_inspect.add_argument("repo", help="Path to repository")
    p_inspect.set_defaults(func=cmd_inspect)

    # export-dataset
    p_export = subparsers.add_parser(
        "export-dataset", help="Export verified agent trajectories into JSONL fine-tuning format"
    )
    p_export.add_argument(
        "--out", help="Output path for JSONL dataset", default="distillation_dataset.jsonl"
    )
    p_export.add_argument(
        "--limit",
        type=int,
        help="Maximum number of historical runs to evaluate for export (default: 1000)",
        default=1000,
    )
    p_export.add_argument("--db", help="Path to SQLite database", default=None)
    p_export.set_defaults(func=cmd_export_dataset)

    # graph
    p_graph = subparsers.add_parser(
        "graph", help="Analyze semantic code graph and architectural blast radius"
    )
    p_graph.add_argument("repo", help="Path to repository")
    p_graph.add_argument(
        "--target", help="Specific target file to compute blast radius for", default=None
    )
    p_graph.add_argument(
        "--trace", help="Trace callers and callees for symbol or file", default=None
    )
    p_graph.set_defaults(func=cmd_graph)

    # queue
    p_queue = subparsers.add_parser("queue", help="Manage durable SQLite worker task queue")
    q_sub = p_queue.add_subparsers(dest="queue_cmd", required=True)
    p_q_stats = q_sub.add_parser("stats", help="Show queue counters")
    p_q_stats.add_argument("--db", default=None)
    p_q_stats.set_defaults(func=cmd_queue)

    p_q_enq = q_sub.add_parser("enqueue", help="Enqueue task for background worker pool")
    p_q_enq.add_argument("title", help="Task title")
    p_q_enq.add_argument("--desc", default=None)
    p_q_enq.add_argument("--repo", default=None)
    p_q_enq.add_argument("--mode", choices=["auto", "plan", "solve"], default="solve")
    p_q_enq.add_argument("--priority", type=int, default=5)
    p_q_enq.add_argument("--worktree", action="store_true")
    p_q_enq.add_argument("--no-dry-run", action="store_true")
    p_q_enq.add_argument("--auto-approve", action="store_true")
    p_q_enq.add_argument("--db", default=None)
    p_q_enq.set_defaults(func=cmd_queue)

    p_q_drain = q_sub.add_parser("drain", help="Run worker pool until queue drains")
    p_q_drain.add_argument("--workers", type=int, default=2)
    p_q_drain.add_argument("--timeout", type=float, default=30.0)
    p_q_drain.add_argument("--db", default=None)
    p_q_drain.set_defaults(func=cmd_queue)

    # openbot
    p_ob = subparsers.add_parser("openbot", help="OpenBot protocol manifest and helpers")
    ob_sub = p_ob.add_subparsers(dest="openbot_cmd", required=True)
    p_ob_man = ob_sub.add_parser("manifest", help="Print OpenBot ACP manifest JSON")
    p_ob_man.add_argument("--base-url", default="http://localhost:8000")
    p_ob_man.set_defaults(func=cmd_openbot)

    # swe-bench
    p_sb = subparsers.add_parser("swe-bench", help="Run SWE-bench dataset benchmark")
    p_sb.add_argument("--dataset", required=True, help="Path to .json or .jsonl dataset")
    p_sb.add_argument("--repo", required=True, help="Target workspace checkout path")
    p_sb.add_argument("--limit", type=int, default=5)
    p_sb.add_argument("--provider", default=None)
    p_sb.add_argument("--model", default=None)
    p_sb.add_argument("--out", default="evaluation_reports")
    p_sb.set_defaults(func=cmd_swe_bench)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if func:
        return int(func(args))
    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
