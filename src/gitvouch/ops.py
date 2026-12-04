"""Repository mutation operations for gitvouch."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .core import (
    ALLOWED_TRANSITIONS,
    CONFIG_PATH,
    FORWARD_TRANSITIONS,
    compact_utc,
    iso_utc,
    load_json,
    repo_path,
    utc_now,
    write_json,
)
from .verifier import calculate_progress, evaluate_criterion_evidence, validate_repository


class GitvouchError(RuntimeError):
    """Raised when a gitvouch operation violates a contract invariant."""


def default_actor() -> str:
    return os.environ.get("GITVOUCH_ACTOR") or os.environ.get("USER") or "operator"


def _slug_project_id(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", name.upper()).strip("-")
    return f"P-{(cleaned or 'PROJECT')[:60]}"


def _load_config(root: Path) -> dict[str, Any]:
    cfg_path = root / CONFIG_PATH
    if not cfg_path.is_file():
        raise GitvouchError(
            f"Repository is not initialized ({CONFIG_PATH.as_posix()} missing). Run 'gitvouch init'."
        )
    return load_json(cfg_path)


def _control_root(root: Path, config: dict[str, Any]) -> Path:
    if not config["control"].get("enabled"):
        raise GitvouchError("Control layer is disabled in .gitvouch/config.json.")
    return repo_path(root, config["control"]["root"])


def _memory_root(root: Path, config: dict[str, Any]) -> Path:
    if not config["memory"].get("enabled"):
        raise GitvouchError("Memory layer is disabled in .gitvouch/config.json.")
    return repo_path(root, config["memory"]["root"])


def _next_numeric_id(directory: Path, prefix: str, *, recursive: bool = False) -> str:
    max_num = 0
    pattern = re.compile(rf"^{re.escape(prefix)}-([0-9]+)$")
    if directory.is_dir():
        glob_pat = "**/*.json" if recursive else "*.json"
        for path in directory.glob(glob_pat):
            stem = path.stem
            if "--" in stem:
                stem = stem.split("--", 1)[1]
            match = pattern.match(stem)
            if match:
                max_num = max(max_num, int(match.group(1)))
    return f"{prefix}-{max_num + 1:03d}"


def _next_event_id(ctrl_root: Path) -> str:
    return _next_numeric_id(ctrl_root / "events", "EVT", recursive=True)


def _next_evidence_id(ctrl_root: Path) -> str:
    return _next_numeric_id(ctrl_root / "evidence", "E", recursive=True)


def _write_event(
    ctrl_root: Path,
    task_id: str,
    event_type: str,
    details: dict[str, Any],
    *,
    actor: str,
    occurred_at: datetime,
) -> dict[str, Any]:
    event_id = _next_event_id(ctrl_root)
    event = {
        "schema_version": 2,
        "event_id": event_id,
        "task_id": task_id,
        "occurred_at": iso_utc(occurred_at),
        "actor": actor,
        "type": event_type,
        "details": details,
    }
    filename = f"{compact_utc(occurred_at)}--{event_id}.json"
    write_json(ctrl_root / "events" / task_id / filename, event)
    return event


def _git_provenance(root: Path) -> dict[str, Any]:
    info: dict[str, Any] = {}
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if head.returncode == 0 and len(head.stdout.strip()) >= 7:
        info["commit"] = head.stdout.strip()
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if status.returncode == 0:
        info["working_tree_dirty"] = bool(status.stdout.strip())
    return info


def init_repo(
    root: Path,
    *,
    project_name: str | None = None,
    profile: str = "application",
    mode: str = "full",
    milestone_title: str = "Initial Milestone",
    warn_after_days: int = 14,
    force: bool = False,
) -> dict[str, Any]:
    root = root.resolve()
    cfg_path = root / CONFIG_PATH
    if cfg_path.exists() and not force:
        raise GitvouchError(
            f"{CONFIG_PATH.as_posix()} already exists. Pass --force to re-initialize."
        )

    name = project_name or root.name
    now = utc_now()
    today = now.date().isoformat()
    enable_control = mode in {"full", "control"}
    enable_memory = mode in {"full", "memory"}

    config = {
        "schema_version": 1,
        "project_name": name,
        "profile": profile,
        "entrypoint": "AGENTS.md",
        "control": {
            "enabled": enable_control,
            "root": ".gitvouch/control",
        },
        "memory": {
            "enabled": enable_memory,
            "root": ".gitvouch/memory",
            "warn_after_days": warn_after_days,
        },
    }
    write_json(cfg_path, config)

    if enable_control:
        ctrl = root / ".gitvouch" / "control"
        for sub in ("milestones", "tasks", "events", "evidence"):
            (ctrl / sub).mkdir(parents=True, exist_ok=True)
        write_json(
            ctrl / "project.json",
            {
                "schema_version": 1,
                "id": _slug_project_id(name),
                "name": name,
                "description": f"Auditable delivery control for {name}.",
                "milestone_ids": ["M-001"],
                "created_at": iso_utc(now),
                "updated_at": iso_utc(now),
            },
        )
        write_json(
            ctrl / "milestones" / "M-001.json",
            {
                "schema_version": 1,
                "id": "M-001",
                "title": milestone_title,
                "description": "Default milestone created by gitvouch init.",
                "status": "active",
                "task_ids": [],
                "created_at": iso_utc(now),
                "updated_at": iso_utc(now),
            },
        )

    if enable_memory:
        mem = root / ".gitvouch" / "memory"
        mem.mkdir(parents=True, exist_ok=True)
        write_json(
            mem / "state_snapshot.json",
            {
                "schema_version": 1,
                "last_reviewed": today,
                "freshness": {
                    "basis": "Initial repository initialization via gitvouch init",
                },
                "project": {
                    "name": name,
                    "profile": profile,
                },
            },
        )
        (mem / "current_state.md").write_text(
            f"# Current State — {name}\n\n"
            f"- **Last reviewed**: {today}\n"
            f"- **Profile**: `{profile}`\n\n"
            "Record only verified facts here. Plans belong in `.gitvouch/control/tasks/`, "
            "not as completed facts.\n",
            encoding="utf-8",
        )
        (mem / "decisions.md").write_text(
            f"# Architecture & Operational Decisions — {name}\n\n"
            f"## {today} — Adopt gitvouch\n\n"
            "- Adopted Git-native evidence-gated verification and durable repo memory via `gitvouch`.\n",
            encoding="utf-8",
        )
        (mem / "operation_log.md").write_text(
            f"# Operation Log — {name}\n\n## {today}\n\n- Initialized `.gitvouch/` contract.\n",
            encoding="utf-8",
        )
        (mem / "runbook.md").write_text(
            f"# Runbook — {name}\n\n"
            "## Verification Gate\n\n"
            "```bash\n"
            "gitvouch check\n"
            "gitvouch status\n"
            "```\n",
            encoding="utf-8",
        )

    agents_path = root / "AGENTS.md"
    block = (
        "\n## Repository Governance (`gitvouch`)\n\n"
        "This repository uses `.gitvouch/config.json` as its Git-native source of truth.\n\n"
        "1. Read `.gitvouch/memory/current_state.md` and `.gitvouch/memory/decisions.md` before changes.\n"
        "2. Never mark a task `verified` without capturing real evidence (`gitvouch evidence run` or `add`).\n"
        "3. Never edit acceptance criteria after a task enters `ready` — they are snapshotted in `.gitvouch/control/events/`.\n"
        "4. Run `gitvouch check` before finishing any change.\n"
    )
    if agents_path.is_file():
        existing = agents_path.read_text(encoding="utf-8")
        if "gitvouch check" not in existing:
            agents_path.write_text(existing.rstrip() + "\n" + block, encoding="utf-8")
    else:
        agents_path.write_text(f"# Agent Instructions — {name}\n" + block, encoding="utf-8")

    return config


def add_milestone(
    root: Path,
    *,
    title: str,
    description: str = "",
    status: str = "planned",
) -> dict[str, Any]:
    config = _load_config(root)
    ctrl = _control_root(root, config)
    now = utc_now()
    milestone_id = _next_numeric_id(ctrl / "milestones", "M")
    milestone = {
        "schema_version": 1,
        "id": milestone_id,
        "title": title,
        "description": description,
        "status": status,
        "task_ids": [],
        "created_at": iso_utc(now),
        "updated_at": iso_utc(now),
    }
    write_json(ctrl / "milestones" / f"{milestone_id}.json", milestone)

    project_path = ctrl / "project.json"
    project = load_json(project_path)
    project["milestone_ids"].append(milestone_id)
    project["updated_at"] = iso_utc(now)
    write_json(project_path, project)
    return milestone


def create_task(
    root: Path,
    *,
    title: str,
    scope: str,
    criteria: list[str],
    milestone_id: str = "M-001",
    weight: int = 1,
    owners: list[str] | None = None,
    dependencies: list[str] | None = None,
    max_age_days: int | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    config = _load_config(root)
    ctrl = _control_root(root, config)
    milestone_path = ctrl / "milestones" / f"{milestone_id}.json"
    if not milestone_path.is_file():
        raise GitvouchError(f"Milestone {milestone_id} does not exist.")
    if weight < 1:
        raise GitvouchError("Task weight must be >= 1.")

    deps = list(dict.fromkeys(dependencies or []))
    for dep in deps:
        if not (ctrl / "tasks" / f"{dep}.json").is_file():
            raise GitvouchError(f"Dependency task {dep} does not exist.")

    now = utc_now()
    task_id = _next_numeric_id(ctrl / "tasks", "T")
    task_owners = list(dict.fromkeys(owners or [actor or default_actor()]))
    ac_list: list[dict[str, Any]] = []
    for idx, desc in enumerate(criteria, start=1):
        item: dict[str, Any] = {"id": f"AC-{idx}", "description": desc.strip()}
        if max_age_days is not None:
            item["max_age_days"] = max_age_days
        ac_list.append(item)

    task = {
        "schema_version": 1,
        "id": task_id,
        "milestone_id": milestone_id,
        "title": title.strip(),
        "scope": scope.strip(),
        "state": "proposed",
        "weight": weight,
        "dependencies": deps,
        "owners": task_owners,
        "acceptance_criteria": ac_list,
        "active_blockers": [],
        "created_at": iso_utc(now),
        "updated_at": iso_utc(now),
    }
    write_json(ctrl / "tasks" / f"{task_id}.json", task)
    _write_event(
        ctrl,
        task_id,
        "task_created",
        {
            "state": "proposed",
            "scope": task["scope"],
            "weight": task["weight"],
            "owners": task["owners"],
        },
        actor=actor or default_actor(),
        occurred_at=now,
    )

    milestone = load_json(milestone_path)
    milestone["task_ids"].append(task_id)
    milestone["updated_at"] = iso_utc(now)
    write_json(milestone_path, milestone)
    return task


def _load_task_evidence(ctrl: Path, task_id: str) -> list[dict[str, Any]]:
    ev_dir = ctrl / "evidence" / task_id
    if not ev_dir.is_dir():
        return []
    records = [load_json(p) for p in sorted(ev_dir.glob("*.json"))]
    records.sort(key=lambda r: (r["collected_at"], r["id"]), reverse=True)
    return records


def transition_task(
    root: Path,
    task_id: str,
    target_state: str,
    *,
    evidence_ids: list[str] | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    config = _load_config(root)
    ctrl = _control_root(root, config)
    task_path = ctrl / "tasks" / f"{task_id}.json"
    if not task_path.is_file():
        raise GitvouchError(f"Task {task_id} does not exist.")

    task = load_json(task_path)
    current = task["state"]
    actor_name = actor or default_actor()
    now = utc_now()

    # Ergonomic auto-step: allow `verify` directly from `implemented` by recording
    # both immutable transitions (`implemented -> verifying`, then `verifying -> verified`).
    if target_state == "verified" and current == "implemented":
        transition_task(root, task_id, "verifying", actor=actor_name)
        task = load_json(task_path)
        current = task["state"]
        now = utc_now()

    if target_state not in ALLOWED_TRANSITIONS.get(current, set()):
        raise GitvouchError(f"Illegal state transition for {task_id}: {current} -> {target_state}.")

    if task["active_blockers"] and (current, target_state) in FORWARD_TRANSITIONS:
        raise GitvouchError(
            f"Task {task_id} is blocked by {task['active_blockers']} and cannot advance to {target_state}."
        )

    details: dict[str, Any] = {
        "from": current,
        "to": target_state,
        "evidence_ids": [],
    }

    if target_state == "ready":
        if not task["acceptance_criteria"]:
            raise GitvouchError(
                f"Task {task_id} cannot enter 'ready' without at least one acceptance criterion."
            )
        for dep_id in task["dependencies"]:
            dep_path = ctrl / "tasks" / f"{dep_id}.json"
            if not dep_path.is_file():
                raise GitvouchError(f"Task {task_id} depends on missing task {dep_id}.")
            dep = load_json(dep_path)
            if dep["state"] != "verified":
                raise GitvouchError(
                    f"Task {task_id} cannot enter 'ready': dependency {dep_id} is '{dep['state']}', not 'verified'."
                )
        details["dependency_ids"] = list(task["dependencies"])
        details["acceptance_criteria_ids"] = [c["id"] for c in task["acceptance_criteria"]]
        details["acceptance_criteria_snapshot"] = [dict(c) for c in task["acceptance_criteria"]]

    if target_state == "verified":
        all_evidence = _load_task_evidence(ctrl, task_id)
        by_id = {item["id"]: item for item in all_evidence}
        selected_ids: list[str] = []
        if evidence_ids:
            missing = [eid for eid in evidence_ids if eid not in by_id]
            if missing:
                raise GitvouchError(f"Unknown evidence IDs for {task_id}: {', '.join(missing)}.")
            pool = [by_id[eid] for eid in evidence_ids]
            selected_ids = list(dict.fromkeys(evidence_ids))
        else:
            pool = all_evidence

        missing_criteria: list[str] = []
        auto_chosen: list[str] = []
        for criterion in task["acceptance_criteria"]:
            valid_item, reasons = evaluate_criterion_evidence(
                task,
                criterion,
                pool,
                at_time=now,
                now=now,
            )
            if valid_item is None:
                detail = f" ({'; '.join(reasons)})" if reasons else " (no evidence recorded)"
                missing_criteria.append(f"{criterion['id']}: {criterion['description']}{detail}")
            else:
                auto_chosen.append(valid_item["id"])

        if missing_criteria:
            joined = "\n  - ".join(missing_criteria)
            raise GitvouchError(
                f"Verification gate REFUSED {task_id} -> verified. Missing valid passing evidence:\n"
                f"  - {joined}"
            )
        details["evidence_ids"] = selected_ids or list(dict.fromkeys(auto_chosen))

    _write_event(
        ctrl,
        task_id,
        "state_transition",
        details,
        actor=actor_name,
        occurred_at=now,
    )
    task["state"] = target_state
    task["updated_at"] = iso_utc(now)
    write_json(task_path, task)
    return task


def add_blocker(
    root: Path,
    task_id: str,
    blocker_id: str,
    summary: str,
    *,
    actor: str | None = None,
) -> dict[str, Any]:
    config = _load_config(root)
    ctrl = _control_root(root, config)
    task_path = ctrl / "tasks" / f"{task_id}.json"
    if not task_path.is_file():
        raise GitvouchError(f"Task {task_id} does not exist.")
    task = load_json(task_path)
    if blocker_id in task["active_blockers"]:
        raise GitvouchError(f"Blocker {blocker_id} is already active on {task_id}.")

    now = utc_now()
    _write_event(
        ctrl,
        task_id,
        "blocker_added",
        {"blocker_id": blocker_id, "summary": summary.strip()},
        actor=actor or default_actor(),
        occurred_at=now,
    )
    task["active_blockers"].append(blocker_id)
    task["updated_at"] = iso_utc(now)
    write_json(task_path, task)
    return task


def resolve_blocker(
    root: Path,
    task_id: str,
    blocker_id: str,
    resolution: str,
    *,
    actor: str | None = None,
) -> dict[str, Any]:
    config = _load_config(root)
    ctrl = _control_root(root, config)
    task_path = ctrl / "tasks" / f"{task_id}.json"
    if not task_path.is_file():
        raise GitvouchError(f"Task {task_id} does not exist.")
    task = load_json(task_path)
    if blocker_id not in task["active_blockers"]:
        raise GitvouchError(f"Blocker {blocker_id} is not active on {task_id}.")

    now = utc_now()
    _write_event(
        ctrl,
        task_id,
        "blocker_resolved",
        {"blocker_id": blocker_id, "resolution": resolution.strip()},
        actor=actor or default_actor(),
        occurred_at=now,
    )
    task["active_blockers"] = [b for b in task["active_blockers"] if b != blocker_id]
    task["updated_at"] = iso_utc(now)
    write_json(task_path, task)
    return task


def add_evidence(
    root: Path,
    *,
    task_id: str,
    criterion_id: str,
    result: str,
    summary: str,
    provenance: dict[str, Any],
    collector: str | None = None,
    applicable: bool = True,
    expires_days: int | None = None,
) -> dict[str, Any]:
    config = _load_config(root)
    ctrl = _control_root(root, config)
    task_path = ctrl / "tasks" / f"{task_id}.json"
    if not task_path.is_file():
        raise GitvouchError(f"Task {task_id} does not exist.")
    task = load_json(task_path)
    criteria = {c["id"] for c in task["acceptance_criteria"]}
    if criterion_id not in criteria:
        raise GitvouchError(f"Criterion {criterion_id} does not exist on task {task_id}.")
    if not provenance:
        raise GitvouchError(
            "At least one provenance field (commit, command, ci_job, url, artifact_sha256) is required."
        )

    now = utc_now()
    evidence_id = _next_evidence_id(ctrl)
    record: dict[str, Any] = {
        "schema_version": 1,
        "id": evidence_id,
        "task_id": task_id,
        "criterion_id": criterion_id,
        "result": result,
        "applicable": applicable,
        "collected_at": iso_utc(now),
        "collector": collector or default_actor(),
        "summary": summary.strip()[:2000],
        "provenance": provenance,
    }
    if expires_days is not None:
        if expires_days < 1:
            raise GitvouchError("--expires-days must be >= 1.")
        record["expires_at"] = iso_utc(now + timedelta(days=expires_days))

    write_json(ctrl / "evidence" / task_id / f"{evidence_id}.json", record)
    return record


def run_evidence_command(
    root: Path,
    *,
    task_id: str,
    criterion_id: str,
    command: str,
    collector: str | None = None,
    expires_days: int | None = None,
    timeout: int = 300,
) -> tuple[dict[str, Any], int]:
    """Execute a real verification command and persist tamper-evident pass/fail provenance."""
    proc = subprocess.run(
        command,
        cwd=root,
        shell=True,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    combined = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    digest = hashlib.sha256(combined.encode("utf-8", errors="replace")).hexdigest()
    tail_lines = [line for line in combined.strip().splitlines()[-8:] if line.strip()]
    tail = " | ".join(tail_lines)
    summary = f"Command exited {proc.returncode}: {command}"
    if tail:
        summary = f"{summary} — {tail}"

    provenance: dict[str, Any] = {
        "command": command,
        "exit_code": proc.returncode,
        "artifact_sha256": digest,
    }
    provenance.update(_git_provenance(root))

    record = add_evidence(
        root,
        task_id=task_id,
        criterion_id=criterion_id,
        result="pass" if proc.returncode == 0 else "fail",
        summary=summary[:2000],
        provenance=provenance,
        collector=collector or f"gitvouch-run:{default_actor()}",
        expires_days=expires_days,
    )
    return record, proc.returncode


def review_memory(root: Path, *, note: str, basis: str | None = None) -> dict[str, Any]:
    config = _load_config(root)
    mem = _memory_root(root, config)
    today = utc_now().date().isoformat()

    snap_path = mem / "state_snapshot.json"
    state = load_json(snap_path)
    state["last_reviewed"] = today
    if basis:
        state.setdefault("freshness", {})["basis"] = basis.strip()
    write_json(snap_path, state)

    current_path = mem / "current_state.md"
    current_text = current_path.read_text(encoding="utf-8")
    updated_current, count = re.subn(
        r"(\*\*Last reviewed\*\*:\s*)[0-9]{4}-[0-9]{2}-[0-9]{2}",
        rf"\g<1>{today}",
        current_text,
    )
    if count == 0 and today not in updated_current:
        updated_current = f"- **Last reviewed**: {today}\n\n" + updated_current
    current_path.write_text(updated_current, encoding="utf-8")

    log_path = mem / "operation_log.md"
    log_text = log_path.read_text(encoding="utf-8")
    heading = f"## {today}"
    entry = f"- {note.strip()}\n"
    if heading in log_text:
        log_text = log_text.rstrip() + "\n" + entry
    else:
        log_text = log_text.rstrip() + f"\n\n{heading}\n\n{entry}"
    log_path.write_text(log_text, encoding="utf-8")

    return {"last_reviewed": today, "note": note.strip()}


def collect_status(root: Path) -> dict[str, Any]:
    root = root.resolve()
    config = _load_config(root)
    report = validate_repository(root)
    status: dict[str, Any] = {
        "project_name": config["project_name"],
        "profile": config["profile"],
        "valid": report.ok,
        "failure_count": len(report.failures),
        "warning_count": len(report.warnings),
        "memory_age_days": report.memory_age_days,
        "progress": report.progress,
        "tasks": [],
    }
    if config["control"].get("enabled"):
        ctrl = _control_root(root, config)
        tasks_dir = ctrl / "tasks"
        now = utc_now()
        task_map: dict[str, tuple[Path, dict[str, Any]]] = {}
        if tasks_dir.is_dir():
            for path in sorted(tasks_dir.glob("*.json")):
                task = load_json(path)
                task_map[task["id"]] = (path, task)
                ev = _load_task_evidence(ctrl, task["id"])
                passed_ac = 0
                for criterion in task["acceptance_criteria"]:
                    valid_item, _ = evaluate_criterion_evidence(
                        task, criterion, ev, at_time=now, now=now
                    )
                    if valid_item is not None:
                        passed_ac += 1
                status["tasks"].append(
                    {
                        "id": task["id"],
                        "milestone_id": task["milestone_id"],
                        "title": task["title"],
                        "state": task["state"],
                        "weight": task["weight"],
                        "blocked": bool(task["active_blockers"]),
                        "active_blockers": task["active_blockers"],
                        "criteria_verified": passed_ac,
                        "criteria_total": len(task["acceptance_criteria"]),
                    }
                )
        status["progress"] = calculate_progress(task_map)
    return status
