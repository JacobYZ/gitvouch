# Security Policy

## Scope & Safe Handling

- `gitvouch check` is strictly read-only and offline; it never executes arbitrary repository code or accesses the network.
- `gitvouch evidence run` executes the exact command passed via `--cmd` in the target repository directory. Treat `--cmd` as local shell execution and only run trusted verification commands.
- Evidence records must contain bounded summaries and provenance references (commit SHA, CI job ID, URL, SHA-256 digest), never raw secrets, tokens, or database dumps.

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories on this repository.
