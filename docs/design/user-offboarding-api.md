# User Offboarding API Design

This document specifies the admin-only user offboarding API (`DELETE /api/v1/users/{user_id}`) for operators and future frontend integrations.

---

## Endpoint & Authorization

| Property | Value |
|---|---|
| Method & Path | `DELETE /api/v1/users/{user_id}` |
| Required Scope | `users-admin` (`jarvis-registry-admin` role group only) |
| Authentication | Registry CRUD-session cookie (`jarvis_registry_session`). Bearer tokens in `Authorization` are rejected (`401`) on CRUD routes by `UnifiedAuthMiddleware`. |
| CSRF | Required (`X-CSRF-Token`, HMAC of the session cookie) by `CSRFMiddleware`. |

### Parameters

- **Path parameter `user_id`** (required): MongoDB ObjectId string of the user to offboard.
- **Query parameter `transfer_to`** (optional): MongoDB ObjectId string of an existing user who will receive `OWNER` permission on every Registry resource where `user_id` is currently the sole non-PUBLIC `OWNER`.

### Validation rules

- Admins cannot offboard themselves (`user_id == actor_user_id` → `400`).
- `transfer_to` cannot equal `user_id` and must reference an existing `users` document (`400` otherwise).
- Malformed ObjectIds return `400`.
- Callers without a `user_id` in their auth context receive `403`.
- Non-admin tokens (e.g. `jarvis-registry-power-user`) receive `403` from `ScopePermissionMiddleware`.

---

## Responses

### `200 OK` — `OffboardUserResponse`

Returned when the cascade completes, including when the user document was already deleted (idempotent retry).

```json
{
  "runsCancelled": 2,
  "schedulesDisabled": 1,
  "tokensDeleted": 4,
  "keysDeleted": 1,
  "consentClientsRevoked": 3,
  "ownershipsTransferred": 2,
  "aclEntriesDeleted": 7,
  "userDeleted": true
}
```

A second identical call returns `200` with zero counts and `"userDeleted": false`.

### `409 Conflict`

The endpoint returns two different `409` bodies. Tell them apart by the keys in `detail`: only the sole-owner conflict has `soleOwnedResources`, and only the concurrent-modification conflict has `error`.

#### Sole-owner conflict

When the target user is the sole non-PUBLIC `OWNER` of one or more Registry resources and `transfer_to` was not provided, the endpoint returns the sorted list of conflicting resources. The check in step 1 aborts **before any write**. This `409` is the only preview mechanism (there is no dry-run mode).

```json
{
  "detail": {
    "message": "User is the sole owner of 2 resource(s); specify transfer_to to transfer ownership",
    "soleOwnedResources": [
      {
        "resourceType": "mcpServer",
        "resourceId": "000000000000000000000001"
      },
      {
        "resourceType": "workflow",
        "resourceId": "000000000000000000000002"
      }
    ]
  }
}
```

Resources co-owned with another `USER` or `GROUP` `OWNER` are not considered sole-owned. A `PUBLIC` entry (which can only hold `VIEW`) does not count as another owner.

Step 4 rechecks ownership. If the last co-owner was removed after step 1, the same `409` is returned **after** steps 2 and 3 have completed: schedules are disabled, runs are cancelled, and credentials and consents are gone, but the ACL entries and the `users` document remain. The two cases look identical to the client, and the action is the same: retry with `transfer_to`.

#### Concurrent modification

Returned when ownership of one of the user's resources changed while step 4 was running. Steps 2 and 3 have completed; step 4 was rolled back. Retry the same request.

```json
{
  "detail": {
    "error": "concurrent_modification",
    "message": "Resource ownership changed concurrently; reload and retry"
  }
}
```

### Other Status Codes

| Status | Meaning |
|---|---|
| `400` | Malformed ObjectId, self-offboarding, `transfer_to == user_id`, or `transfer_to` user not found |
| `403` | Missing `users-admin` scope, missing CSRF header on cookie session, or missing caller `user_id` |
| `500` | Unexpected server error, including stored data that fails validation (`{"detail": "Internal server error"}`); safe to retry |

---

## Cascade Order & Idempotency

MongoDB and Redis cannot share a transaction, so every step is ordered and idempotent. If a request fails mid-cascade, retrying the exact same request completes the remaining steps without double-counting completed ones:

1. **Sole-owner check (read-only)**: Queries `RegistryAclEntry` for Registry resources where `user_id` is the sole non-PUBLIC `OWNER`. Raises `409` if any exist and `transfer_to` is omitted.
2. **Stop execution** (schedules first, so no schedule can start a run after the active runs were queried):
   - **Workflow schedules**: disables every enabled schedule with `run_as_user_id == user_id`, clears `next_run_at`, `locked_until`, and `lease_token` (breaking any in-flight worker lease fence), and records `disabled_reason = "USER_OFFBOARDED"`. Already-disabled schedules are untouched so retries report `0` and preserve existing reasons.
   - **Active workflow runs** (`RUNNING`, `PAUSED`, `AWAITING_APPROVAL` with `pending_directive != CANCEL`): arms `pending_directive = CANCEL` via `WorkflowControlService.send_cancel`. Tolerates `400`/`404`/`409` if a run finished or disappeared concurrently.
3. **Revoke credentials & Redis state**:
   - Deletes all MongoDB `tokens` and `keys` documents with `userId == user_id`.
   - Purges all Redis `client_info` cache keys (`mcpgw:client:{user_id}:*`) and every consent hash in `consent_store` (including non-revocable categories such as `REGISTRY_APP` and `HEADLESS_AGENT`).
4. **Transfer ownership & remove ACLs**:
   - Rechecks sole ownership, then grants `OWNER` to `transfer_to` for each sole-owned Registry resource. The whole step runs in one MongoDB transaction.
   - Deletes all `USER`-principal ACL entries for `user_id` across **all** resource types (including Jarvis Chat resource types).
   - Transferred schedules remain disabled; when the new owner re-enables one, `run_as_user_id` rebinds to them.
5. **Delete `users` document (last)**:
   - Atomically deletes the `users` document by `_id`. If already absent, `userDeleted` is `false`.

---

## Known Windows & Side Effects

- **`PENDING` workflow runs**: `send_cancel` rejects `PENDING` runs. A `PENDING` run that starts **after** step 5 fails at the runtime authorization gate (`USER_NOT_FOUND`) for any workflow using MCP/A2A executors. There is an accepted short race window where a `PENDING` run starting between step 2 and step 5 may execute with whatever group or `PUBLIC` access the user still holds.
- **`AWAITING_APPROVAL` runs**: Parked runs have no active executor to consume `pending_directive = CANCEL`, so their status remains `AWAITING_APPROVAL`. No other user can resolve the gate (triggering-user-only rule). When a gate times out and resumes:
  - workflows with MCP/A2A executors fail at the runtime gate (`FAILED`) because the deleted user has no auth context;
  - workflows with built-in-only executors hit `pending_directive == CANCEL` in the control wrapper and terminate as `CANCELLED`.
- **Already-issued access tokens**: Deleting the user blocks `auth-server` refresh-token exchanges immediately, but already-issued JWT access tokens remain valid until they expire: `OAUTH_ACCESS_TOKEN_EXPIRY_SECONDS` (default 1 hour) for `auth-server` tokens, 24 hours for dashboard session tokens, and up to 24 hours for user-generated tokens. CRUD routes do not generally check that the user still exists, so within 24 hours a deleted user can still create state, e.g. `POST /workflows` grants `OWNER` to the deleted user ID. Repeat the call after 24 hours to clean up; it may return the sole-owner `409` for resources created in that window.
- **Jarvis Chat side effect**: The MongoDB `users`, `tokens`, `keys`, and `aclentries` collections are shared with Jarvis Chat. Deleting the `users` document also removes the user's Jarvis Chat account. This is intended.
- **Audit records preserved**: Historical `WorkflowRun`, `NodeRun`, and `agno_workflow_sessions` records, as well as resource `author` fields and IdP-synced `ExtendedGroup.memberIds`, are not modified.
