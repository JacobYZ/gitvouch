# Agent Instructions — proxmox-iac-demo

## Repository Governance (`gitvouch`)

This repository uses `.gitvouch/config.json` as its Git-native source of truth.

1. Read `.gitvouch/memory/current_state.md` and `.gitvouch/memory/decisions.md` before changes.
2. Never mark a task `verified` without capturing real evidence (`gitvouch evidence run` or `add`).
3. Never edit acceptance criteria after a task enters `ready` — they are snapshotted in `.gitvouch/control/events/`.
4. Run `gitvouch check` before finishing any change.
