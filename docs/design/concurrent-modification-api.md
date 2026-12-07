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
| A2A agents | `PATCH /agents/{agent_id}`, `POST /agents/{agent_id}/toggle`, `POST /agents/{agent_id}/refresh`, `POST /agents/{agent_id}/wellknown` |
| Skill sync sources | `PUT /skill-sync-sources/{source_id}`, `POST /skill-sync-sources/{source_id}/sync`, `DELETE /skill-sync-sources/{source_id}` |
| Skills | `PATCH /skills/{skill_id}`, `DELETE /skills/{skill_id}`, `POST /skills/{skill_id}/toggle`, `PUT /skills/{skill_id}/files/{file_path}`, `DELETE /skills/{skill_id}/files/{file_path}` |
| Workflows | `POST /workflows/{workflow_id}/toggle` |
| Model sources | `PATCH /model-sources/{model_source_id}`, `DELETE /model-sources/{model_source_id}` |

## 5. Refresh endpoints

When the upstream fetch succeeds but the resource changes before the result can be stored,
`POST /servers/{server_id}/refresh` and `POST /agents/{agent_id}/refresh` return `409 concurrent_modification`.
The service discards the fetched result and leaves the resource's error status untouched. Reload and refresh again.

When the upstream MCP fetch itself fails, the server refresh route returns `400 capabilities_refresh_failed`.
The service records the upstream error only if the server still matches the configuration it used for the fetch.
