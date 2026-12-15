# Concurrent Modification (409) API

Frontend reference for the `concurrent_modification` error. Write endpoints return it when the resource
changed, or was deleted, between the moment the request read it and the moment it tried to write.

## 1. Response

All paths below are relative to **`/api/v1`**.

```http
HTTP/1.1 409 Conflict
Content-Type: application/json

{
  "detail": {
    "error": "concurrent_modification",
    "message": "The resource was modified concurrently; reload and retry"
  }
}
```

`message` is human-readable and may vary between endpoints; branch on `detail.error` only.

## 2. Meaning

- Another writer (another user, another Registry pod, a background job, or Jarvis Chat) changed or deleted
  the resource after this request read it.
- **Nothing was written.** The request had no partial effect.
- The client should **reload the resource** and let the user review and retry. It must **not retry
  automatically**: the user's change was computed against a version that no longer exists, and blindly
  resending it would overwrite the other writer's change.
- If the reload returns `404`, the resource was deleted meanwhile.

## 3. How it differs from other 409s on the same endpoints

| `detail.error` | Cause | Will a retry succeed? |
|---|---|---|
| `concurrent_modification` | The resource changed or was deleted after the request read it. | Possibly, after a reload. |
| `federated_resource_read_only` | The resource is owned by a federation and cannot be edited locally. | No. Edit it at its source. |
| `conflict` | A business rule rejects the write in the resource's current state (e.g. a sync already running, a duplicate name, a source still in use). | Not until the state the message describes changes. |

## 4. Endpoints that can return it

Once AS-2062 to AS-2066 land:

| Resource | Endpoints |
|---|---|
| MCP servers | `PATCH /servers/{server_id}`, `DELETE /servers/{server_id}`, `POST /servers/{server_id}/toggle`, `PATCH /servers/{server_id}/tools`, `POST /servers/{server_id}/refresh` |
| A2A agents | `PATCH /agents/{agent_id}`, `DELETE /agents/{agent_id}`, `POST /agents/{agent_id}/toggle`, `POST /agents/{agent_id}/refresh`, `POST /agents/{agent_id}/wellknown` |
| Skill sync sources | `PUT /skill-sync-sources/{source_id}`, `POST /skill-sync-sources/{source_id}/sync`, `DELETE /skill-sync-sources/{source_id}` |
| Skills | `PATCH /skills/{skill_id}`, `DELETE /skills/{skill_id}`, `POST /skills/{skill_id}/toggle`, `PUT /skills/{skill_id}/files/{file_path}`, `DELETE /skills/{skill_id}/files/{file_path}` |
| Workflows | `POST /workflows/{workflow_id}/toggle` |
| Model sources | `PATCH /model-sources/{model_source_id}`, `DELETE /model-sources/{model_source_id}` |

## 5. Refresh endpoints

When the upstream fetch succeeds but the resource changes before the result can be stored,
`POST /servers/{server_id}/refresh`, `POST /agents/{agent_id}/refresh` and `POST /agents/{agent_id}/wellknown`
return `409 concurrent_modification`.
The service discards the fetched result and leaves the resource's error status untouched. Reload and refresh again.

When the upstream MCP fetch itself fails, the server refresh route returns `400 capabilities_refresh_failed`.
The service records the upstream error only if the server still matches the configuration it used for the fetch.

## 6. Known remaining concurrency gaps (deferred)

The following lower-severity or cross-repo concurrency findings were identified during AS-2061–AS-2066 and are deliberately deferred:

1. **Group `memberIds` overwritten by a stale directory snapshot.**
   - **Where:** `registry-pkgs/src/registry_pkgs/directory/group_service.py` (`ensure_group_principal_exists` calls `group.set({"memberIds": member_oids})` after a slow directory call).
   - **Race:** Login/refresh sync writes the same field in `_add_user_to_known_groups` and `_remove_user_from_stale_groups` (`registry-pkgs/src/registry_pkgs/directory/group_service.py`).
   - **Consequence:** A removed member regains group ACL access until their next login.
   - **Intended fix:** Compute the delta and apply `$addToSet` / `$pullAll`, or guard on a membership revision.

2. **Duplicate ACL entries.**
   - **Where:** `registry/src/registry/services/access_control_service.py:116-156` (`_upsert_acl_entry` does find-then-insert) and `registry-pkgs/src/registry_pkgs/models/_generated/acl_entry.py` (`aclentries` has no unique index).
   - **Race:** Two concurrent upserts for the same principal and resource both miss the find and insert separate documents.
   - **Consequence:** A subsequent permission downgrade leaves the higher permission on the duplicate document.
   - **Intended fix:** A migration (the collection is Jarvis Chat-owned) that de-duplicates existing rows and creates a unique index on `(principalType, principalId, resourceType, resourceId)`, followed by an atomic upsert.

3. **Zero-owner write skew.**
   - **Where:** `registry/src/registry/services/access_control_service.py:695` (`validate_at_least_one_owner_remains`).
   - **Race:** Reads the current owner set and then deletes outside a shared resource lock, so two concurrent removals of different owners both pass validation.
   - **Consequence:** A resource can be left with zero owners.
   - **Intended fix:** Lock the resource by writing a guard document inside the same transaction.

4. **Device-code status overwrite.**
   - **Where:** `_finish_device_callback` and `_finish_device_failure` (`auth-server/src/auth_server/routes/oauth_flow.py:396-406,419-427`) call `update_device_code` (`registry-pkgs/src/registry_pkgs/core/oauth_state_store.py:433-447`).
   - **Race:** Concurrent state transitions write the device-code payload with no compare on `status`.
   - **Consequence:** A denied or failed device code can be flipped to approved.
   - **Intended fix:** A Redis Lua compare-and-set guarded on `status == "pending"`.

5. **Duplicate `NodeRun` rows.**
   - **Where:** `NodeRun.Settings.indexes` (`registry-pkgs/src/registry_pkgs/models/workflow.py:592`, non-unique `(workflow_run_id, node_id)` index) and writers that find then `save()`/`insert()`: `_record_attempt_start` / `_record_attempt_result` (`registry-pkgs/src/registry_pkgs/workflows/control/wrapper.py:346-395`), `_upsert_node_run` (`registry-pkgs/src/registry_pkgs/workflows/persistence.py:280-332`), and `_finalize_dangling_node_runs` (`registry-pkgs/src/registry_pkgs/workflows/runner.py:663-671`).
   - **Race:** Concurrent writers for the same `(workflow_run_id, node_id)` could both miss the find and insert duplicate rows. Writes are serialized by the run lease today.
   - **Consequence:** Duplicate node-run records if the lease assumption is ever violated or relaxed.
   - **Intended fix:** Add a unique index on `(workflow_run_id, node_id)` and switch writers to upsert if the lease assumption ever changes.

6. **Model-source in-use check, then act.**
   - **Where:** `registry/src/registry/api/v1/model_source/model_source_routes.py:274-282` (`delete_model_source` checks `is_in_use`, then soft-deletes) and `registry/src/registry/services/model_gateway_selection_service.py:40-51` (`set_default_workflow_model` validates, then writes).
   - **Race:** A workflow save or selection update referencing the model source can land between the `is_in_use` check and the soft delete.
   - **Consequence:** A gateway selection or workflow node points at a soft-deleted model source.
   - **Intended fix:** Use a reference-guard document, or re-check references inside a single transaction.

7. **Jarvis Chat stale writes.**
   - **Where:** `jarvis-api/packages/data-schemas/src/methods/mcpServer.ts:325-335` (Chat's `updateMCPServer` `$set`s the entire `config` from its edit form).
   - **Race:** A stale Chat edit form submits after a concurrent Registry write to the same MCP server document.
   - **Consequence:** The stale Chat form reverts the Registry write.
   - **Intended fix:** Owned by the Jarvis Chat team (e.g., guard the update on `updatedAt`).
