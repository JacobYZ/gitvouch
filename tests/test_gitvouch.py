from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from pathlib import Path

from gitvouch.cli import main as cli_main
from gitvouch.core import load_json, utc_now, write_json
from gitvouch.ops import (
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
from gitvouch.verifier import validate_repository

REPO_ROOT = Path(__file__).resolve().parent.parent


class GitvouchTests(unittest.TestCase):
    def test_init_modes_pass_validation_immediately(self) -> None:
        for mode in ("full", "control", "memory"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                init_repo(root, project_name=f"demo-{mode}", mode=mode)
                report = validate_repository(root)
                self.assertTrue(report.ok, f"mode={mode} failures: {report.failures}")

    def test_full_lifecycle_evidence_gate_and_verification_debt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repo(root, project_name="demo-app")
            task = create_task(
                root,
                title="Harden backup restore check",
                scope="Verify restore dry-run and lint",
                weight=3,
                criteria=["Restore test passes", "Lint check passes"],
                max_age_days=7,
            )
            self.assertEqual(task["id"], "T-001")

            transition_task(root, "T-001", "ready")
            transition_task(root, "T-001", "in_progress")
            transition_task(root, "T-001", "implemented")

            status = collect_status(root)
            self.assertEqual(status["progress"]["implemented_weight"], 3)
            self.assertEqual(status["progress"]["verified_weight"], 0)
            self.assertEqual(status["progress"]["verification_debt_weight"], 3)

            # Verification without evidence MUST fail closed
            with self.assertRaises(GitvouchError) as ctx:
                transition_task(root, "T-001", "verified")
            self.assertIn("REFUSED", str(ctx.exception))
            self.assertIn("AC-1", str(ctx.exception))
            self.assertIn("AC-2", str(ctx.exception))

            # Failing command records result=fail and still blocks verification
            ev_fail, rc_fail = run_evidence_command(
                root,
                task_id="T-001",
                criterion_id="AC-1",
                command=f'"{sys.executable}" -c "import sys; sys.exit(1)"',
            )
            self.assertEqual(rc_fail, 1)
            self.assertEqual(ev_fail["result"], "fail")
            with self.assertRaises(GitvouchError):
                transition_task(root, "T-001", "verified")

            # Passing commands record real provenance and unlock verification
            ev1, rc1 = run_evidence_command(
                root,
                task_id="T-001",
                criterion_id="AC-1",
                command=f'"{sys.executable}" -c "print(\'restore ok\')"',
                expires_days=14,
            )
            ev2, rc2 = run_evidence_command(
                root,
                task_id="T-001",
                criterion_id="AC-2",
                command=f'"{sys.executable}" -c "print(\'lint ok\')"',
                expires_days=14,
            )
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            self.assertEqual(ev1["result"], "pass")
            self.assertEqual(len(ev1["provenance"]["artifact_sha256"]), 64)
            self.assertEqual(ev2["result"], "pass")

            verified_task = transition_task(root, "T-001", "verified")
            self.assertEqual(verified_task["state"], "verified")

            report = validate_repository(root)
            self.assertTrue(report.ok, report.failures)
            self.assertEqual(report.progress["verified_weight"], 3)
            self.assertEqual(report.progress["verification_debt_weight"], 0)

            # Advancing clock beyond max_age_days=7 must fail validation
            future = utc_now() + timedelta(days=10)
            stale_report = validate_repository(root, now=future)
            self.assertFalse(stale_report.ok)
            self.assertTrue(any("max_age_days" in f for f in stale_report.failures))

    def test_tampering_with_frozen_acceptance_criteria_fails_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repo(root, project_name="tamper-demo")
            create_task(
                root,
                title="Critical migration",
                scope="Migrate ledger cleanly",
                criteria=["All account balances match to 0.00"],
            )
            transition_task(root, "T-001", "ready")

            # Agent attempts to quietly weaken criterion after entering ready
            task_path = root / ".gitvouch/control/tasks/T-001.json"
            task = load_json(task_path)
            task["acceptance_criteria"][0]["description"] = "Roughly looks okay"
            write_json(task_path, task)

            report = validate_repository(root)
            self.assertFalse(report.ok)
            self.assertTrue(any("tamper detected" in f for f in report.failures))

    def test_forged_task_state_fails_event_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repo(root, project_name="forge-demo")
            create_task(root, title="Deploy service", scope="Deploy", criteria=["Healthcheck 200"])

            task_path = root / ".gitvouch/control/tasks/T-001.json"
            task = load_json(task_path)
            task["state"] = "verified"
            write_json(task_path, task)

            report = validate_repository(root)
            self.assertFalse(report.ok)
            self.assertTrue(any("does not match event replay" in f for f in report.failures))

    def test_blockers_and_dependencies_and_cycle_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repo(root, project_name="deps-demo")
            create_task(root, title="Base task", scope="Base", criteria=["Base passes"])
            create_task(
                root,
                title="Dependent task",
                scope="Depends on T-001",
                dependencies=["T-001"],
                criteria=["Child passes"],
            )

            # T-002 cannot enter ready before T-001 is verified
            with self.assertRaises(GitvouchError):
                transition_task(root, "T-002", "ready")

            # Blockers prevent forward movement on T-001
            add_blocker(root, "T-001", "B-001", "Waiting on test fixture")
            with self.assertRaises(GitvouchError):
                transition_task(root, "T-001", "ready")
            resolve_blocker(root, "T-001", "B-001", "Fixture committed")

            transition_task(root, "T-001", "ready")
            transition_task(root, "T-001", "in_progress")
            transition_task(root, "T-001", "implemented")
            add_evidence(
                root,
                task_id="T-001",
                criterion_id="AC-1",
                result="pass",
                summary="CI job green",
                provenance={"ci_job": "gh-run-12345"},
            )
            transition_task(root, "T-001", "verified")

            # Now T-002 can enter ready
            transition_task(root, "T-002", "ready")
            self.assertTrue(validate_repository(root).ok)

            # Inject cycle T-001 -> T-002 -> T-001 and verify cycle detector catches it
            t1_path = root / ".gitvouch/control/tasks/T-001.json"
            t1 = load_json(t1_path)
            t1["dependencies"] = ["T-002"]
            write_json(t1_path, t1)
            cycle_report = validate_repository(root)
            self.assertFalse(cycle_report.ok)
            self.assertTrue(any("cycle detected" in f for f in cycle_report.failures))

    def test_memory_review_staleness_and_claude_md_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repo(root, project_name="mem-demo", warn_after_days=7)
            review_memory(root, note="Verified staging endpoints", basis="curl health checks")

            # Valid @AGENTS.md CLAUDE.md
            (root / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
            self.assertTrue(validate_repository(root).ok)

            # Stale memory produces warning
            future = utc_now() + timedelta(days=15)
            warn_report = validate_repository(root, now=future)
            self.assertTrue(warn_report.ok)
            self.assertTrue(any("days ago" in w for w in warn_report.warnings))

            # Divergent CLAUDE.md fails check
            (root / "CLAUDE.md").write_text("# Unrelated instructions\n", encoding="utf-8")
            bad_claude = validate_repository(root)
            self.assertFalse(bad_claude.ok)
            self.assertTrue(any("CLAUDE.md" in f for f in bad_claude.failures))

            # Restore CLAUDE.md and break current_state date sync
            (root / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
            (root / ".gitvouch/memory/current_state.md").write_text(
                "# State without date\n", encoding="utf-8"
            )
            desync = validate_repository(root)
            self.assertFalse(desync.ok)
            self.assertTrue(any("current_state.md" in f for f in desync.failures))

    def test_cli_json_and_milestone_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(cli_main(["--repo", str(root), "init", "--name", "cli-demo"]), 0)
                self.assertEqual(
                    cli_main(["--repo", str(root), "milestone", "add", "--title", "Release v1"]),
                    0,
                )
            add_milestone(root, title="Release v2")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli_main(["--repo", str(root), "check", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertTrue(payload["ok"])

            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli_main(["--repo", str(root), "status", "--json"])
            self.assertEqual(rc, 0)
            status = json.loads(out.getvalue())
            self.assertEqual(status["project_name"], "cli-demo")

    def test_bundled_reference_example_passes_check(self) -> None:
        example_dir = REPO_ROOT / "examples" / "proxmox-iac-demo"
        if example_dir.is_dir():
            report = validate_repository(example_dir)
            self.assertTrue(report.ok, f"Example failed validation: {report.failures}")


if __name__ == "__main__":
    unittest.main()
