"""Shared constants, path guards, timestamps, and JSON Schema validation for gitvouch."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError

CONFIG_PATH = Path(".gitvouch/config.json")
TERMINAL_STATES = {"verified", "cancelled", "superseded"}
IMPLEMENTED_STATES = {"implemented", "verifying", "verified"}
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "proposed": {"ready", "cancelled", "superseded"},
    "ready": {"in_progress", "cancelled", "superseded"},
    "in_progress": {"implemented", "ready", "cancelled", "superseded"},
    "implemented": {"verifying", "in_progress", "cancelled", "superseded"},
    "verifying": {"verified", "implemented", "in_progress"},
    "verified": set(),
    "cancelled": set(),
    "superseded": set(),
}
FORWARD_TRANSITIONS = {
    ("proposed", "ready"),
    ("ready", "in_progress"),
    ("in_progress", "implemented"),
    ("implemented", "verifying"),
    ("verifying", "verified"),
}
EVENT_FILENAME = re.compile(
    r"^(?P<timestamp>[0-9]{8}T[0-9]{6}Z)--(?P<event_id>EVT-[A-Z0-9][A-Z0-9-]{0,62})\.json$"
)


@dataclass
class ValidationReport:
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    progress: dict[str, int] = field(
        default_factory=lambda: {
            "eligible_weight": 0,
            "implemented_weight": 0,
            "verified_weight": 0,
            "verification_debt_weight": 0,
        }
    )
    memory_age_days: int | None = None

    @property
    def ok(self) -> bool:
        return len(self.failures) == 0


def utc_now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compact_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_schema(name: str) -> dict[str, Any]:
    text = (
        resources.files("gitvouch.schemas")
        .joinpath(f"{name}.schema.json")
        .read_text(encoding="utf-8")
    )
    return json.loads(text)


def repo_path(root: Path, value: str) -> Path:
    """Resolve a repository-relative path while rejecting absolute paths and traversal."""
    candidate_value = Path(value)
    if candidate_value.is_absolute():
        raise ValueError(f"absolute path is not allowed: {value!r}")
    root_resolved = root.resolve()
    candidate = (root_resolved / candidate_value).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"path escapes repository root: {value!r}") from exc
    return candidate


def parse_time(value: str, label: str, failures: list[str]) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        failures.append(f"{label} is not a valid ISO-8601 date-time: {value!r}.")
        return None
    if parsed.tzinfo is None:
        failures.append(f"{label} must include a UTC offset: {value!r}.")
        return None
    return parsed.astimezone(UTC)


def normalized_criteria(criteria: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compare criteria by stable ID without treating list ordering as semantic."""
    return sorted((dict(item) for item in criteria), key=lambda item: item["id"])


def schema_failures(instance: Any, schema: dict[str, Any], label: str) -> list[str]:
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        return [f"{label} schema is invalid: {exc.message}."]
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    failures: list[str] = []
    for error in sorted(validator.iter_errors(instance), key=lambda item: list(item.path)):
        location = ".".join(str(part) for part in error.path) or "<root>"
        failures.append(f"{label} {location}: {error.message}.")
    return failures
