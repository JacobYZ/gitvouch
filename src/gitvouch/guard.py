"""Zero-config test/contract file protection and agent hook gates for gitvouch."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any

from .core import iso_utc, load_json, load_schema, schema_failures, utc_now, write_json
from .ops import GitvouchError, _git_provenance, default_actor
from .verifier import validate_repository

GUARD_LOCK_PATH = Path(".gitvouch/guard.json")
DEFAULT_RECEIPT_PATH = Path(".gitvouch/guard_receipt.json")
IGNORED_TOP_DIRS = {".git", ".gitvouch", ".venv", "__pycache__", "node_modules"}


def normalize_pattern(raw: str) -> str:
    """Normalize a user glob pattern into a clean repo-relative POSIX pattern."""
    pat = raw.strip().replace("\\", "/")
    while pat.startswith("./"):
        pat = pat[2:]
    if not pat:
        raise GitvouchError("Protected pattern must not be empty.")
    if pat.startswith("/"):
        raise GitvouchError(f"Protected pattern must be repository-relative: {raw!r}.")
    parts = PurePosixPath(pat).parts
    if ".." in parts:
        raise GitvouchError(f"Protected pattern must not contain '..': {raw!r}.")
    if pat.endswith("/") and not pat.endswith("/**/"):
        pat = f"{pat}**"
    elif pat.endswith("/**/"):
        pat = pat[:-1]
    return pat


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a deterministic POSIX path glob supporting ** across Python 3.11+."""
    pat = normalize_pattern(pattern)
    i = 0
    n = len(pat)
    chunks: list[str] = ["^"]
    while i < n:
        ch = pat[i]
        if pat.startswith("**/", i):
            chunks.append("(?:.+/)?")
            i += 3
        elif pat.startswith("**", i):
            chunks.append(".*")
            i += 2
        elif ch == "*":
            chunks.append("[^/]*")
            i += 1
        elif ch == "?":
            chunks.append("[^/]")
            i += 1
        elif ch == "[":
            end = pat.find("]", i + 1)
            if end == -1:
                chunks.append(re.escape(ch))
                i += 1
            else:
                body = pat[i + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                elif body.startswith("^"):
                    body = "\\" + body
                chunks.append(f"[{body}]")
                i = end + 1
        else:
            chunks.append(re.escape(ch))
            i += 1
    chunks.append("$")
    return re.compile("".join(chunks))


def _compile_patterns(patterns: list[str]) -> tuple[list[str], list[re.Pattern[str]]]:
    normalized = list(dict.fromkeys(normalize_pattern(p) for p in patterns))
    return normalized, [_glob_to_regex(p) for p in normalized]


def _matches_any(rel_posix: str, compiled: list[re.Pattern[str]]) -> bool:
    if not rel_posix or any(part in IGNORED_TOP_DIRS for part in PurePosixPath(rel_posix).parts):
        return False
    return any(regex.match(rel_posix) is not None for regex in compiled)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _manifest_digest(file_hashes: dict[str, str]) -> str | None:
    if not file_hashes:
        return None
    canonical = json.dumps(file_hashes, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _iter_repo_files(root: Path) -> list[str]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_TOP_DIRS)
        base = Path(dirpath)
        for name in sorted(filenames):
            full = base / name
            rel = full.relative_to(root).as_posix()
            if not any(part in IGNORED_TOP_DIRS for part in PurePosixPath(rel).parts):
                found.append(rel)
    return found


def _scan_matching_hashes(root: Path, compiled: list[re.Pattern[str]]) -> dict[str, str]:
    result: dict[str, str] = {}
    for rel in _iter_repo_files(root):
        if _matches_any(rel, compiled):
            result[rel] = _sha256_file(root / rel)
    return result


def _run_git_bytes(root: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=root,
        capture_output=True,
        check=False,
    )


def _split_nul_paths(payload: bytes) -> list[str]:
    if not payload:
        return []
    return [part.decode("utf-8", errors="replace") for part in payload.split(b"\0") if part]


def _validate_lock(lock: Any) -> list[str]:
    return schema_failures(lock, load_schema("guard_lock"), "guard_lock")


def lock_guard(
    root: Path,
    *,
    patterns: list[str],
    commands: list[str] | None = None,
    allow_added: bool = False,
    allow_empty: bool = False,
    actor: str | None = None,
) -> dict[str, Any]:
    """Snapshot protected file SHA-256 digests into .gitvouch/guard.json."""
    root = root.resolve()
    if not patterns:
        raise GitvouchError("Provide at least one --protect pattern when locking.")

    normalized_patterns, compiled = _compile_patterns(patterns)
    file_hashes = _scan_matching_hashes(root, compiled)
    if not file_hashes and not allow_empty:
        raise GitvouchError(
            f"Protected patterns {normalized_patterns} matched 0 files under {root}. "
            "Fix the glob or pass --allow-empty."
        )

    manifest = _manifest_digest(file_hashes)
    if manifest is None:
        manifest = hashlib.sha256(b"{}").hexdigest()

    lock = {
        "schema_version": 1,
        "locked_at": iso_utc(utc_now()),
        "actor": actor or default_actor(),
        "protected_patterns": normalized_patterns,
        "allow_added": allow_added,
        "commands": [cmd.strip() for cmd in (commands or []) if cmd.strip()],
        "files": file_hashes,
        "manifest_sha256": manifest,
    }
    failures = _validate_lock(lock)
    if failures:
        raise GitvouchError("Generated invalid guard lockfile: " + "; ".join(failures))
    write_json(root / GUARD_LOCK_PATH, lock)
    return lock


def unlock_guard(root: Path) -> bool:
    """Remove .gitvouch/guard.json if present and return whether it existed."""
    lock_path = root.resolve() / GUARD_LOCK_PATH
    if lock_path.is_file():
        lock_path.unlink()
        return True
    return False


def _evaluate_lockfile_baseline(
    root: Path,
    lock: dict[str, Any],
    cli_patterns: list[str] | None,
    allow_added: bool,
) -> tuple[list[str], list[dict[str, str]], dict[str, str]]:
    locked_files: dict[str, str] = lock["files"]
    if cli_patterns:
        effective_patterns, compiled = _compile_patterns(cli_patterns)
        for pat in effective_patterns:
            pat_re = [_glob_to_regex(pat)]
            in_lock = any(_matches_any(p, pat_re) for p in locked_files)
            in_patterns = pat in lock["protected_patterns"]
            if not in_lock and not in_patterns:
                raise GitvouchError(
                    f"Pattern {pat!r} is not covered by active {GUARD_LOCK_PATH.as_posix()}. "
                    "Re-lock with updated --protect patterns or run 'gitvouch guard unlock'."
                )
        baseline_files = {p: h for p, h in locked_files.items() if _matches_any(p, compiled)}
    else:
        effective_patterns, compiled = _compile_patterns(lock["protected_patterns"])
        baseline_files = dict(locked_files)

    current_files = _scan_matching_hashes(root, compiled)
    violations: list[dict[str, str]] = []

    for rel, expected_sha in sorted(baseline_files.items()):
        actual_sha = current_files.get(rel)
        if actual_sha is None:
            violations.append(
                {"path": rel, "kind": "deleted", "detail": "Protected file was deleted."}
            )
        elif actual_sha != expected_sha:
            violations.append(
                {
                    "path": rel,
                    "kind": "modified",
                    "detail": (f"SHA-256 changed ({expected_sha[:12]} -> {actual_sha[:12]})."),
                }
            )

    if not allow_added:
        for rel in sorted(set(current_files) - set(baseline_files)):
            violations.append(
                {
                    "path": rel,
                    "kind": "added",
                    "detail": "New file created under protected pattern without --allow-added.",
                }
            )

    return effective_patterns, violations, current_files


def _evaluate_git_baseline(
    root: Path,
    patterns: list[str],
    *,
    base_ref: str,
    allow_added: bool,
    allow_empty: bool,
) -> tuple[list[str], list[dict[str, str]], dict[str, str]]:
    if not patterns:
        return [], [], {}

    verify = _run_git_bytes(root, ["rev-parse", "--verify", base_ref])
    if verify.returncode != 0:
        raise GitvouchError(
            f"Git baseline ref {base_ref!r} is unavailable (unborn branch or not a git "
            "repository). Commit baseline files first or run 'gitvouch guard lock --protect ...'."
        )

    effective_patterns, compiled = _compile_patterns(patterns)
    ls_tree = _run_git_bytes(root, ["ls-tree", "-r", "--name-only", "-z", base_ref])
    if ls_tree.returncode != 0:
        raise GitvouchError(f"Failed to list files at Git ref {base_ref!r}.")

    baseline_paths = [p for p in _split_nul_paths(ls_tree.stdout) if _matches_any(p, compiled)]
    if not baseline_paths and not allow_empty:
        raise GitvouchError(
            f"Protected patterns {effective_patterns} matched 0 tracked files at {base_ref!r}. "
            "Commit your baseline protected files, pass --allow-empty, or use 'gitvouch guard lock'."
        )

    diff = _run_git_bytes(root, ["diff", "--name-status", "--no-renames", "-z", base_ref, "--"])
    if diff.returncode != 0:
        raise GitvouchError(f"Failed to diff working tree against {base_ref!r}.")

    violations: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    tokens = _split_nul_paths(diff.stdout)
    idx = 0
    while idx + 1 < len(tokens):
        status = tokens[idx]
        rel = tokens[idx + 1]
        idx += 2
        if not _matches_any(rel, compiled):
            continue
        code = status[:1]
        if code == "D":
            key = (rel, "deleted")
            if key not in seen:
                seen.add(key)
                violations.append(
                    {
                        "path": rel,
                        "kind": "deleted",
                        "detail": f"Protected file deleted vs {base_ref}.",
                    }
                )
        elif code == "A":
            if not allow_added:
                key = (rel, "added")
                if key not in seen:
                    seen.add(key)
                    violations.append(
                        {
                            "path": rel,
                            "kind": "added",
                            "detail": (
                                f"New file staged/added under protected pattern vs {base_ref} "
                                "(pass --allow-added to permit)."
                            ),
                        }
                    )
        else:
            key = (rel, "modified")
            if key not in seen:
                seen.add(key)
                violations.append(
                    {
                        "path": rel,
                        "kind": "modified",
                        "detail": f"Protected file modified vs {base_ref} (status={status}).",
                    }
                )

    if not allow_added:
        untracked = _run_git_bytes(root, ["ls-files", "--others", "--exclude-standard", "-z"])
        if untracked.returncode == 0:
            for rel in _split_nul_paths(untracked.stdout):
                if _matches_any(rel, compiled):
                    key = (rel, "added")
                    if key not in seen:
                        seen.add(key)
                        violations.append(
                            {
                                "path": rel,
                                "kind": "added",
                                "detail": (
                                    "Untracked file created under protected pattern "
                                    "(pass --allow-added to permit)."
                                ),
                            }
                        )

    current_files = _scan_matching_hashes(root, compiled)
    return effective_patterns, violations, current_files


def _bound_tail(combined: str, limit: int = 600) -> str:
    text = combined.strip()
    if len(text) <= limit:
        return text
    return text[-limit:]


def run_guard(
    root: Path,
    *,
    patterns: list[str] | None = None,
    commands: list[str] | None = None,
    base_ref: str = "HEAD",
    allow_added: bool | None = None,
    allow_empty: bool = False,
    timeout: int = 300,
    receipt_path: Path | None = None,
) -> tuple[dict[str, Any], int, list[dict[str, Any]]]:
    """Run tamper detection against protected files and execute verification commands.

    Returns (schema_validated_receipt, exit_code, internal_command_details).
    """
    root = root.resolve()
    lock_path = root / GUARD_LOCK_PATH
    clean_cli_patterns = [p for p in (patterns or []) if p.strip()]
    clean_cli_commands = [c.strip() for c in (commands or []) if c.strip()]

    if lock_path.is_file():
        try:
            lock = load_json(lock_path)
        except (OSError, json.JSONDecodeError) as exc:
            raise GitvouchError(f"Cannot load {GUARD_LOCK_PATH.as_posix()}: {exc}.") from exc
        lock_failures = _validate_lock(lock)
        if lock_failures:
            raise GitvouchError(
                f"Invalid {GUARD_LOCK_PATH.as_posix()}: " + "; ".join(lock_failures)
            )
        effective_allow_added = bool(lock["allow_added"]) if allow_added is None else allow_added
        effective_commands = clean_cli_commands or list(lock["commands"])
        baseline_source = f"lockfile:{GUARD_LOCK_PATH.as_posix()}"
        effective_patterns, violations, current_files = _evaluate_lockfile_baseline(
            root,
            lock,
            clean_cli_patterns or None,
            effective_allow_added,
        )
    else:
        effective_allow_added = bool(allow_added) if allow_added is not None else False
        effective_commands = clean_cli_commands
        if not clean_cli_patterns and not effective_commands:
            raise GitvouchError(
                "No --protect patterns, --cmd commands, or active .gitvouch/guard.json found."
            )
        baseline_source = f"git:{base_ref}"
        effective_patterns, violations, current_files = _evaluate_git_baseline(
            root,
            clean_cli_patterns,
            base_ref=base_ref,
            allow_added=effective_allow_added,
            allow_empty=allow_empty,
        )

    tamper_check = "pass" if not violations else "fail"
    receipt_commands: list[dict[str, Any]] = []
    detailed_commands: list[dict[str, Any]] = []

    if tamper_check == "pass":
        for cmd in effective_commands:
            started = time.monotonic()
            proc = subprocess.run(
                cmd,
                cwd=root,
                shell=True,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            duration_ms = max(0, int((time.monotonic() - started) * 1000))
            combined = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
            output_sha = hashlib.sha256(combined.encode("utf-8", errors="replace")).hexdigest()
            cmd_result = "pass" if proc.returncode == 0 else "fail"
            entry = {
                "command": cmd,
                "exit_code": proc.returncode,
                "result": cmd_result,
                "duration_ms": duration_ms,
                "output_sha256": output_sha,
            }
            receipt_commands.append(entry)
            detailed_commands.append({**entry, "output_tail": _bound_tail(combined)})

    cmds_ok = all(item["result"] == "pass" for item in receipt_commands)
    overall_result = "pass" if (tamper_check == "pass" and cmds_ok) else "fail"

    receipt: dict[str, Any] = {
        "schema_version": 1,
        "checked_at": iso_utc(utc_now()),
        "baseline_source": baseline_source,
        "protected_patterns": effective_patterns,
        "protected_file_count": len(current_files),
        "manifest_sha256": _manifest_digest(current_files),
        "tamper_check": tamper_check,
        "violations": violations,
        "commands": receipt_commands,
        "provenance": _git_provenance(root),
        "overall_result": overall_result,
    }
    schema_errs = schema_failures(receipt, load_schema("guard_receipt"), "guard_receipt")
    if schema_errs:
        raise GitvouchError("Generated invalid guard receipt: " + "; ".join(schema_errs))

    if receipt_path is not None:
        write_json(receipt_path, receipt)

    return receipt, (0 if overall_result == "pass" else 1), detailed_commands


def _counter_file_for_repo(root: Path) -> Path:
    repo_hash = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"gitvouch-claude-stop-{repo_hash}.json"


def _update_session_blocks(counter_path: Path, session_id: str, *, increment: bool) -> int:
    data: dict[str, int] = {}
    if counter_path.is_file():
        try:
            loaded = json.loads(counter_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = {str(k): int(v) for k, v in loaded.items() if isinstance(v, int)}
        except (OSError, json.JSONDecodeError, ValueError):
            data = {}
    if increment:
        count = data.get(session_id, 0) + 1
        data[session_id] = count
    else:
        data.pop(session_id, None)
        count = 0
    if data:
        counter_path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    elif counter_path.exists():
        counter_path.unlink(missing_ok=True)
    return count


def run_claude_stop_hook(
    root: Path | None,
    *,
    stdin_text: str,
    patterns: list[str] | None = None,
    commands: list[str] | None = None,
    base_ref: str = "HEAD",
    allow_added: bool | None = None,
    allow_empty: bool = False,
    max_blocks: int = 3,
    once: bool = False,
    timeout: int = 300,
) -> tuple[int, str]:
    """Evaluate a Claude Code Stop hook and return (exit_code, single_line_json_or_empty)."""
    payload: dict[str, Any] = {}
    if stdin_text.strip():
        try:
            parsed = json.loads(stdin_text)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            payload = {}

    if root is not None:
        target_root = root.resolve()
    elif isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
        target_root = Path(payload["cwd"]).resolve()
    else:
        target_root = Path(".").resolve()

    session_id = str(payload.get("session_id") or "default")
    stop_hook_active = bool(payload.get("stop_hook_active", False))
    counter_path = _counter_file_for_repo(target_root)

    clean_patterns = [p for p in (patterns or []) if p.strip()]
    clean_commands = [c.strip() for c in (commands or []) if c.strip()]
    has_lock = (target_root / GUARD_LOCK_PATH).is_file()
    has_contract = (target_root / ".gitvouch" / "config.json").is_file()

    reasons: list[str] = []
    if clean_patterns or clean_commands or has_lock:
        receipt, code, detailed = run_guard(
            target_root,
            patterns=clean_patterns or None,
            commands=clean_commands or None,
            base_ref=base_ref,
            allow_added=allow_added,
            allow_empty=allow_empty,
            timeout=timeout,
            receipt_path=None,
        )
        if code != 0:
            if receipt["violations"]:
                paths = ", ".join(v["path"] for v in receipt["violations"][:5])
                reasons.append(
                    f"Protected files were altered without authorization ({paths}). "
                    "Restore those protected files before finishing."
                )
            for cmd in detailed:
                if cmd["result"] != "pass":
                    msg = f"Command failed (exit {cmd['exit_code']}): {cmd['command']}"
                    if cmd["output_tail"]:
                        msg += f"\n{cmd['output_tail']}"
                    reasons.append(msg)
    elif has_contract:
        report = validate_repository(target_root)
        if not report.ok:
            reasons.append(
                "gitvouch check failed:\n" + "\n".join(f"- {item}" for item in report.failures[:8])
            )
    else:
        raise GitvouchError(
            "No --protect/--cmd flags, .gitvouch/guard.json, or .gitvouch/config.json found."
        )

    if not reasons:
        _update_session_blocks(counter_path, session_id, increment=False)
        return 0, ""

    if once and stop_hook_active:
        _update_session_blocks(counter_path, session_id, increment=False)
        return 0, ""

    block_count = _update_session_blocks(counter_path, session_id, increment=True)
    if max_blocks > 0 and block_count > max_blocks:
        _update_session_blocks(counter_path, session_id, increment=False)
        return 0, ""

    decision = {
        "decision": "block",
        "reason": "\n\n".join(reasons),
    }
    return 0, json.dumps(decision, ensure_ascii=False)


def _format_cli_arg(value: str) -> str:
    if any(ch in value for ch in (" ", "\t", "*", "?", "[", "]", '"', "'", ";", "&", "|", "$")):
        escaped = value.replace('"', '\\"')
        return f'"{escaped}"'
    return value


def _build_hook_command(
    subcommand: list[str],
    *,
    patterns: list[str] | None,
    commands: list[str] | None,
    base_ref: str | None,
    allow_added: bool,
    extra_args: list[str] | None = None,
) -> str:
    parts = ["gitvouch", *subcommand]
    for pat in patterns or []:
        parts.extend(["--protect", _format_cli_arg(pat)])
    for cmd in commands or []:
        parts.extend(["--cmd", _format_cli_arg(cmd)])
    if base_ref:
        parts.extend(["--base", _format_cli_arg(base_ref)])
    if allow_added:
        parts.append("--allow-added")
    if extra_args:
        parts.extend(extra_args)
    return " ".join(parts)


def install_hook(
    root: Path,
    *,
    target: str,
    patterns: list[str] | None = None,
    commands: list[str] | None = None,
    base_ref: str | None = None,
    allow_added: bool = False,
    max_blocks: int = 3,
    force: bool = False,
) -> Path:
    """Install a Claude Code Stop hook or Git pre-commit hook cleanly and idempotently."""
    root = root.resolve()

    if target == "claude":
        settings_path = root / ".claude" / "settings.json"
        if settings_path.is_file():
            try:
                settings = load_json(settings_path)
            except (OSError, json.JSONDecodeError) as exc:
                raise GitvouchError(f"Cannot parse {settings_path}: {exc}.") from exc
            if not isinstance(settings, dict):
                raise GitvouchError(f"{settings_path} must contain a JSON object.")
        else:
            settings = {}

        extra = ["--max-blocks", str(max_blocks)] if max_blocks != 3 else []
        hook_cmd = _build_hook_command(
            ["hook", "claude-stop"],
            patterns=patterns,
            commands=commands,
            base_ref=base_ref,
            allow_added=allow_added,
            extra_args=extra,
        )
        hooks_map = settings.setdefault("hooks", {})
        if not isinstance(hooks_map, dict):
            raise GitvouchError("'hooks' in .claude/settings.json must be a JSON object.")
        stop_list = hooks_map.setdefault("Stop", [])
        if not isinstance(stop_list, list):
            raise GitvouchError("'hooks.Stop' in .claude/settings.json must be an array.")

        filtered: list[Any] = []
        for entry in stop_list:
            if not isinstance(entry, dict):
                filtered.append(entry)
                continue
            inner = entry.get("hooks")
            if isinstance(inner, list) and any(
                isinstance(item, dict)
                and str(item.get("command", "")).startswith("gitvouch hook claude-stop")
                for item in inner
            ):
                continue
            filtered.append(entry)

        filtered.append(
            {
                "matcher": "",
                "hooks": [
                    {
                        "type": "command",
                        "command": hook_cmd,
                    }
                ],
            }
        )
        hooks_map["Stop"] = filtered
        write_json(settings_path, settings)
        return settings_path

    if target == "pre-commit":
        hooks_proc = _run_git_bytes(root, ["rev-parse", "--git-path", "hooks/pre-commit"])
        if hooks_proc.returncode != 0:
            raise GitvouchError(
                f"{root} is not a Git repository; cannot install Git pre-commit hook."
            )
        raw_hook_path = hooks_proc.stdout.decode("utf-8", errors="replace").strip()
        hook_path = Path(raw_hook_path)
        if not hook_path.is_absolute():
            hook_path = (root / hook_path).resolve()

        marker = "# gitvouch-managed pre-commit hook"
        if hook_path.exists() and not force:
            existing = hook_path.read_text(encoding="utf-8", errors="replace")
            if marker not in existing:
                raise GitvouchError(
                    f"Existing pre-commit hook found at {hook_path}. Pass --force to overwrite."
                )

        has_lock = (root / GUARD_LOCK_PATH).is_file()
        has_contract = (root / ".gitvouch" / "config.json").is_file()
        clean_patterns = [p for p in (patterns or []) if p.strip()]
        clean_commands = [c.strip() for c in (commands or []) if c.strip()]
        if clean_patterns or clean_commands or has_lock:
            invoked_cmd = _build_hook_command(
                ["guard"],
                patterns=clean_patterns or None,
                commands=clean_commands or None,
                base_ref=base_ref,
                allow_added=allow_added,
            )
        elif has_contract:
            invoked_cmd = "gitvouch check"
        else:
            raise GitvouchError(
                "Provide --protect / --cmd, or run 'gitvouch guard lock' / 'gitvouch init' "
                "before installing pre-commit."
            )

        script = f"#!/usr/bin/env sh\n{marker}\nset -eu\nexec {invoked_cmd}\n"
        hook_path.parent.mkdir(parents=True, exist_ok=True)
        hook_path.write_text(script, encoding="utf-8")
        if os.name != "nt":
            hook_path.chmod(0o755)
        return hook_path

    raise GitvouchError(f"Unsupported hook target: {target!r}.")
