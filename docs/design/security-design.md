# Security Control Design

Security in the registry is layered. Each layer has a distinct responsibility, and they compose in a fixed order on every request. This design aligns with [enterprise AI governance best practices](https://exploreagentic.ai/ai-governance/) and the [Jarvis AI Guardrails](https://ascendingdc.com/jarvis-ai/guardrails/) model for governed AI deployment.

---

## The Four Layers

```
Incoming Request
       │
       ▼
┌─────────────────────────────────────────────────────────┐
│ 1. Authentication (UnifiedAuthMiddleware)                │
│    Who are you? Validates JWT or session cookie.         │
│    Sets request.state.user (UserContextDict).            │
│    Rejects unauthenticated requests to protected paths.  │
└────────────────────────┬────────────────────────────────┘
                         │ authenticated
                         ▼
┌─────────────────────────────────────────────────────────┐
│ 2. Authorization / RBAC (ScopePermissionMiddleware)      │
│    What can you do? Checks scopes against scopes.yml.    │
│    Returns 403 if the user's token lacks the required    │
│    scope for the requested endpoint + HTTP method.       │
└────────────────────────┬────────────────────────────────┘
                         │ scope allowed
                         ▼
┌─────────────────────────────────────────────────────────┐
│ 3. Resource ACL (ACLService in service layer)            │
│    Can you access this specific resource?                │
│    Checks RegistryAclEntry records in MongoDB.           │
│    Filters or rejects based on VIEW/EDIT/DELETE bits.    │
└────────────────────────┬────────────────────────────────┘
                         │ ACL permits
                         ▼
┌─────────────────────────────────────────────────────────┐
│ 4. Business Logic                                        │
│    Executes; returns data or mutates state.              │
└─────────────────────────────────────────────────────────┘
```

---

## 1. Authentication

`UnifiedAuthMiddleware` runs on every request. It accepts two credential forms:

- **JWT Bearer token** — signed HS256 or RS256 token issued by the auth server or a trusted IdP (Keycloak, Cognito, Entra ID). Verified via `verify_access_token()` / `decode_jwt()`.
- **Session cookie** — after OAuth2 login, the browser sends `__Host-jarvis_registry_session` for authentication. The refresh endpoint uses `__Host-jarvis_registry_refresh` to renew the session.

With `SESSION_COOKIE_SECURE=true`, Registry accepts only the prefixed cookie names. All five Registry cookies use `Secure`, `SameSite=Lax`, `Path=/` and no `Domain`. This includes the temporary login cookies `__Host-registry_oauth2_code_verifier` and `__Host-registry_oauth2_state_nonce`. Only `__Host-jarvis_registry_csrf` is readable by JavaScript. For local HTTP, `SESSION_COOKIE_SECURE=false` removes the `__Host-` prefix and `Secure` attribute.

On success, identity and group membership are stored in `request.state.user` as a `UserContextDict`. Public paths include health checks and the Registry login redirect. The [MCP OAuth callback](mcp-oauth-callback-api.md) and [GitHub skill sync callback](skill-sync-source-api.md#8-oauth-callback) require a Registry session. A browser without a valid session goes through login before Registry checks the endpoint scope and flow owner.

Identity provider setup: [Entra ID Implementation](entra-id-implementation.md) | [`docs/cognito.md`](../cognito.md)

---

## 2. Authorization — RBAC via Scopes

`ScopePermissionMiddleware` runs immediately after authentication. It answers: **does this user's role allow calling this endpoint?**

The scope system is configured entirely in `registry-pkgs/src/registry_pkgs/scopes.yml` with no code changes required. Four roles are built in:

| Role | Description |
|---|---|
| `jarvis-registry-admin` | Full access including system ops |
| `jarvis-registry-power-user` | Manage and share servers and agents, read federations |
| `jarvis-registry-user` | Create, update and delete native servers and agents, read federations |
| `jarvis-registry-read-only` | Read-only |

Scopes are resolved from the JWT: explicit `scope` claims take precedence; otherwise IdP group membership is expanded via `group_mappings`. This prevents down-scoped tokens from being silently upgraded.

Full scope catalog and configuration guide: [RBAC & Scope System](scopes.md)

---

## 3. Resource-Level ACL

Scopes control endpoint access. ACL controls **which specific resource instances** a user can see or modify.

Every protected resource (MCP server, A2A agent, federation) has ACL entries in MongoDB (`RegistryAclEntry`). Each entry records:

- **Principal**: a user, a group, or `public`
- **Resource**: type (`mcpServer`, `agent`, `federation`, …) + ObjectId
- **Permission bits**: `VIEW (1)`, `EDIT (3)`, `DELETE / OWNER (15)`

The `ACLService` in `registry/src/registry/services/access_control_service.py` handles all ACL reads and writes. Service layer code calls it before returning or mutating any resource data.

When a resource is created, the creator is automatically granted `OWNER` permission. Resources default to **private** — not visible to anyone else until explicitly shared.

ACL data model and API: [ACL Service Design](acl-connector-service.md)

---

## How They Work Together — An Example

A user with `jarvis-registry-user` role calls `GET /api/v1/servers`:

1. **Auth**: JWT validated → `request.state.user` populated with user identity + groups.
2. **RBAC**: `servers-read` scope covers `GET /servers` → user's group maps to that scope → allowed.
3. **ACL**: `ACLService.find_accessible_resources()` returns only the server documents where the user has at least `VIEW (1)` permission.
4. **Response**: filtered list of servers the user is entitled to see.

If the same user calls `PUT /api/v1/permissions/mcpServer/{id}` (sharing), step 2 fails immediately — `servers-share` scope is not in their role — and a `403` is returned before the service layer is ever reached.
