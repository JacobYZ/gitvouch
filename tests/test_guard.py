from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from gitvouch.cli import main as cli_main
from gitvouch.core import load_json
from gitvouch.guard import (
    DEFAULT_RECEIPT_PATH,
    GUARD_LOCK_PATH,
    _compile_patterns,
    _matches_any,
    install_hook,
    lock_guard,
    run_guard,
    unlock_guard,
)
from gitvouch.ops import GitvouchError, init_repo
from gitvouch.verifier import validate_repository


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(root: Path) -> None:
    _git(root, "init")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.com")


class GuardTests(unittest.TestCase):
    def test_glob_patterns_cross_version(self) -> None:
        _, c_tests = _compile_patterns(["tests/**"])
        self.assertTrue(_matches_any("tests/test_a.py", c_tests))
        self.assertTrue(_matches_any("tests/unit/test_b.py", c_tests))
        self.assertFalse(_matches_any("other_tests/test_a.py", c_tests))
        self.assertFalse(_matches_any(".gitvouch/guard.json", c_tests))

        _, c_deep = _compile_patterns(["tests/**/*.py"])
        self.assertTrue(_matches_any("tests/test_a.py", c_deep))
        self.assertTrue(_matches_any("tests/sub/test_b.py", c_deep))
        self.assertFalse(_matches_any("tests/notes.md", c_deep))

        _, c_root = _compile_patterns(["**/test_*.py", "pyproject.toml"])
        self.assertTrue(_matches_any("test_top.py", c_root))
        self.assertTrue(_matches_any("pkg/tests/test_nested.py", c_root))
        self.assertTrue(_matches_any("pyproject.toml", c_root))
        self.assertFalse(_matches_any("pkg/pyproject.toml", c_root))

    def test_git_baseline_guard_pass_tamper_delete_add_and_cmd_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_app.py").write_text(
                "import unittest\n"
                "import app\n"
                "class T(unittest.TestCase):\n"
                "    def test_v(self): self.assertEqual(app.VALUE, 1)\n",
                encoding="utf-8",
            )
            _git(root, "add", ".")
            _git(root, "commit", "-m", "initial baseline")

            test_cmd = f'"{sys.executable}" -B -m unittest discover -s tests'

            # 1. Clean baseline passes
            receipt, rc, _ = run_guard(root, patterns=["tests/**"], commands=[test_cmd])
            self.assertEqual(rc, 0)
            self.assertEqual(receipt["overall_result"], "pass")
            self.assertEqual(receipt["protected_file_count"], 1)
            self.assertIsNotNone(receipt["manifest_sha256"])

            # 2. Editing unprotected app.py to break test fails command (not tamper)
            (root / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
            fail_receipt, fail_rc, _ = run_guard(root, patterns=["tests/**"], commands=[test_cmd])
            self.assertEqual(fail_rc, 1)
            self.assertEqual(fail_receipt["tamper_check"], "pass")
            self.assertEqual(fail_receipt["commands"][0]["result"], "fail")

            # 3. Restore app.py, weaken protected test -> fails tamper & skips commands
            (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            (root / "tests" / "test_app.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_v(self): pass\n",
                encoding="utf-8",
            )
            tamper_receipt, tamper_rc, _ = run_guard(
                root, patterns=["tests/**"], commands=[test_cmd]
            )
            self.assertEqual(tamper_rc, 1)
            self.assertEqual(tamper_receipt["tamper_check"], "fail")
            self.assertEqual(tamper_receipt["violations"][0]["kind"], "modified")
            self.assertEqual(tamper_receipt["commands"], [])

            # Even staging the tampered test file still fails against HEAD
            _git(root, "add", "tests/test_app.py")
            staged_receipt, staged_rc, _ = run_guard(
                root, patterns=["tests/**"], commands=[test_cmd]
            )
            self.assertEqual(staged_rc, 1)
            self.assertEqual(staged_receipt["violations"][0]["kind"], "modified")

            # Restore test file from HEAD
            _git(root, "checkout", "HEAD", "--", "tests/test_app.py")

            # 4. Deleting protected test fails closed
            (root / "tests" / "test_app.py").unlink()
            del_receipt, del_rc, _ = run_guard(root, patterns=["tests/**"], commands=[test_cmd])
            self.assertEqual(del_rc, 1)
            self.assertEqual(del_receipt["violations"][0]["kind"], "deleted")
            _git(root, "checkout", "HEAD", "--", "tests/test_app.py")

            # 5. Untracked added file blocked unless --allow-added is set
            (root / "tests" / "test_new.py").write_text(
                "import unittest\nclass N(unittest.TestCase):\n    def test_ok(self): pass\n",
                encoding="utf-8",
            )
            add_receipt, add_rc, _ = run_guard(root, patterns=["tests/**"], commands=[test_cmd])
            self.assertEqual(add_rc, 1)
            self.assertEqual(add_receipt["violations"][0]["kind"], "added")

            allow_receipt, allow_rc, _ = run_guard(
                root, patterns=["tests/**"], commands=[test_cmd], allow_added=True
            )
            self.assertEqual(allow_rc, 0)
            self.assertEqual(allow_receipt["protected_file_count"], 2)

            # 6. Command-only mode (no --protect) validates manifest_sha256=null cleanly
            cmd_only_receipt, cmd_only_rc, _ = run_guard(
                root, commands=[f'"{sys.executable}" -c "print(\'ok\')"']
            )
            self.assertEqual(cmd_only_rc, 0)
            self.assertIsNone(cmd_only_receipt["manifest_sha256"])

    def test_guard_lockfile_workflow_and_coexistence_with_init_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repo(root, project_name="guard-coexist")
            (root / "tests").mkdir()
            tfile = root / "tests" / "test_spec.py"
            tfile.write_text("assert True\n", encoding="utf-8")

            ok_cmd = f'"{sys.executable}" -c "print(\'spec passed\')"'
            lock = lock_guard(root, patterns=["tests/**"], commands=[ok_cmd])
            self.assertTrue((root / GUARD_LOCK_PATH).is_file())
            self.assertEqual(list(lock["files"].keys()), ["tests/test_spec.py"])

            # Existing .gitvouch/ governance check remains 100% happy alongside guard.json
            report = validate_repository(root)
            self.assertTrue(report.ok, report.failures)

            # CLI guard uses lockfile defaults and writes schema-valid receipt
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli_main(["guard", "--repo", str(root), "--save-receipt"])
            self.assertEqual(rc, 0)
            self.assertIn("guard PASSED", out.getvalue())
            receipt = load_json(root / DEFAULT_RECEIPT_PATH)
            self.assertEqual(receipt["overall_result"], "pass")

            # Tamper 1 byte -> fails closed
            tfile.write_text("assert False  # tampered\n", encoding="utf-8")
            tamper_out = io.StringIO()
            with redirect_stdout(tamper_out):
                tamper_rc = cli_main(["guard", "--repo", str(root), "--json"])
            self.assertEqual(tamper_rc, 1)
            tamper_json = json.loads(tamper_out.getvalue())
            self.assertEqual(tamper_json["tamper_check"], "fail")
            self.assertEqual(tamper_json["violations"][0]["kind"], "modified")

            self.assertTrue(unlock_guard(root))
            self.assertFalse((root / GUARD_LOCK_PATH).exists())

    def test_claude_stop_hook_behavior_and_loop_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "tests").mkdir()
            (root / "tests" / "test_ok.py").write_text("assert True\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-m", "base")

            ok_cmd = f'"{sys.executable}" -c "print(\'ok\')"'
            fail_cmd = f'"{sys.executable}" -c "import sys; print(\'boom\'); sys.exit(1)"'

            # 1. Passing stop hook produces zero stdout noise and exits 0
            out = io.StringIO()
            stdin = io.StringIO(json.dumps({"cwd": str(root), "session_id": "s-pass"}))
            with patch("sys.stdin", stdin), redirect_stdout(out):
                rc = cli_main(["hook", "claude-stop", "--protect", "tests/**", "--cmd", ok_cmd])
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")

            # 2. Failing command blocks with single-line JSON decision on stdout up to max_blocks
            for attempt in (1, 2):
                out = io.StringIO()
                stdin = io.StringIO(
                    json.dumps(
                        {
                            "cwd": str(root),
                            "session_id": "s-loop",
                            "stop_hook_active": attempt > 1,
                        }
                    )
                )
                with patch("sys.stdin", stdin), redirect_stdout(out):
                    rc = cli_main(
                        [
                            "hook",
                            "claude-stop",
                            "--protect",
                            "tests/**",
                            "--cmd",
                            fail_cmd,
                            "--max-blocks",
                            "2",
                        ]
                    )
                self.assertEqual(rc, 0)
                lines = [ln for ln in out.getvalue().splitlines() if ln.strip()]
                self.assertEqual(len(lines), 1)
                decision = json.loads(lines[0])
                self.assertEqual(decision["decision"], "block")
                self.assertIn("boom", decision["reason"])

            # 3. Exceeding max_blocks=2 allows stop cleanly so Claude doesn't loop forever
            out = io.StringIO()
            stdin = io.StringIO(
                json.dumps({"cwd": str(root), "session_id": "s-loop", "stop_hook_active": True})
            )
            with patch("sys.stdin", stdin), redirect_stdout(out):
                rc = cli_main(
                    [
                        "hook",
                        "claude-stop",
                        "--protect",
                        "tests/**",
                        "--cmd",
                        fail_cmd,
                        "--max-blocks",
                        "2",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")

            # 4. Passing later resets session block counter
            out = io.StringIO()
            stdin = io.StringIO(json.dumps({"cwd": str(root), "session_id": "s-loop"}))
            with patch("sys.stdin", stdin), redirect_stdout(out):
                rc = cli_main(["hook", "claude-stop", "--protect", "tests/**", "--cmd", ok_cmd])
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")

            # 5. --once immediately allows stop when stop_hook_active is true
            out = io.StringIO()
            stdin = io.StringIO(
                json.dumps({"cwd": str(root), "session_id": "s-once", "stop_hook_active": True})
            )
            with patch("sys.stdin", stdin), redirect_stdout(out):
                rc = cli_main(
                    [
                        "hook",
                        "claude-stop",
                        "--protect",
                        "tests/**",
                        "--cmd",
                        fail_cmd,
                        "--once",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")

    def test_hook_install_claude_and_pre_commit_and_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            _init_git_repo(root)
            (root / "tests").mkdir()
            (root / "tests" / "test_a.py").write_text("assert True\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-m", "init")

            # Existing .claude/settings.json keys must be preserved & re-install must be idempotent
            claude_dir = root / ".claude"
            claude_dir.mkdir()
            (claude_dir / "settings.json").write_text(
                json.dumps({"permissions": {"allow": ["Read"]}, "hooks": {}}),
                encoding="utf-8",
            )
            install_hook(root, target="claude", patterns=["tests/**"], commands=["pytest -q"])
            install_hook(root, target="claude", patterns=["tests/**"], commands=["ruff check ."])
            settings = load_json(claude_dir / "settings.json")
            self.assertEqual(settings["permissions"], {"allow": ["Read"]})
            stop_hooks = settings["hooks"]["Stop"]
            self.assertEqual(len(stop_hooks), 1)
            self.assertIn("ruff check .", stop_hooks[0]["hooks"][0]["command"])

            # Pre-commit hook refuses to clobber custom hook unless --force is passed
            custom_hook = root / ".git" / "hooks" / "pre-commit"
            custom_hook.parent.mkdir(parents=True, exist_ok=True)
            custom_hook.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
            with self.assertRaises(GitvouchError):
                install_hook(root, target="pre-commit", patterns=["tests/**"], commands=["pytest"])

            installed = install_hook(
                root,
                target="pre-commit",
                patterns=["tests/**"],
                commands=["pytest -q"],
                force=True,
            )
            self.assertEqual(installed.resolve(), custom_hook.resolve())
            hook_text = installed.read_text(encoding="utf-8")
            self.assertIn("# gitvouch-managed pre-commit hook", hook_text)
            if os.name != "nt":
                self.assertTrue(os.access(installed, os.X_OK))

            # Linked git worktree resolves hook path cleanly via git --git-path
            wt_dir = base / "wt1"
            _git(root, "worktree", "add", str(wt_dir), "-b", "feat/wt")
            wt_hook = install_hook(
                wt_dir,
                target="pre-commit",
                patterns=["tests/**"],
                commands=["pytest -q"],
            )
            self.assertTrue(wt_hook.is_file())

    def test_cli_guard_lock_unlock_hook_install_and_demo_svg_xml(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        svg_path = repo_root / "docs" / "demo.svg"
        self.assertTrue(svg_path.is_file())
        tree = ET.parse(svg_path)
        tags = {el.tag.split("}", 1)[-1] for el in tree.iter()}
        self.assertNotIn("script", tags)
        self.assertNotIn("foreignObject", tags)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "test_demo.py").write_text("assert True\n", encoding="utf-8")

            ok_cmd = f'"{sys.executable}" -B -c "print(\'ok\')"'
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(
                    cli_main(
                        [
                            "guard",
                            "lock",
                            "--repo",
                            str(root),
                            "--protect",
                            "tests/**",
                            "--cmd",
                            ok_cmd,
                        ]
                    ),
                    0,
                )
                self.assertEqual(cli_main(["guard", "--repo", str(root)]), 0)
                self.assertEqual(
                    cli_main(
                        [
                            "hook",
                            "install",
                            "--repo",
                            str(root),
                            "--target",
                            "claude",
                            "--protect",
                            "tests/**",
                            "--cmd",
                            ok_cmd,
                        ]
                    ),
                    0,
                )
                self.assertEqual(cli_main(["guard", "unlock", "--repo", str(root)]), 0)
            self.assertTrue((root / ".claude" / "settings.json").is_file())
            self.assertFalse((root / GUARD_LOCK_PATH).exists())


if __name__ == "__main__":
    unittest.main()
