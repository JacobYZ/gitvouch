"""Command-line interface for gitvouch."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .guard import (
    DEFAULT_RECEIPT_PATH,
    install_hook,
    lock_guard,
    run_claude_stop_hook,
    run_guard,
    unlock_guard,
)
from .ops import (
    GitvouchError,
    add_blocker,
    add_evidence,
    add_milestone,
    collect_status,
    create_task,
    init_repo,
    resolve_blocker,
    review_memory,
    run_evidence_command,
    transition_task,
)
from .verifier import validate_repository


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gitvouch",
        description=(
            "Zero-daemon, Git-native acceptance-criteria locking, evidence-gated verification, "
            "and durable repo memory for AI coding agents."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--repo",
        default=None,
        help="Path to the repository root (default: current directory).",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize .gitvouch/ contract and AGENTS.md block.")
    p_init.add_argument("--name", help="Project name (defaults to directory name).")
    p_init.add_argument(
        "--profile",
        choices=["general", "application", "infrastructure", "migration"],
        default="application",
    )
    p_init.add_argument("--mode", choices=["full", "control", "memory"], default="full")
    p_init.add_argument("--milestone", default="Initial Milestone", help="Title for M-001.")
    p_init.add_argument("--warn-after-days", type=int, default=14)
    p_init.add_argument("--force", action="store_true")

    # milestone
    p_ms = sub.add_parser("milestone", help="Manage milestones.")
    ms_sub = p_ms.add_subparsers(dest="ms_cmd", required=True)
    p_ms_add = ms_sub.add_parser("add", help="Create a new milestone.")
    p_ms_add.add_argument("--title", required=True)
    p_ms_add.add_argument("--description", default="")
    p_ms_add.add_argument(
        "--status",
        choices=["planned", "active", "completed", "cancelled"],
        default="planned",
    )

    # task
    p_task = sub.add_parser("task", help="Create, transition, block, and verify tasks.")
    t_sub = p_task.add_subparsers(dest="task_cmd", required=True)

    p_t_new = t_sub.add_parser("new", help="Create a new proposed task with acceptance criteria.")
    p_t_new.add_argument("--title", required=True)
    p_t_new.add_argument("--scope", required=True)
    p_t_new.add_argument("--milestone", default="M-001")
    p_t_new.add_argument("--weight", type=int, default=1)
    p_t_new.add_argument("--owner", action="append", dest="owners")
    p_t_new.add_argument("--dep", action="append", dest="dependencies")
    p_t_new.add_argument(
        "--criterion",
        action="append",
        dest="criteria",
        required=True,
        help="Acceptance criterion description (repeatable).",
    )
    p_t_new.add_argument("--max-age-days", type=int, default=None)
    p_t_new.add_argument("--actor", default=None)

    for cmd_name, help_text in (
        ("ready", "Lock acceptance criteria snapshot and transition proposed -> ready."),
        ("start", "Transition ready -> in_progress."),
        ("implement", "Transition in_progress -> implemented."),
        ("verifying", "Transition implemented -> verifying."),
        ("cancel", "Transition task -> cancelled."),
        ("supersede", "Transition task -> superseded."),
    ):
        p_tr = t_sub.add_parser(cmd_name, help=help_text)
        p_tr.add_argument("task_id")
        p_tr.add_argument("--actor", default=None)

    p_t_ver = t_sub.add_parser(
        "verify",
        help="Evidence-gated transition to verified (refuses without valid passing proof for every criterion).",
    )
    p_t_ver.add_argument("task_id")
    p_t_ver.add_argument("--evidence", action="append", dest="evidence_ids")
    p_t_ver.add_argument("--actor", default=None)

    p_t_blk = t_sub.add_parser(
        "block", help="Record an active blocker preventing forward transitions."
    )
    p_t_blk.add_argument("task_id")
    p_t_blk.add_argument("--id", required=True, dest="blocker_id", help="Blocker ID, e.g. B-001")
    p_t_blk.add_argument("--summary", required=True)
    p_t_blk.add_argument("--actor", default=None)

    p_t_unblk = t_sub.add_parser("unblock", help="Resolve an active blocker.")
    p_t_unblk.add_argument("task_id")
    p_t_unblk.add_argument("--id", required=True, dest="blocker_id")
    p_t_unblk.add_argument("--resolution", required=True)
    p_t_unblk.add_argument("--actor", default=None)

    # evidence
    p_ev = sub.add_parser("evidence", help="Capture or record verification evidence.")
    ev_sub = p_ev.add_subparsers(dest="ev_cmd", required=True)

    p_ev_run = ev_sub.add_parser(
        "run",
        help="Execute a command and record pass/fail evidence with git commit + SHA-256 digest.",
    )
    p_ev_run.add_argument("task_id")
    p_ev_run.add_argument("--criterion", required=True, dest="criterion_id")
    p_ev_run.add_argument("--cmd", required=True)
    p_ev_run.add_argument("--collector", default=None)
    p_ev_run.add_argument("--expires-days", type=int, default=None)
    p_ev_run.add_argument("--timeout", type=int, default=300)

    p_ev_add = ev_sub.add_parser("add", help="Record external/CI verification evidence manually.")
    p_ev_add.add_argument("task_id")
    p_ev_add.add_argument("--criterion", required=True, dest="criterion_id")
    p_ev_add.add_argument("--result", choices=["pass", "fail", "inconclusive"], required=True)
    p_ev_add.add_argument("--summary", required=True)
    p_ev_add.add_argument("--commit", default=None)
    p_ev_add.add_argument("--cmd", default=None)
    p_ev_add.add_argument("--ci-job", default=None)
    p_ev_add.add_argument("--url", default=None)
    p_ev_add.add_argument("--sha256", default=None)
    p_ev_add.add_argument("--collector", default=None)
    p_ev_add.add_argument("--expires-days", type=int, default=None)
    p_ev_add.add_argument("--not-applicable", action="store_true")

    # memory
    p_mem = sub.add_parser("memory", help="Update durable repository memory atomically.")
    mem_sub = p_mem.add_subparsers(dest="mem_cmd", required=True)
    p_mem_rev = mem_sub.add_parser(
        "review",
        help="Stamp last_reviewed across state_snapshot.json, current_state.md, and operation_log.md.",
    )
    p_mem_rev.add_argument("--note", required=True, help="What was actually re-verified.")
    p_mem_rev.add_argument("--basis", default=None, help="Evidence basis for freshness.")

    # status
    p_stat = sub.add_parser(
        "status", help="Display progress, verification debt, and task coverage."
    )
    p_stat.add_argument("--json", action="store_true", dest="as_json")

    # check
    p_chk = sub.add_parser("check", help="Run full offline deterministic contract validation.")
    p_chk.add_argument("--strict-warnings", action="store_true")
    p_chk.add_argument("--json", action="store_true", dest="as_json")

    # guard
    p_guard = sub.add_parser(
        "guard",
        help="Zero-config protection against silent test/contract edits plus verification command execution.",
    )
    p_guard.add_argument(
        "guard_action",
        nargs="?",
        choices=["run", "lock", "unlock"],
        default="run",
        help="Optional action: run (default), lock (.gitvouch/guard.json), or unlock.",
    )
    p_guard.add_argument(
        "--repo",
        default=argparse.SUPPRESS,
        help="Path to the repository root (default: current directory).",
    )
    mode_group = p_guard.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--lock",
        action="store_true",
        help="Snapshot protected files matching --protect into .gitvouch/guard.json.",
    )
    mode_group.add_argument(
        "--unlock",
        action="store_true",
        help="Remove .gitvouch/guard.json lockfile.",
    )
    p_guard.add_argument(
        "--protect",
        action="append",
        dest="patterns",
        help="Repo-relative glob pattern to protect (repeatable, e.g. 'tests/**').",
    )
    p_guard.add_argument(
        "--cmd",
        action="append",
        dest="commands",
        help="Verification command to execute after tamper check passes (repeatable).",
    )
    p_guard.add_argument(
        "--base",
        default="HEAD",
        help="Git baseline ref when .gitvouch/guard.json is absent (default: HEAD).",
    )
    p_guard.add_argument(
        "--allow-added",
        action="store_true",
        default=None,
        help="Allow creating new files matching --protect patterns (still blocks edits/deletes).",
    )
    p_guard.add_argument(
        "--allow-empty",
        action="store_true",
        help="Do not fail if --protect matches zero baseline files.",
    )
    p_guard.add_argument(
        "--save-receipt",
        action="store_true",
        help=f"Write structured JSON receipt to {DEFAULT_RECEIPT_PATH.as_posix()}.",
    )
    p_guard.add_argument(
        "--receipt",
        default=None,
        help="Write structured JSON receipt to a custom path.",
    )
    p_guard.add_argument("--actor", default=None)
    p_guard.add_argument("--timeout", type=int, default=300)
    p_guard.add_argument("--json", action="store_true", dest="as_json")

    # hook
    p_hook = sub.add_parser("hook", help="Integrate gitvouch with Claude Code or Git hooks.")
    hook_sub = p_hook.add_subparsers(dest="hook_cmd", required=True)

    p_hook_stop = hook_sub.add_parser(
        "claude-stop",
        help="Claude Code Stop hook handler (reads stdin JSON, blocks turn with JSON reason on failure).",
    )
    p_hook_stop.add_argument("--repo", default=argparse.SUPPRESS)
    p_hook_stop.add_argument("--protect", action="append", dest="patterns")
    p_hook_stop.add_argument("--cmd", action="append", dest="commands")
    p_hook_stop.add_argument("--base", default="HEAD")
    p_hook_stop.add_argument("--allow-added", action="store_true", default=None)
    p_hook_stop.add_argument("--allow-empty", action="store_true")
    p_hook_stop.add_argument("--max-blocks", type=int, default=3)
    p_hook_stop.add_argument(
        "--once",
        action="store_true",
        help="Allow stop immediately when stdin JSON has stop_hook_active=true.",
    )
    p_hook_stop.add_argument("--timeout", type=int, default=300)

    p_hook_inst = hook_sub.add_parser(
        "install",
        help="Install a Claude Code Stop hook (.claude/settings.json) or Git pre-commit hook.",
    )
    p_hook_inst.add_argument("--repo", default=argparse.SUPPRESS)
    p_hook_inst.add_argument("--target", choices=["claude", "pre-commit"], required=True)
    p_hook_inst.add_argument("--protect", action="append", dest="patterns")
    p_hook_inst.add_argument("--cmd", action="append", dest="commands")
    p_hook_inst.add_argument("--base", default=None)
    p_hook_inst.add_argument("--allow-added", action="store_true")
    p_hook_inst.add_argument("--max-blocks", type=int, default=3)
    p_hook_inst.add_argument("--force", action="store_true")

    return parser


def _print_status(status: dict[str, Any]) -> None:
    prog = status["progress"]
    eligible = prog["eligible_weight"]
    impl_pct = (100.0 * prog["implemented_weight"] / eligible) if eligible else 0.0
    ver_pct = (100.0 * prog["verified_weight"] / eligible) if eligible else 0.0
    print(f"Project: {status['project_name']} ({status['profile']})")
    print(
        f"Contract: {'PASS' if status['valid'] else 'FAIL'} "
        f"(failures={status['failure_count']}, warnings={status['warning_count']})"
    )
    if status["memory_age_days"] is not None:
        print(f"Memory age: {status['memory_age_days']} day(s) since last review")
    print(
        f"Progress: implemented={impl_pct:.1f}% ({prog['implemented_weight']}/{eligible}) | "
        f"verified={ver_pct:.1f}% ({prog['verified_weight']}/{eligible}) | "
        f"verification_debt={prog['verification_debt_weight']}"
    )
    if status["tasks"]:
        print("\nTasks:")
        for t in status["tasks"]:
            blk = f" BLOCKED({','.join(t['active_blockers'])})" if t["blocked"] else ""
            print(
                f"  {t['id']} [{t['state']:<11}] w={t['weight']} "
                f"evidence={t['criteria_verified']}/{t['criteria_total']}{blk}  {t['title']}"
            )


def _print_guard(receipt: dict[str, Any], detailed_commands: list[dict[str, Any]]) -> None:
    passed = receipt["overall_result"] == "pass"
    header = "gitvouch guard PASSED" if passed else "gitvouch guard FAILED"
    print(
        f"{header} (baseline: {receipt['baseline_source']}, "
        f"protected={receipt['protected_file_count']})"
    )
    if receipt["violations"]:
        print(f"Tamper check FAILED across {len(receipt['violations'])} violation(s):")
        for item in receipt["violations"]:
            print(f"  - [{item['kind']}] {item['path']}: {item['detail']}")
        print("Verification commands skipped due to tamper violation.")
        return

    if receipt["protected_file_count"] > 0 or receipt["protected_patterns"]:
        print("  - [PASS] tamper check: 0 violation(s)")
    for cmd in detailed_commands:
        tag = "PASS" if cmd["result"] == "pass" else "FAIL"
        print(f"  - [{tag}] {cmd['command']} (exit={cmd['exit_code']}, {cmd['duration_ms']}ms)")
        if cmd["result"] != "pass" and cmd["output_tail"]:
            for line in cmd["output_tail"].splitlines():
                print(f"      {line}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    explicit_repo = args.repo
    root = Path(explicit_repo or ".").resolve()

    try:
        if args.command == "init":
            cfg = init_repo(
                root,
                project_name=args.name,
                profile=args.profile,
                mode=args.mode,
                milestone_title=args.milestone,
                warn_after_days=args.warn_after_days,
                force=args.force,
            )
            print(f"Initialized gitvouch for '{cfg['project_name']}' (mode={args.mode}).")
            print("Run 'gitvouch check' to verify the contract.")
            return 0

        if args.command == "milestone" and args.ms_cmd == "add":
            ms = add_milestone(
                root, title=args.title, description=args.description, status=args.status
            )
            print(f"Created milestone {ms['id']}: {ms['title']} ({ms['status']})")
            return 0

        if args.command == "task":
            if args.task_cmd == "new":
                task = create_task(
                    root,
                    title=args.title,
                    scope=args.scope,
                    criteria=args.criteria,
                    milestone_id=args.milestone,
                    weight=args.weight,
                    owners=args.owners,
                    dependencies=args.dependencies,
                    max_age_days=args.max_age_days,
                    actor=args.actor,
                )
                print(
                    f"Created {task['id']} ({task['state']}, "
                    f"{len(task['acceptance_criteria'])} criteria): {task['title']}"
                )
                return 0
            if args.task_cmd == "block":
                add_blocker(root, args.task_id, args.blocker_id, args.summary, actor=args.actor)
                print(f"Blocked {args.task_id} with {args.blocker_id}.")
                return 0
            if args.task_cmd == "unblock":
                resolve_blocker(
                    root, args.task_id, args.blocker_id, args.resolution, actor=args.actor
                )
                print(f"Resolved blocker {args.blocker_id} on {args.task_id}.")
                return 0
            state_map = {
                "ready": "ready",
                "start": "in_progress",
                "implement": "implemented",
                "verifying": "verifying",
                "verify": "verified",
                "cancel": "cancelled",
                "supersede": "superseded",
            }
            target = state_map[args.task_cmd]
            task = transition_task(
                root,
                args.task_id,
                target,
                evidence_ids=getattr(args, "evidence_ids", None),
                actor=args.actor,
            )
            print(f"{task['id']} -> {task['state']}")
            return 0

        if args.command == "evidence":
            if args.ev_cmd == "run":
                rec, code = run_evidence_command(
                    root,
                    task_id=args.task_id,
                    criterion_id=args.criterion_id,
                    command=args.cmd,
                    collector=args.collector,
                    expires_days=args.expires_days,
                    timeout=args.timeout,
                )
                print(
                    f"Recorded {rec['id']} for {rec['task_id']}/{rec['criterion_id']}: "
                    f"result={rec['result']} (exit={code})"
                )
                return 0 if code == 0 else 1
            if args.ev_cmd == "add":
                prov: dict[str, Any] = {}
                if args.commit:
                    prov["commit"] = args.commit
                if args.cmd:
                    prov["command"] = args.cmd
                if args.ci_job:
                    prov["ci_job"] = args.ci_job
                if args.url:
                    prov["url"] = args.url
                if args.sha256:
                    prov["artifact_sha256"] = args.sha256
                rec = add_evidence(
                    root,
                    task_id=args.task_id,
                    criterion_id=args.criterion_id,
                    result=args.result,
                    summary=args.summary,
                    provenance=prov,
                    collector=args.collector,
                    applicable=not args.not_applicable,
                    expires_days=args.expires_days,
                )
                print(
                    f"Recorded {rec['id']} for {rec['task_id']}/{rec['criterion_id']}: "
                    f"result={rec['result']}"
                )
                return 0

        if args.command == "memory" and args.mem_cmd == "review":
            res = review_memory(root, note=args.note, basis=args.basis)
            print(f"Updated memory review date to {res['last_reviewed']}.")
            return 0

        if args.command == "status":
            status = collect_status(root)
            if args.as_json:
                print(json.dumps(status, ensure_ascii=False, indent=2))
            else:
                _print_status(status)
            return 0 if status["valid"] else 1

        if args.command == "check":
            report = validate_repository(root)
            payload = {
                "ok": report.ok and (not args.strict_warnings or not report.warnings),
                "failures": report.failures,
                "warnings": report.warnings,
                "progress": report.progress,
                "memory_age_days": report.memory_age_days,
            }
            if args.as_json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                for warning in report.warnings:
                    print(f"WARNING: {warning}")
                if report.failures:
                    print("gitvouch check FAILED:")
                    for failure in report.failures:
                        print(f"  - {failure}")
                else:
                    prog = report.progress
                    eligible = prog["eligible_weight"]
                    impl_pct = (100.0 * prog["implemented_weight"] / eligible) if eligible else 0.0
                    ver_pct = (100.0 * prog["verified_weight"] / eligible) if eligible else 0.0
                    print("gitvouch check PASSED.")
                    print(
                        f"Progress: implemented={impl_pct:.1f}%, verified={ver_pct:.1f}%, "
                        f"verification_debt={prog['verification_debt_weight']}."
                    )
            if not report.ok:
                return 1
            if args.strict_warnings and report.warnings:
                return 1
            return 0

        if args.command == "guard":
            if args.guard_action == "lock" and args.unlock:
                raise GitvouchError("Cannot combine 'lock' with --unlock.")
            if args.guard_action == "unlock" and args.lock:
                raise GitvouchError("Cannot combine 'unlock' with --lock.")

            if args.unlock or args.guard_action == "unlock":
                removed = unlock_guard(root)
                if args.as_json:
                    print(json.dumps({"unlocked": removed}))
                elif removed:
                    print("Removed .gitvouch/guard.json.")
                else:
                    print("No .gitvouch/guard.json lockfile present.")
                return 0

            if args.lock or args.guard_action == "lock":
                lock = lock_guard(
                    root,
                    patterns=args.patterns or [],
                    commands=args.commands,
                    allow_added=bool(args.allow_added),
                    allow_empty=args.allow_empty,
                    actor=args.actor,
                )
                if args.as_json:
                    print(json.dumps(lock, ensure_ascii=False, indent=2))
                else:
                    print(
                        f"Locked {len(lock['files'])} protected file(s) in .gitvouch/guard.json "
                        f"(sha256: {lock['manifest_sha256'][:12]})."
                    )
                    print("Run 'gitvouch guard' to verify integrity and commands.")
                return 0

            receipt_target: Path | None = None
            if args.receipt:
                receipt_target = Path(args.receipt)
                if not receipt_target.is_absolute():
                    receipt_target = (root / receipt_target).resolve()
            elif args.save_receipt:
                receipt_target = root / DEFAULT_RECEIPT_PATH

            receipt, code, detailed = run_guard(
                root,
                patterns=args.patterns,
                commands=args.commands,
                base_ref=args.base,
                allow_added=args.allow_added,
                allow_empty=args.allow_empty,
                timeout=args.timeout,
                receipt_path=receipt_target,
            )
            if args.as_json:
                print(json.dumps(receipt, ensure_ascii=False, indent=2))
            else:
                _print_guard(receipt, detailed)
            return code

        if args.command == "hook":
            if args.hook_cmd == "claude-stop":
                stdin_text = "" if sys.stdin.isatty() else sys.stdin.read()
                explicit_root = Path(explicit_repo).resolve() if explicit_repo else None
                code, output = run_claude_stop_hook(
                    explicit_root,
                    stdin_text=stdin_text,
                    patterns=args.patterns,
                    commands=args.commands,
                    base_ref=args.base,
                    allow_added=args.allow_added,
                    allow_empty=args.allow_empty,
                    max_blocks=args.max_blocks,
                    once=args.once,
                    timeout=args.timeout,
                )
                if output:
                    print(output)
                return code

            if args.hook_cmd == "install":
                installed_path = install_hook(
                    root,
                    target=args.target,
                    patterns=args.patterns,
                    commands=args.commands,
                    base_ref=args.base,
                    allow_added=args.allow_added,
                    max_blocks=args.max_blocks,
                    force=args.force,
                )
                print(f"Installed {args.target} hook at {installed_path}.")
                return 0

        parser.print_help()
        return 2
    except GitvouchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
