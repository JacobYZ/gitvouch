---
name: gitvouch
description: Use gitvouch to manage Git-native acceptance-criteria locks, evidence-gated task verification, and durable repo memory so coding agents never self-certify unverified work.
---

# gitvouch Agent Workflow

Use this skill whenever a repository contains `.gitvouch/config.json`.

## Session Startup

1. Read `AGENTS.md` and `.gitvouch/memory/current_state.md` and `.gitvouch/memory/decisions.md`.
2. Run `gitvouch status` and `gitvouch check` before editing code.
3. Never treat prose plans or unchecked claims as verified facts.

## Executing Tasks Safely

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
