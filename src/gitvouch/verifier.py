"""Deterministic, offline verifier for gitvouch control and memory contracts."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from .core import (
    ALLOWED_TRANSITIONS,
    CONFIG_PATH,
    EVENT_FILENAME,
    FORWARD_TRANSITIONS,
    IMPLEMENTED_STATES,
    TERMINAL_STATES,
    ValidationReport,
    load_json,
    load_schema,
    normalized_criteria,
    parse_time,
    repo_path,
    schema_failures,
)


def _load_records(
    directory: Path,
    schema: dict[str, Any],
    label: str,
    failures: list[str],
    *,
    recursive: bool = False,
) -> list[tuple[Path, dict[str, Any]]]:
    if not directory.is_dir():
        failures.append(f"Required {label} directory is missing: {directory}.")
        return []
    pattern = "**/*.json" if recursive else "*.json"
    records: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(directory.glob(pattern)):
        try:
            record = load_json(path)
        except (OSError, json.JSONDecodeError) as exc:
            failures.append(f"Cannot load {label} record {path}: {exc}.")
            continue
        item_failures = schema_failures(record, schema, f"{label} {path.name}")
        failures.extend(item_failures)
        if not item_failures and isinstance(record, dict):
            records.append((path, record))
    return records


def _index_records(
    records: list[tuple[Path, dict[str, Any]]],
    label: str,
    failures: list[str],
) -> dict[str, tuple[Path, dict[str, Any]]]:
    indexed: dict[str, tuple[Path, dict[str, Any]]] = {}
    for path, record in records:
        record_id = str(record["id"])
        if record_id in indexed:
            failures.append(f"Duplicate {label} ID: {record_id}.")
        else:
            indexed[record_id] = (path, record)
    return indexed


def evaluate_criterion_evidence(
    task: dict[str, Any],
    criterion: dict[str, Any],
    candidates: list[dict[str, Any]],
    *,
    at_time: datetime,
    now: datetime,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Return the first valid passing evidence for a criterion or disqualification reasons."""
    failures_dummy: list[str] = []
    reasons: list[str] = []
    for item in candidates:
        if item["task_id"] != task["id"] or item["criterion_id"] != criterion["id"]:
            continue
        if item["applicable"] is not True:
            reasons.append(f"{item['id']} is marked not applicable")
            continue
        if item["result"] != "pass":
            reasons.append(f"{item['id']} has result={item['result']}")
            continue
        collected = parse_time(
            item["collected_at"], f"Evidence {item['id']} collected_at", failures_dummy
        )
        if collected is None:
            reasons.append(f"{item['id']} has invalid collected_at")
            continue
        if collected > at_time:
            reasons.append(f"{item['id']} was collected after verification")
            continue
        expires_text = item.get("expires_at")
        if expires_text:
            expires = parse_time(expires_text, f"Evidence {item['id']} expires_at", failures_dummy)
            if expires is None:
                reasons.append(f"{item['id']} has invalid expires_at")
                continue
            if expires <= at_time:
                reasons.append(f"{item['id']} was expired at verification")
                continue
            if expires <= now:
                reasons.append(f"{item['id']} is now expired")
                continue
        max_age_days = criterion.get("max_age_days")
        if max_age_days is not None:
            max_age = timedelta(days=max_age_days)
            if at_time - collected > max_age:
                reasons.append(f"{item['id']} exceeded max_age_days at verification")
                continue
            if now - collected > max_age:
                reasons.append(f"{item['id']} now exceeds max_age_days")
                continue
        return item, []
    return None, reasons


def _verify_evidence_gate(
    task: dict[str, Any],
    event: dict[str, Any],
    event_time: datetime,
    evidence: dict[str, tuple[Path, dict[str, Any]]],
    now: datetime,
    failures: list[str],
) -> None:
    referenced_ids = event["details"]["evidence_ids"]
    referenced: list[dict[str, Any]] = []
    for evidence_id in referenced_ids:
        item = evidence.get(evidence_id)
        if item is None:
            failures.append(
                f"Task {task['id']} verification references missing evidence {evidence_id}."
            )
            continue
        referenced.append(item[1])

    for criterion in task["acceptance_criteria"]:
        valid_item, reasons = evaluate_criterion_evidence(
            task,
            criterion,
            referenced,
            at_time=event_time,
            now=now,
        )
        if valid_item is None:
            suffix = f" ({'; '.join(reasons)})" if reasons else ""
            failures.append(
                f"Task {task['id']} criterion {criterion['id']} lacks valid passing "
                f"verification evidence{suffix}."
            )


def _replay_task(
    task: dict[str, Any],
    events: list[tuple[Path, dict[str, Any], datetime]],
    tasks: dict[str, tuple[Path, dict[str, Any]]],
    verified_at: dict[str, datetime],
    evidence: dict[str, tuple[Path, dict[str, Any]]],
    now: datetime,
    failures: list[str],
) -> set[str]:
    task_id = task["id"]
    if not events:
        failures.append(f"Task {task_id} has no events.")
        return set()

    events = sorted(events, key=lambda item: (item[2], item[1]["event_id"]))
    first_path, first, first_time = events[0]
    if first["type"] != "task_created":
        failures.append(f"Task {task_id} first event is not task_created: {first_path}.")
        return set()
    if any(event["type"] == "task_created" for _, event, _ in events[1:]):
        failures.append(f"Task {task_id} has more than one task_created event.")

    current_state = first["details"]["state"]
    current_scope = first["details"]["scope"]
    current_weight = first["details"]["weight"]
    current_owners = first["details"]["owners"]
    active_blockers: set[str] = set()

    created_at = parse_time(task["created_at"], f"Task {task_id} created_at", failures)
    if created_at is not None and created_at != first_time:
        failures.append(f"Task {task_id} created_at does not match its first event.")

    for _path, event, event_time in events[1:]:
        event_type = event["type"]
        details = event["details"]
        if current_state in TERMINAL_STATES:
            failures.append(
                f"Task {task_id} has event {event['event_id']} after terminal state "
                f"{current_state}."
            )
            continue

        if event_type == "task_created":
            continue
        if event_type == "state_transition":
            source = details["from"]
            target = details["to"]
            if source != current_state:
                failures.append(
                    f"Task {task_id} event {event['event_id']} starts at {source}, "
                    f"but replay state is {current_state}."
                )
                continue
            if target not in ALLOWED_TRANSITIONS[current_state]:
                failures.append(f"Task {task_id} has illegal transition {source} -> {target}.")
                continue
            if active_blockers and (source, target) in FORWARD_TRANSITIONS:
                failures.append(
                    f"Task {task_id} cannot advance {source} -> {target} while blocked "
                    f"by {sorted(active_blockers)}."
                )
                continue
            if target == "ready":
                criterion_ids = [item["id"] for item in task["acceptance_criteria"]]
                if not criterion_ids:
                    failures.append(f"Task {task_id} entered ready without acceptance criteria.")
                if sorted(details.get("acceptance_criteria_ids", [])) != sorted(criterion_ids):
                    failures.append(
                        f"Task {task_id} ready event acceptance criteria IDs do not match "
                        "the task record."
                    )
                criterion_snapshot = details.get("acceptance_criteria_snapshot")
                if criterion_snapshot is None:
                    failures.append(
                        f"Task {task_id} ready event {event['event_id']} is missing "
                        "acceptance_criteria_snapshot."
                    )
                elif normalized_criteria(criterion_snapshot) != normalized_criteria(
                    task["acceptance_criteria"]
                ):
                    failures.append(
                        f"Task {task_id} acceptance criteria were modified after entering ready "
                        f"(tamper detected vs snapshot in {event['event_id']})."
                    )
                if sorted(details.get("dependency_ids", [])) != sorted(task["dependencies"]):
                    failures.append(
                        f"Task {task_id} ready event dependencies do not match the task record."
                    )
                for dependency_id in task["dependencies"]:
                    dependency = tasks.get(dependency_id)
                    if dependency is None:
                        continue
                    dependency_time = verified_at.get(dependency_id)
                    if dependency[1]["state"] != "verified" or dependency_time is None:
                        failures.append(
                            f"Task {task_id} entered ready before dependency "
                            f"{dependency_id} was verified."
                        )
                    elif dependency_time > event_time:
                        failures.append(
                            f"Task {task_id} entered ready before dependency "
                            f"{dependency_id}'s verification event."
                        )
            if target == "verified":
                _verify_evidence_gate(task, event, event_time, evidence, now, failures)
            current_state = target
        elif event_type == "blocker_added":
            blocker_id = details["blocker_id"]
            if blocker_id in active_blockers:
                failures.append(f"Task {task_id} adds already-active blocker {blocker_id}.")
            active_blockers.add(blocker_id)
        elif event_type == "blocker_resolved":
            blocker_id = details["blocker_id"]
            if blocker_id not in active_blockers:
                failures.append(f"Task {task_id} resolves inactive blocker {blocker_id}.")
            active_blockers.discard(blocker_id)
        elif event_type == "assignment_changed":
            if details["before"] != current_owners:
                failures.append(
                    f"Task {task_id} assignment event {event['event_id']} has stale before value."
                )
            current_owners = details["after"]
        elif event_type == "scope_changed":
            if details["before"] != current_scope:
                failures.append(
                    f"Task {task_id} scope event {event['event_id']} has stale before value."
                )
            current_scope = details["after"]
        elif event_type == "weight_changed":
            if current_state != "proposed":
                failures.append(f"Task {task_id} weight changed after leaving proposed state.")
            if details["before"] != current_weight:
                failures.append(
                    f"Task {task_id} weight event {event['event_id']} has stale before value."
                )
            current_weight = details["after"]

    comparisons = (
        ("state", current_state, task["state"]),
        ("scope", current_scope, task["scope"]),
        ("weight", current_weight, task["weight"]),
        ("owners", current_owners, task["owners"]),
        ("active_blockers", sorted(active_blockers), sorted(task["active_blockers"])),
    )
    for field_name, replayed, recorded in comparisons:
        if replayed != recorded:
            failures.append(
                f"Task {task_id} {field_name} does not match event replay: "
                f"{recorded!r} != {replayed!r}."
            )

    updated_at = parse_time(task["updated_at"], f"Task {task_id} updated_at", failures)
    if updated_at is not None and updated_at != events[-1][2]:
        failures.append(f"Task {task_id} updated_at does not match its latest event.")
    return active_blockers


def calculate_progress(tasks: dict[str, tuple[Path, dict[str, Any]]]) -> dict[str, int]:
    eligible = [
        task for _, task in tasks.values() if task["state"] not in {"cancelled", "superseded"}
    ]
    eligible_weight = sum(task["weight"] for task in eligible)
    implemented_weight = sum(
        task["weight"] for task in eligible if task["state"] in IMPLEMENTED_STATES
    )
    verified_weight = sum(task["weight"] for task in eligible if task["state"] == "verified")
    debt_weight = sum(
        task["weight"] for task in eligible if task["state"] in {"implemented", "verifying"}
    )
    return {
        "eligible_weight": eligible_weight,
        "implemented_weight": implemented_weight,
        "verified_weight": verified_weight,
        "verification_debt_weight": debt_weight,
    }


def _find_dependency_cycles(tasks: dict[str, tuple[Path, dict[str, Any]]]) -> list[list[str]]:
    cycles: list[list[str]] = []
    visited: set[str] = set()
    active: list[str] = []
    active_set: set[str] = set()

    def visit(task_id: str) -> None:
        if task_id in active_set:
            start = active.index(task_id)
            cycle = active[start:] + [task_id]
            if cycle not in cycles:
                cycles.append(cycle)
            return
        if task_id in visited:
            return
        active.append(task_id)
        active_set.add(task_id)
        for dependency_id in tasks[task_id][1]["dependencies"]:
            if dependency_id in tasks:
                visit(dependency_id)
        active.pop()
        active_set.remove(task_id)
        visited.add(task_id)

    for task_id in tasks:
        visit(task_id)
    return cycles


def _validate_memory(
    root: Path,
    config: dict[str, Any],
    now: datetime,
    report: ValidationReport,
) -> None:
    mem_cfg = config["memory"]
    if not mem_cfg.get("enabled"):
        return

    try:
        mem_root = repo_path(root, mem_cfg["root"])
    except ValueError as exc:
        report.failures.append(f"Invalid memory root: {exc}.")
        return

    required_docs = {
        "state_snapshot": mem_root / "state_snapshot.json",
        "current_state": mem_root / "current_state.md",
        "decisions": mem_root / "decisions.md",
        "operation_log": mem_root / "operation_log.md",
        "runbook": mem_root / "runbook.md",
    }
    for name, path in required_docs.items():
        if not path.is_file():
            report.failures.append(
                f"Required memory file {name!r} is missing: {path.relative_to(root)}."
            )

    snap_path = required_docs["state_snapshot"]
    if not snap_path.is_file():
        return

    try:
        state = load_json(snap_path)
    except (OSError, json.JSONDecodeError) as exc:
        report.failures.append(f"Cannot load memory state snapshot: {exc}.")
        return

    report.failures.extend(schema_failures(state, load_schema("state"), "memory state_snapshot"))
    if isinstance(state.get("project"), dict):
        state_name = state["project"].get("name")
        if state_name != config["project_name"]:
            report.failures.append(
                "Config project_name does not match memory state_snapshot project.name: "
                f"{config['project_name']!r} != {state_name!r}."
            )

    reviewed_text = str(state.get("last_reviewed", ""))
    try:
        reviewed = date.fromisoformat(reviewed_text)
    except ValueError:
        reviewed = None

    if reviewed is not None:
        age = (now.date() - reviewed).days
        report.memory_age_days = age
        if age < 0:
            report.failures.append(f"Memory last_reviewed is in the future: {reviewed_text}.")
        elif age > mem_cfg["warn_after_days"]:
            report.warnings.append(
                f"Memory state was last reviewed {reviewed_text} ({age} days ago; "
                f"threshold {mem_cfg['warn_after_days']} days)."
            )

        current_state = required_docs["current_state"]
        if current_state.is_file() and reviewed_text not in current_state.read_text(
            encoding="utf-8"
        ):
            report.failures.append(
                f"Memory current_state.md does not contain last_reviewed date {reviewed_text}."
            )
        operation_log = required_docs["operation_log"]
        if operation_log.is_file() and f"## {reviewed_text}" not in operation_log.read_text(
            encoding="utf-8"
        ):
            report.failures.append(f"Memory operation_log.md has no '## {reviewed_text}' heading.")


def _validate_control(
    root: Path,
    config: dict[str, Any],
    now: datetime,
    report: ValidationReport,
) -> None:
    ctrl_cfg = config["control"]
    if not ctrl_cfg.get("enabled"):
        return

    try:
        ctrl_root = repo_path(root, ctrl_cfg["root"])
    except ValueError as exc:
        report.failures.append(f"Invalid control root: {exc}.")
        return

    project_path = ctrl_root / "project.json"
    if not project_path.is_file():
        report.failures.append(
            f"Required project record is missing: {project_path.relative_to(root)}."
        )
        return

    try:
        project = load_json(project_path)
    except (OSError, json.JSONDecodeError) as exc:
        report.failures.append(f"Cannot load project record: {exc}.")
        return

    report.failures.extend(schema_failures(project, load_schema("project"), "project"))
    if not report.ok:
        return

    if project["name"] != config["project_name"]:
        report.failures.append(
            "Config project_name does not match control project.name: "
            f"{config['project_name']!r} != {project['name']!r}."
        )

    milestone_records = _load_records(
        ctrl_root / "milestones", load_schema("milestone"), "milestone", report.failures
    )
    task_records = _load_records(ctrl_root / "tasks", load_schema("task"), "task", report.failures)
    event_records = _load_records(
        ctrl_root / "events", load_schema("event"), "event", report.failures, recursive=True
    )
    evidence_records = _load_records(
        ctrl_root / "evidence", load_schema("evidence"), "evidence", report.failures, recursive=True
    )

    milestones = _index_records(milestone_records, "milestone", report.failures)
    tasks = _index_records(task_records, "task", report.failures)
    evidence = _index_records(evidence_records, "evidence", report.failures)

    for record_id, (path, _) in milestones.items():
        if path.stem != record_id:
            report.failures.append(f"Milestone filename {path.name} does not match ID {record_id}.")
    for record_id, (path, task) in tasks.items():
        if path.stem != record_id:
            report.failures.append(f"Task filename {path.name} does not match ID {record_id}.")
        criterion_ids = [item["id"] for item in task["acceptance_criteria"]]
        if len(criterion_ids) != len(set(criterion_ids)):
            report.failures.append(f"Task {record_id} has duplicate acceptance criterion IDs.")
        if record_id in task["dependencies"]:
            report.failures.append(f"Task {record_id} depends on itself.")
        for dependency_id in task["dependencies"]:
            if dependency_id not in tasks:
                report.failures.append(
                    f"Task {record_id} references missing dependency {dependency_id}."
                )
    for cycle in _find_dependency_cycles(tasks):
        report.failures.append(f"Task dependency cycle detected: {' -> '.join(cycle)}.")

    for record_id, (path, item) in evidence.items():
        if path.stem != record_id:
            report.failures.append(f"Evidence filename {path.name} does not match ID {record_id}.")
        if path.parent.name != item["task_id"]:
            report.failures.append(
                f"Evidence {record_id} is stored under {path.parent.name}, not {item['task_id']}."
            )
        if item["task_id"] not in tasks:
            report.failures.append(
                f"Evidence {record_id} references missing task {item['task_id']}."
            )
        else:
            criteria = {c["id"] for c in tasks[item["task_id"]][1]["acceptance_criteria"]}
            if item["criterion_id"] not in criteria:
                report.failures.append(
                    f"Evidence {record_id} references missing criterion "
                    f"{item['criterion_id']} on task {item['task_id']}."
                )
        collected = parse_time(
            item["collected_at"], f"Evidence {record_id} collected_at", report.failures
        )
        expires_text = item.get("expires_at")
        if collected is not None and expires_text:
            expires = parse_time(expires_text, f"Evidence {record_id} expires_at", report.failures)
            if expires is not None and expires <= collected:
                report.failures.append(
                    f"Evidence {record_id} expires_at must be after collected_at."
                )

    if set(project["milestone_ids"]) != set(milestones):
        report.failures.append(
            "Project milestone_ids do not match milestone records: "
            f"{sorted(project['milestone_ids'])} != {sorted(milestones)}."
        )

    listed_tasks: dict[str, str] = {}
    for milestone_id, (_, milestone) in milestones.items():
        for task_id in milestone["task_ids"]:
            previous = listed_tasks.get(task_id)
            if previous is not None:
                report.failures.append(
                    f"Task {task_id} appears in milestones {previous} and {milestone_id}."
                )
            listed_tasks[task_id] = milestone_id
            task_item = tasks.get(task_id)
            if task_item is None:
                report.failures.append(
                    f"Milestone {milestone_id} references missing task {task_id}."
                )
            elif task_item[1]["milestone_id"] != milestone_id:
                report.failures.append(
                    f"Task {task_id} names milestone {task_item[1]['milestone_id']}, not {milestone_id}."
                )
        if milestone["status"] == "completed":
            for task_id in milestone["task_ids"]:
                task_item = tasks.get(task_id)
                if task_item and task_item[1]["state"] not in TERMINAL_STATES:
                    report.failures.append(
                        f"Completed milestone {milestone_id} has non-terminal task {task_id}."
                    )
    for task_id in tasks:
        if task_id not in listed_tasks:
            report.failures.append(f"Task {task_id} does not appear in a milestone.")

    events_by_task: dict[str, list[tuple[Path, dict[str, Any], datetime]]] = {
        task_id: [] for task_id in tasks
    }
    event_ids: set[str] = set()
    verified_at: dict[str, datetime] = {}
    for path, event in event_records:
        event_id = event["event_id"]
        if event_id in event_ids:
            report.failures.append(f"Duplicate event ID: {event_id}.")
        event_ids.add(event_id)
        task_id = event["task_id"]
        if path.parent.name != task_id:
            report.failures.append(
                f"Event {event_id} is stored under {path.parent.name}, not {task_id}."
            )
        match = EVENT_FILENAME.fullmatch(path.name)
        event_time = parse_time(
            event["occurred_at"], f"Event {event_id} occurred_at", report.failures
        )
        if match is None:
            report.failures.append(f"Event filename has invalid form: {path.name}.")
        elif match.group("event_id") != event_id:
            report.failures.append(f"Event filename {path.name} does not match ID {event_id}.")
        elif event_time is not None:
            expected_ts = event_time.strftime("%Y%m%dT%H%M%SZ")
            if match.group("timestamp") != expected_ts:
                report.failures.append(f"Event filename {path.name} does not match occurred_at.")
        if task_id not in tasks:
            report.failures.append(f"Event {event_id} references missing task {task_id}.")
        elif event_time is not None:
            events_by_task[task_id].append((path, event, event_time))
            if event["type"] == "state_transition" and event["details"]["to"] == "verified":
                previous = verified_at.get(task_id)
                if previous is None or event_time < previous:
                    verified_at[task_id] = event_time

    for task_id, (_, task) in tasks.items():
        _replay_task(
            task,
            events_by_task[task_id],
            tasks,
            verified_at,
            evidence,
            now,
            report.failures,
        )

    referenced_evidence = {
        evidence_id
        for records in events_by_task.values()
        for _, event, _ in records
        if event["type"] == "state_transition"
        for evidence_id in event["details"]["evidence_ids"]
    }
    for evidence_id in sorted(set(evidence) - referenced_evidence):
        report.warnings.append(f"Evidence {evidence_id} is not referenced by a transition event.")

    report.progress = calculate_progress(tasks)


def validate_repository(root: Path, *, now: datetime | None = None) -> ValidationReport:
    report = ValidationReport()
    root = root.resolve()
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)

    cfg_path = root / CONFIG_PATH
    if not cfg_path.is_file():
        report.failures.append(
            f"Repository is not initialized for gitvouch (missing {CONFIG_PATH.as_posix()})."
        )
        return report

    try:
        config = load_json(cfg_path)
    except (OSError, json.JSONDecodeError) as exc:
        report.failures.append(f"Cannot load {CONFIG_PATH.as_posix()}: {exc}.")
        return report

    report.failures.extend(schema_failures(config, load_schema("config"), "config"))
    if not report.ok:
        return report

    try:
        entrypoint = repo_path(root, config["entrypoint"])
    except ValueError as exc:
        report.failures.append(f"Invalid entrypoint path: {exc}.")
        entrypoint = None

    if entrypoint is None or not entrypoint.is_file():
        report.failures.append(f"Required entrypoint is missing: {config['entrypoint']}.")
    else:
        entry_text = entrypoint.read_text(encoding="utf-8")
        if "gitvouch check" not in entry_text:
            report.failures.append(
                f"Entrypoint {config['entrypoint']} does not instruct agents to run 'gitvouch check'."
            )

    claude_path = root / "CLAUDE.md"
    if claude_path.is_file() and entrypoint is not None and entrypoint.name == "AGENTS.md":
        claude_text = claude_path.read_text(encoding="utf-8").strip()
        agents_text = entrypoint.read_text(encoding="utf-8").strip()
        if claude_text not in {"AGENTS.md", "@AGENTS.md", agents_text}:
            report.failures.append(
                "CLAUDE.md must symlink, import (@AGENTS.md), or match AGENTS.md."
            )

    _validate_memory(root, config, now_utc, report)
    _validate_control(root, config, now_utc, report)
    return report
