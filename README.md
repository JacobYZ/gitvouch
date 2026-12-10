# gitvouch

**Stop AI coding agents from weakening tests or marking tasks "done" without proof.**

![gitvouch guard demo](https://raw.githubusercontent.com/JacobYZ/gitvouch/main/docs/demo.svg)

`gitvouch` gives Claude Code, Codex CLI, Cursor, and human engineers two composable layers in one zero-daemon Python CLI:

1. **Zero-config `guard` & hooks (10 seconds to adopt):** protect tests, schemas, or contracts against silent edits/deletes and force real verification commands before Claude stops or Git commits.
2. **Git-native task & memory contract (optional, for multi-session work):** lock acceptance criteria snapshots, record SHA-256 command receipts, calculate `verification_debt`, and enforce offline contract replay in CI.

- **No local daemon, no hidden Git sync branch, no database, no SaaS dashboard, no LLM-as-judge.**
- **One runtime dependency (`jsonschema`).** Works cleanly inside every `git worktree` and CI runner.

---

## 10-Second Quickstart (Zero Config)

Requires **Python 3.11+**. Nothing to initialize inside Git repositories.

### 1. Run One-Command Guard Check

Protect `tests/**` against unauthorized edits/deletes vs `HEAD` and run your test command:

```bash
uvx gitvouch guard --protect "tests/**" --cmd "pytest -q"
```

- If an agent quietly modifies or deletes any file matching `tests/**` (or creates an unexpected file without `--allow-added`), `gitvouch guard` **fails closed** and skips test execution.
- If protected files are untouched, `gitvouch` runs `--cmd` and exits non-zero if verification fails.
- Pass `--save-receipt` to write a Draft 2020-12 schema-validated receipt to `.gitvouch/guard_receipt.json`, or `--base origin/main` in CI PR checks.

### 2. Enforce Automatically in Claude Code or Git `pre-commit`

Install a Claude Code `Stop` hook in `.claude/settings.json`:

```bash
uvx gitvouch hook install --target claude \
  --protect "tests/**" \
  --cmd "pytest -q"
```

When Claude tries to finish a turn after modifying tests or leaving tests failing, `gitvouch hook claude-stop` returns `{"decision": "block", "reason": "..."}` (with a built-in `--max-blocks 3` loop cap stored outside the repo so working trees stay clean).

Or install a Git `pre-commit` hook (worktree-aware via `git rev-parse --git-path`):

```bash
uvx gitvouch hook install --target pre-commit \
  --protect "tests/**" \
  --cmd "pytest -q"
```

### 3. Protect Uncommitted TDD Tests (`guard lock`)

Writing tests before your first commit, or want an explicit human sign-off boundary? Snapshot exact SHA-256 digests first:

```bash
# 1. Human writes spec/tests and locks their SHA-256 hashes
uvx gitvouch guard lock --protect "tests/**" --cmd "pytest -q"

# 2. Agent implements code; guard checks against .gitvouch/guard.json
uvx gitvouch guard

# 3. Remove lockfile when tests are intentionally ready to edit
uvx gitvouch guard unlock
```

---

## Enforce in CI (GitHub Actions)

Use `mode: guard` for zero-config test protection against a PR base ref, or keep the default `mode: check` for full `.gitvouch/` contract validation:

```yaml
- uses: actions/checkout@v4
  with:
    fetch-depth: 0
- uses: JacobYZ/gitvouch@v0.2.0
  with:
    mode: guard
    protect: "tests/**"
    cmd: "pytest -q"
    base: "origin/main"
```

---

## Multi-Session Task Ledger & Repo Memory (`gitvouch init`)

After months of running Codex CLI and Claude Code on real infrastructure-as-code repositories, a second failure mode shows up across multi-day projects: an agent finishes session 1 with "mostly done", edits `TASKS.md` prose to fit what it built, or leaves `current_state.md` stale for session 2.

For multi-session repositories, `gitvouch init` adds an immutable event ledger and atomic repo memory under `.gitvouch/`:

- **Tamper-evident acceptance criteria:** transitioning a task to `ready` freezes an `acceptance_criteria_snapshot` into an append-only event file. If an agent quietly weakens a requirement later, `gitvouch check` fails closed.
- **Evidence-gated `verified`:** a task cannot enter `verified` unless every acceptance criterion has non-expired, applicable `pass` evidence with real provenance (`commit`, `command`, `exit_code`, `ci_job`, `artifact_sha256`).
- **Real `verification_debt`:** separates *implemented* work from *verified* work by replaying immutable events instead of trusting self-reported checkboxes.

```bash
# 1. Initialize .gitvouch/ and add the governance block to AGENTS.md
uvx gitvouch init --profile infrastructure

# 2. Define a task with explicit acceptance criteria
uvx gitvouch task new \
  --title "Add read-only drift supervision" \
  --scope "Daily OpenTofu plan receipts + independent watchdog" \
  --weight 3 \
  --criterion "Unit tests cover missing-receipt and exit-2 alerts" \
  --criterion "Ruff lint passes with zero warnings"

# 3. Freeze acceptance criteria & weight into an immutable event snapshot
uvx gitvouch task ready T-001
uvx gitvouch task start T-001
uvx gitvouch task implement T-001

# 4. Capture real execution proof and verify
uvx gitvouch evidence run T-001 --criterion AC-1 --cmd "python3 -m unittest discover -s tests"
uvx gitvouch evidence run T-001 --criterion AC-2 --cmd "uvx ruff check ."
uvx gitvouch task verify T-001
uvx gitvouch status
uvx gitvouch check
```

If anyone later weakens `AC-1` or forges `state: "verified"` without valid events/evidence:

```text
gitvouch check FAILED:
  - Task T-001 acceptance criteria were modified after entering ready (tamper detected vs snapshot in EVT-002).
```

### Repository Layout (`.gitvouch/`)

```text
.gitvouch/
├── config.json                                   # Project contract, enabled layers, freshness threshold
├── guard.json                                    # Optional SHA-256 snapshot created by `gitvouch guard lock`
├── control/
│   ├── project.json                              # Project metadata + milestone list
│   ├── milestones/M-001.json                     # Milestone membership & completion gate
│   ├── tasks/T-001.json                          # Current task state (must match event replay)
│   ├── events/T-001/20261204T120000Z--EVT-001.json  # Append-only immutable lifecycle events
│   └── evidence/T-001/E-001.json                 # Bounded verification evidence + provenance
└── memory/
    ├── state_snapshot.json                       # Machine-readable durable facts + last_reviewed
    ├── current_state.md                          # Human-readable current facts (synced with last_reviewed)
    ├── decisions.md                              # Architecture / operational decisions (ADRs)
    ├── operation_log.md                          # Append-only chronology (`## YYYY-MM-DD`)
    └── runbook.md                                # Repeatable operating procedures
AGENTS.md                                         # Canonical agent entrypoint
```

You can enable both layers (`--mode full`, default) or adopt either layer independently (`--mode control` or `--mode memory`). `gitvouch guard` also coexists cleanly inside `.gitvouch/`.

```yaml
# GitHub Actions (contract replay mode)
- uses: actions/checkout@v4
- uses: JacobYZ/gitvouch@v0.2.0
  with:
    strict-warnings: "false"
```

---

## Agent Skill Integration

Copy [`skill/gitvouch/SKILL.md`](skill/gitvouch/SKILL.md) into your Claude Code, Codex CLI, Cursor, or Antigravity skills directory so agents automatically respect guarded tests, capture real evidence, and run checks before closing turns.

---

## How `gitvouch` Compares

| Capability | `AGENTS.md` | `beads` (`bd`) | `spec-kit` | **`gitvouch`** |
| --- | --- | --- | --- | --- |
| Zero daemon / zero hidden sync branches | Yes | No (sync branch / DB) | Yes | **Yes** |
| Zero-config test tamper guard + Claude/Git hooks | No | No | No | **Yes** |
| Works out-of-the-box in Git worktrees | Yes | Needs workarounds | Yes | **Yes** |
| Immutable acceptance-criteria snapshot at `ready` | No | No | No | **Yes** |
| Evidence-gated `verified` with expiry & SHA-256 provenance | No | No | No | **Yes** |
| Deterministic `implemented` vs `verified` (`verification_debt`) | No | No | No | **Yes** |
| Durable operational memory with cross-file freshness sync | No | No | No | **Yes** |

### When NOT to Use `gitvouch`

Be honest about overhead:
- **Throwaway prototypes or 1-file scripts**: you probably do not even need `guard` yet.
- **Teams wanting a rich web UI / Kanban board**: `gitvouch` is deliberately a Git-native CLI and hook gate, not a Jira replacement.
- **Projects that want an LLM to judge whether code looks "good"**: `gitvouch` only performs deterministic, offline structural, file-hash, and provenance verification.

---

## Core Commands

| Command | Purpose |
| --- | --- |
| `gitvouch guard --protect ... --cmd "..."` | Zero-config tamper guard against Git `HEAD`/`--base` or `.gitvouch/guard.json` plus command execution |
| `gitvouch guard lock \| unlock` | Snapshot exact SHA-256 hashes of protected files into `.gitvouch/guard.json` (or remove it) |
| `gitvouch hook install --target claude \| pre-commit` | Install Claude Code `Stop` hook (`.claude/settings.json`) or Git `pre-commit` hook |
| `gitvouch hook claude-stop` | Claude Code `Stop` hook entrypoint (outputs `{"decision":"block"}` JSON on failure) |
| `gitvouch init` | Initialize `.gitvouch/` (`--mode full\|control\|memory`) and update `AGENTS.md` |
| `gitvouch milestone add` | Create a new milestone and register it in `project.json` |
| `gitvouch task new` | Create a `proposed` task with acceptance criteria and initial `task_created` event |
| `gitvouch task ready <ID>` | Validate verified deps & freeze `acceptance_criteria_snapshot` |
| `gitvouch task start\|implement\|verifying <ID>` | Advance task lifecycle via immutable events |
| `gitvouch task verify <ID>` | Evidence-gated transition to `verified` (fails closed if any criterion lacks valid proof) |
| `gitvouch task block\|unblock <ID>` | Add/resolve blockers (active blockers prevent forward transitions) |
| `gitvouch evidence run <ID> --criterion AC-1 --cmd "..."` | Run real command and store exit code, git SHA, dirty status, and output SHA-256 |
| `gitvouch evidence add <ID> ...` | Record external CI/manual provenance evidence with optional `--expires-days` |
| `gitvouch memory review --note "..."` | Atomically refresh `last_reviewed` across snapshot, `current_state.md`, and `operation_log.md` |
| `gitvouch status [--json]` | Show `implemented %`, `verified %`, `verification_debt`, and task evidence coverage |
| `gitvouch check [--strict-warnings] [--json]` | Full offline schema, replay, DAG, evidence-gate, and memory consistency check |

## Development

```bash
python3 -m pip install -e .
python3 -m unittest discover -s tests -v
uvx ruff format --check src tests
uvx ruff check src tests
```

## License

[MIT](LICENSE)
