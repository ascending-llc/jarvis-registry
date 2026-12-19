---
applyTo: "**"
excludeAgent: "cloud-agent"
description: "Code review rules for Jarvis Registry: duplicate code and code structure."
---

# Jarvis Registry code review rules

Use these rules when you review a pull request.
`AGENTS.md` gives the workspace boundaries and conventions. These rules tell you what to flag in a review.
Write a comment only if you can give the file and the line.
Write one problem in each comment.
Start each comment with the rule number, for example "Rule 1:".

## Rule 1: Duplicate and near-duplicate code

- If a pull request adds a function, a class, a helper or a constant, search the repository for code that does the same task.
- If you find code that does the same task, write a comment. Give the path and the name of the existing code, and tell the author to use it.
- Do not write a duplicate comment without a path. A claim without a path is noise.
- If two new functions in the pull request do the same task with small differences (a different parameter, an endpoint or a field name), tell the author to make one function with a parameter.
- If two or more of `registry`, `auth-server`, `workflow-worker` and `skill-scan-worker` need the same code, tell the author to put it in `registry-pkgs/src/registry_pkgs/` and import it from there. Do not accept a copy in each workspace.
- Search these places first, because the team uses them most:
  - `registry-pkgs/src/registry_pkgs/core/` (config, exceptions, JWT and scope helpers, logging).
  - `registry-pkgs/src/registry_pkgs/database/` (MongoDB and Redis clients, `guarded_set`, transactions).
  - `registry-pkgs/src/registry_pkgs/telemetry/` (timing and metrics decorators).
  - `registry/src/registry/services/` (lookups of servers, users and access control entries).
  - `registry/src/registry/utils/`.
- Do not flag test fixtures, generated code or migrations in `registry_pkgs/migrations/versions/`.

## Rule 2: Keep the existing code structure

- Route handlers go in `registry/src/registry/api/` (in `auth-server`, `auth_server/routes/`). A route handler only parses the request and calls a service.
  If a route handler has business logic or a database query, tell the author to move it to the service in `services/`. Name the service file.
- Business logic and database access go in `services/`.
- Beanie Document models go only in `registry-pkgs/src/registry_pkgs/models/`. If a pull request adds a Document model in another workspace, tell the author to move it.
- API request and response models go in `registry/src/registry/schemas/`. In `auth-server`, they go in `auth_server/models/`.
- Shared helpers go in `utils/` of the workspace, or in `registry-pkgs` if more than one workspace uses them.
- Dependencies flow one way. `registry`, `auth-server`, `workflow-worker` and `skill-scan-worker` import from `registry-pkgs`. They never import from each other. `registry-pkgs` never imports from them. If an import breaks this, write a comment.
- If a pull request adds a new top-level folder, or a second folder for the same kind of code (for example `helpers/` next to `utils/`), write a comment.
- If a pull request adds a second version of a module (for example `server_service_v2.py`), tell the author to keep one.
- When you ask the author to move code, give the destination path.

## Severity

- Write `[blocking]` only for a defect, a security problem, data loss, a broken contract or a dependency that flows the wrong way.
- Write `[nit]` for a small issue that the author can ignore.
- Do not comment on personal style if no rule asks for it.
