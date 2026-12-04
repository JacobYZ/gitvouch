# Contributing

Contributions that strengthen determinism, schema clarity, cross-platform behavior, or CI integrations are welcome.

## Core Design Rules

1. **Zero daemon, zero hidden Git branches, zero LLM-as-judge.** Verification must remain 100% deterministic, offline, and inspectable with `git diff`.
2. **Minimal dependencies.** Keep runtime dependencies restricted to `jsonschema`.
3. **Fail closed on structural contradictions or missing evidence.**
4. Run checks locally before opening a pull request:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
uvx ruff check src tests
```
