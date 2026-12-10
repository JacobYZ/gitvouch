---
name: gitvouch
description: Use gitvouch for zero-config test/contract tamper protection, Claude Code Stop hooks, or full Git-native acceptance-criteria and repo memory verification.
---

# gitvouch Agent Workflow

## 1. Guarded Verification (`gitvouch guard`)

When protecting tests or contracts without full `.gitvouch/` task initialization:

```bash
gitvouch guard --protect "tests/**" --cmd "pytest -q"
```

Rules for agents:
- Never modify, weaken, or delete files matching protected patterns unless explicitly instructed by a human operator.
- Never bypass a `claude-stop` or `pre-commit` block by suppressing tests; fix the underlying implementation until `gitvouch guard` passes.
- For uncommitted TDD test suites, lock snapshots with `gitvouch guard lock --protect "tests/**" --cmd "pytest -q"`.

## 2. Full Contract Workflow (`.gitvouch/config.json`)

Use this workflow whenever a repository contains `.gitvouch/config.json`.

### Session Startup

1. Read `AGENTS.md` and `.gitvouch/memory/current_state.md` and `.gitvouch/memory/decisions.md`.
2. Run `gitvouch status` and `gitvouch check` before editing code.
3. Never treat prose plans or unchecked claims as verified facts.

### Executing Tasks Safely

1. Never edit `acceptance_criteria` or `weight` on a task once it has entered `ready` (the ready event freezes `acceptance_criteria_snapshot` and tampering fails `gitvouch check`).
2. Advance states cleanly through the CLI (`gitvouch task start <ID>`, `gitvouch task implement <ID>`).
3. Capture real verification proof instead of claiming completion:
   ```bash
   gitvouch evidence run T-001 --criterion AC-1 --cmd "pytest -q"
   ```
   Or attach external CI evidence with `gitvouch evidence add`.
4. Only transition to `verified` once every criterion has valid, non-expired `pass` evidence:
   ```bash
   gitvouch task verify T-001
   ```
5. If an operation actually re-verifies system facts, refresh memory atomically:
   ```bash
   gitvouch memory review --note "Verified test suite and deployment endpoints"
   ```
6. Run `gitvouch check` before ending the session. Never fabricate evidence records or manually edit event files.
