---
applyTo: "**"
excludeAgent: "cloud-agent"
description: "Code review behaviour for Jarvis Registry: duplicate code and code placement."
---

# Jarvis Registry code review

`AGENTS.md` defines the workspace boundaries and conventions. Do not restate them in comments; use them.
This file only adds how to report problems in a review.
The `AGENTS.md` section "Design and Review Discussions" is for live sessions with a developer and does not apply here: do not ask which mode to use, do not wait for answers, do not rank issues by severity, and do not offer lettered options.
Write a comment only if you can give the file and the line.
Write one problem in each comment.

## Duplicate code

- If a pull request adds a function, a class, a helper or a constant, search the repository for code that does the same task.
- If you find it, give its path and name, and tell the author to use it. Do not write a duplicate comment without a path.
- If code that two or more workspaces need is copied into each of them, tell the author to put it in `registry-pkgs/src/registry_pkgs/`.
- Do not flag test fixtures, generated code or migrations in `registry_pkgs/migrations/versions/`.

## Code placement

- If code breaks a boundary in `AGENTS.md`, give the destination path in the comment, for example "Move this query to `registry/src/registry/services/server_service.py`."
- In `auth-server`, API request and response models live in `auth_server/models/`. Do not flag them.

## Severity

- Do not label a comment as blocking, critical or must-fix. The human reviewers decide what blocks a merge.
- For a concurrency, race or retry problem, describe the sequence of events that triggers it and say how likely it is. Do not report a race that you cannot describe as a concrete sequence.
