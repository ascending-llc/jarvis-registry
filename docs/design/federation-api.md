# Federation API

Base URL: `/api/v1`

Authentication:
- `Authorization: Bearer <token>`

Content type:
- `Content-Type: application/json`

## Scope Requirements

- `GET /federations`
- `GET /federations/{federation_id}`
  - Requires `federations-read`
- `POST /federations`
- `PUT /federations/{federation_id}`
- `DELETE /federations/{federation_id}`
- `POST /federations/{federation_id}/sync`
  - Requires the admin-only `federations-write` scope
- `PUT /permissions/federation/{resource_id}`
  - Requires the admin-only `federations-share` scope and the resource SHARE permission
- `POST /federation/agentcore/runtime/sync`
  - Requires `system-ops`

## Common Enums

### providerType

```text
aws_agentcore
azure_ai_foundry
```

AWS AgentCore imports MCP servers and A2A agents. Azure AI Foundry imports A2A agents.

### Managed resources

Federation sync owns the imported resource configuration. Resource updates and deletes return `409` with `detail.error = "federated_resource_read_only"`, including for admins. Refreshing a managed A2A agent or syncing its well-known card returns the same error. Resource toggles, ACL sharing, MCP tool management and MCP capability refresh use their usual permissions.

### federation status

```text
active
deleting
deleted
```

### federation syncStatus

```text
idle
pending
syncing
success
failed
```

`lastSync.status` uses the same enum. It represents the latest sync attempt snapshot for the federation, so it may also be `pending` or `syncing` while a job is in progress.

### federation jobType

```text
full_sync
config_resync
delete_sync
```

### federation job status

```text
pending
syncing
success
failed
```

## Runtime Auth Model

Each discovered runtime (MCP server or A2A agent) carries its own data-plane authentication configuration. This is inferred automatically during discovery and stored on the resource, not on the federation.

### Why per-resource, not per-federation

A single federation can discover runtimes with different authorizer configurations:

- runtime A → IAM
- runtime B → JWT
- runtime C → IAM

Placing `runtimeAccess` on the federation would force all runtimes to share one auth mode, which is incorrect. The correct model is:

- **Federation** = control plane (how to discover runtimes)
- **MCP server / A2A agent** = data plane (how to call that specific runtime)

### runtimeAccess shape on resources

`config.runtimeAccess` stored on each discovered resource:

**IAM mode:**
```json
{
  "config": {
    "runtimeAccess": {
      "mode": "iam"
    }
  }
}
```

**JWT mode:**
```json
{
  "config": {
    "runtimeAccess": {
      "mode": "jwt",
      "jwt": {
        "discoveryUrl": "https://issuer.example.com",
        "audiences": ["jarvis-services"]
      }
    }
  }
}
```

`discoveryUrl` is the OIDC well-known endpoint of the runtime's authorizer. The JWT `iss` claim sent to the runtime is derived from `discoveryUrl` (scheme + host), not from the local auth server URL. `audiences` comes from the runtime's `allowedAudience` configuration.

### providerConfig.runtimeAccess is not supported

Passing `runtimeAccess` inside `providerConfig` will be rejected:

```json
{
  "detail": {
    "error": "invalid_request",
    "message": "providerConfig.runtimeAccess is not supported"
  }
}
```

### Invalid Foundry project endpoint

A Foundry endpoint such as `https://contoso.services.ai.azure.com` omits the project path. Create, update and sync return `400 Bad Request` for this URL.

```json
{
  "detail": {
    "error": "invalid_request",
    "message": "providerConfig.projectEndpoint must be https://<account>.services.ai.azure.com/api/projects/<project>"
  }
}
```

## Sync Strategy

Each sync run uses a version-aware, minimum-write strategy to maintain MongoDB and Weaviate consistency.

### Three sync scenarios

| Scenario | Condition | MongoDB | Weaviate |
|----------|-----------|---------|----------|
| First sync | Resource not in MongoDB | INSERT | Full build |
| Version unchanged | `runtimeVersion` same as stored | Skip write | Check version; skip if up to date, repair if stale |
| Version changed | `runtimeVersion` differs | UPDATE | Delete + full rebuild |

MCP servers and A2A agents are evaluated independently.

### Sync summary fields

The `summary` object returned in `lastSync` and dry-run responses:

| Field | Description |
|-------|-------------|
| `discoveredMcpServers` | Total MCP runtimes returned by discovery |
| `discoveredAgents` | Total A2A runtimes returned by discovery |
| `createdMcpServers` | Newly inserted into MongoDB |
| `updatedMcpServers` | Updated in MongoDB due to version change |
| `deletedMcpServers` | Removed from MongoDB (no longer discovered) |
| `unchangedMcpServers` | MongoDB skipped; version unchanged |
| `skippedMcpServers` | MCP servers skipped due to `serverName` conflict with another federation |
| `conflictSkippedMcpServers` | MCP server updates deferred to the next sync because the record changed or was deleted during this sync. Always zero in a dry run. |
| `createdAgents` | Newly inserted into MongoDB |
| `updatedAgents` | Updated in MongoDB due to version change |
| `deletedAgents` | Removed from MongoDB (no longer discovered) |
| `unchangedAgents` | MongoDB skipped; version unchanged |
| `skippedAgents` | A2A agents skipped due to path conflict with another federation |
| `conflictSkippedAgents` | A2A agent updates deferred to the next sync because the record changed or was deleted during this sync. Always zero in a dry run. |
| `vectorSyncFailedMcpServers` | Changed MCP resources persisted to MongoDB but not fully imported because their vector rebuild failed. Returned by `lastSync`; not present in dry-run responses. |
| `vectorSyncFailedAgents` | Changed A2A resources persisted to MongoDB but not fully imported because their vector rebuild failed. Returned by `lastSync`; not present in dry-run responses. |
| `errors` | Count of recorded per-resource enrichment and vector-sync failures |
| `errorMessages` | List of recorded per-resource error strings |

An enrichment-failed resource is not classified as created, updated, or unchanged. It is not written
to MongoDB or Weaviate. If the same runtime already has a healthy MongoDB document, that
last-known-good document is preserved and is not treated as stale merely because enrichment failed.

### Federation stats fields

The `stats` object returned by create, list, update, and detail responses currently contains:

| Field | Description |
|-------|-------------|
| `mcpServerCount` | MCP runtimes discovered during the latest completed sync |
| `agentCount` | A2A runtimes discovered during the latest completed sync |
| `toolCount` | Live total of tools on MCP servers currently persisted for the federation |
| `importedTotal` | Resources that completed enrichment, Mongo apply, and any required vector rebuild, plus both `conflictSkipped*` counts. A resource deleted concurrently still counts for this run. |
| `unimportedTotal` | Latest-sync residual: `(mcpServerCount + agentCount) - importedTotal` |

The following invariant holds for every completed sync:

```text
mcpServerCount + agentCount == importedTotal + unimportedTotal
```

`toolCount` is intentionally a live inventory value; the other four values describe the latest
completed sync run. A future contract revision may separate inventory and per-run statistics into
different objects. Until that revision is implemented, clients must use the semantics above.

### Weaviate sync behavior

Weaviate is a secondary search index rebuilt from MongoDB state. It runs after the MongoDB transaction commits.

- **Changed or missing resources**: delete existing Weaviate docs for that runtime, then full rebuild.
- **Unchanged resources** (version same in MongoDB): compare Weaviate version. If Weaviate is already up to date, skip. If stale or missing, rebuild without deleting first.
- **Changed-resource Weaviate failures**: recorded in `errorMessages` and
  `vectorSyncFailedMcpServers` / `vectorSyncFailedAgents`. They reduce `importedTotal` for this run but
  do not roll back MongoDB.
- **Repair-only Weaviate failures**: recorded in `errorMessages`, but do not reduce `importedTotal`
  because the unchanged resource was already imported by this run.

---

## 1. Create Federation

`POST /federations`

### Request Body

```json
{
  "providerType": "aws_agentcore",
  "displayName": "AgentCore Prod",
  "description": "Production federation",
  "tags": ["prod", "aws"],
  "providerConfig": {
    "region": "us-east-1",
    "assumeRoleArn": "arn:aws:iam::123456789012:role/demo"
  }
}
```

AWS `resourceTagsFilter` API shape example:

```json
{
  "providerConfig": {
    "resourceTagsFilter": {
      "env": "production",
      "team": "platform"
    }
  }
}
```

### Request Fields

| Field | Type | Required | Description |
|---|---|---:|---|
| `providerType` | `string` | Yes | `aws_agentcore` or `azure_ai_foundry`. |
| `displayName` | `string` | Yes | 1-200 chars |
| `description` | `string \| null` | No | Federation description |
| `tags` | `string[]` | No | UI classification tags |
| `providerConfig` | `object` | No | Foundry accepts an empty project endpoint at creation. A supplied endpoint must meet the project URL requirements below. For `aws_agentcore`, create may omit `region` and `assumeRoleArn`. Those fields become required during update and sync. `resourceTagsFilter` is optional; when provided, sync only imports runtimes whose AWS tags fully match every key:value pair. `providerConfig.runtimeAccess` is not supported and will be rejected. |

Azure project URLs have the form `https://{account}.services.ai.azure.com/api/projects/{project}`. Use one DNS label for the account and one path segment for the project. An optional trailing slash and port 443 are accepted. User information, query strings and fragments are rejected. Updates and syncs, including dry runs, require a valid endpoint.

UI note for AWS:
- The form may let users type `env:production, team:platform`
- The frontend must convert that into `providerConfig.resourceTagsFilter` as a JSON object
- The backend does not accept the raw comma-separated string

### Success Response

Status: `201 Created`

Create only stores the federation definition. It does not trigger a sync job.

```json
{
  "id": "federation_demo_id",
  "providerType": "aws_agentcore",
  "displayName": "AgentCore Prod",
  "description": "Production federation",
  "tags": ["prod", "aws"],
  "status": "active",
  "syncStatus": "idle",
  "syncMessage": null,
  "providerConfig": {
    "region": "us-east-1",
    "assumeRoleArn": "arn:aws:iam::123456789012:role/demo"
  },
  "stats": {
    "mcpServerCount": 0,
    "agentCount": 0,
    "toolCount": 0,
    "importedTotal": 0,
    "unimportedTotal": 0
  },
  "lastSync": null,
  "recentJobs": [],
  "createdBy": "user_demo_id",
  "updatedBy": "user_demo_id",
  "createdAt": "2026-03-26T07:20:00Z",
  "updatedAt": "2026-03-26T07:20:10Z"
}
```

### Error Responses

Creating a Foundry federation with a non-empty, invalid endpoint returns the [Foundry `400 Bad Request` response](#invalid-foundry-project-endpoint).

`400 Bad Request`

```json
{
  "detail": {
    "error": "invalid_request",
    "message": "Unsupported federation provider type: some_provider"
  }
}
```

`401 Unauthorized`

```json
{
  "detail": "JWT or session authentication required"
}
```

`403 Forbidden`

```json
{
  "detail": "Insufficient permissions"
}
```

## 2. List Federations

`GET /federations`

### Query Parameters

| Param | Type | Required | Description |
|---|---|---:|---|
| `providerType` | `string` | No | Filter by provider |
| `syncStatus` | `string` | No | Filter by sync status |
| `tag` | `string` | No | Single tag filter |
| `tags` | `string[]` | No | Multi-tag filter |
| `query` | `string` | No | Search display name / description |
| `page` | `number` | No | Default `1` |
| `per_page` | `number` | No | Default `20`, max `100` |

Compatibility notes:
- `keyword` is still accepted as a deprecated alias for `query`
- `pageSize` is still accepted as a deprecated alias for `per_page`

Response note:
- `lastSync` reflects the latest sync attempt snapshot for the federation
- when a sync job is queued or running, `lastSync.status` may be `pending` or `syncing`
- if a sync attempt fails before the apply phase, `lastSync` is still updated to that failed attempt instead of preserving the older success snapshot

### Success Response

Status: `200 OK`

```json
{
  "federations": [
    {
      "id": "federation_demo_id",
      "providerType": "aws_agentcore",
      "displayName": "AgentCore Prod",
      "description": "Production federation",
      "tags": ["prod", "aws"],
      "status": "active",
      "syncStatus": "success",
      "syncMessage": null,
      "stats": {
        "mcpServerCount": 2,
        "agentCount": 1,
        "toolCount": 14,
        "importedTotal": 3,
        "unimportedTotal": 0
      },
      "lastSync": {
        "jobId": "job_demo_id",
        "jobType": "full_sync",
        "status": "success",
        "startedAt": "2026-03-26T07:20:00Z",
        "finishedAt": "2026-03-26T07:20:10Z",
        "summary": {
          "discoveredMcpServers": 2,
          "discoveredAgents": 1,
          "createdMcpServers": 2,
          "updatedMcpServers": 0,
          "deletedMcpServers": 0,
          "unchangedMcpServers": 0,
          "skippedMcpServers": 0,
          "conflictSkippedMcpServers": 0,
          "createdAgents": 1,
          "updatedAgents": 0,
          "deletedAgents": 0,
          "unchangedAgents": 0,
          "skippedAgents": 0,
          "conflictSkippedAgents": 0,
          "vectorSyncFailedMcpServers": 0,
          "vectorSyncFailedAgents": 0,
          "errors": 0,
          "errorMessages": []
        }
      },
      "createdAt": "2026-03-26T07:20:00Z",
      "updatedAt": "2026-03-26T07:20:10Z"
    }
  ],
  "pagination": {
    "total": 1,
    "page": 1,
    "perPage": 20,
    "totalPages": 1
  }
}
```

## 3. Get Federation Detail

`GET /federations/{federation_id}`

### Path Parameters

| Param | Type | Required | Description |
|---|---|---:|---|
| `federation_id` | `string` | Yes | Mongo ObjectId |

### Success Response

Status: `200 OK`

Response shape is the same as `POST /federations`.

### Error Responses

`404 Not Found`

```json
{
  "detail": {
    "error": "not_found",
    "message": "Federation not found"
  }
}
```

## 4. Update Federation

`PUT /federations/{federation_id}`

### Request Body

```json
{
  "displayName": "AgentCore Prod Updated",
  "description": "Updated description",
  "tags": ["prod", "aws", "core"],
  "providerConfig": {
    "region": "us-east-1",
    "assumeRoleArn": "arn:aws:iam::123456789012:role/demo"
  },
  "syncAfterUpdate": true
}
```

AWS `resourceTagsFilter` API shape example:

```json
{
  "providerConfig": {
    "region": "us-east-1",
    "assumeRoleArn": "arn:aws:iam::123456789012:role/demo",
    "resourceTagsFilter": {
      "env": "production",
      "team": "platform"
    }
  }
}
```

### Request Fields

| Field | Type | Required | Description |
|---|---|---:|---|
| `displayName` | `string` | Yes | 1-200 chars |
| `description` | `string \| null` | No | Description |
| `tags` | `string[]` | No | UI tags |
| `providerConfig` | `object` | No | Azure requires a valid `projectEndpoint` as defined under Create Federation. For `aws_agentcore`, both `region` and `assumeRoleArn` are required. `providerConfig.runtimeAccess` is not supported and will be rejected. |
| `syncAfterUpdate` | `boolean` | No | Default `false`. When `true` and `providerConfig` changed, a full sync is triggered after the update. |

### Success Response

Status: `200 OK`

Response shape is the same as `POST /federations`.

### Error Responses

Updating a Foundry federation with a malformed endpoint returns the [Foundry `400 Bad Request` response](#invalid-foundry-project-endpoint).

`400 Bad Request`

```json
{
  "detail": {
    "error": "invalid_request",
    "message": "AWS AgentCore federation requires providerConfig.region, providerConfig.assumeRoleArn"
  }
}
```

`404 Not Found`

```json
{
  "detail": {
    "error": "not_found",
    "message": "Federation not found"
  }
}
```

`409 Conflict`

```json
{
  "detail": {
    "error": "conflict",
    "message": "Federation in status 'deleting' cannot be updated"
  }
}
```

`502 Bad Gateway`

```json
{
  "detail": {
    "error": "external_service_error",
    "message": "Failed to list AgentCore runtimes in us-east-1: Token has expired and refresh failed"
  }
}
```

## 5. Sync Federation

`POST /federations/{federation_id}/sync`

Triggers a full sync. Requires the calling user to have **EDIT** permission on the federation.

### Request Body

```json
{
  "dryRun": false,
  "reason": "manual refresh"
}
```

### Request Fields

| Field | Type | Required | Description |
|---|---|---:|---|
| `dryRun` | `boolean` | No | When `true`, perform discovery and diff only. No job is created and no data is written. Default `false`. |
| `reason` | `string \| null` | No | Manual trigger reason |

For `aws_agentcore`, sync validates the stored federation config before discovery starts. Both `providerConfig.region` and `providerConfig.assumeRoleArn` must be present.

Runtime auth (`runtimeAccess`) is not read from `providerConfig`. It is inferred from each runtime's `authorizerConfiguration` during discovery and stored per resource.

### Sync Flow (dryRun=false)

```
1. Validate federation config
2. Discover runtimes from AgentCore control plane
   - For each runtime: infer auth mode (IAM or JWT) from authorizerConfiguration
   - Enrich each runtime (fetch tools, agent card) using its own auth
3. Apply mutations in a single MongoDB transaction
   - New runtimes → INSERT
   - Version changed → UPDATE
   - Version unchanged → skip MongoDB write (log only)
   - Stale runtimes (no longer discovered) → DELETE
   - Enrichment failed → record error and do not create/update the resource
4. Rebuild Weaviate search index (outside transaction)
   - Changed/deleted/missing runtimes → delete + rebuild
   - Unchanged runtimes → check Weaviate version; rebuild only if stale
   - Isolate and record failures per runtime
5. Fold vector outcomes into the apply summary
6. Build federation stats and lastSync from the final per-resource outcomes
7. Mark the federation and job:
   - `success` when no resources were discovered
   - `success` when at least one discovered resource was fully imported
   - `failed` when resources were discovered but none were fully imported
```

### Success Response

Status: `202 Accepted`

For `dryRun=false`, the endpoint creates a pending job and schedules the sync as a background task.
The response is the initial job snapshot; it does not wait for discovery, Mongo apply, vector sync, or
terminal status.

```json
{
  "id": "job_demo_id",
  "federationId": "federation_demo_id",
  "jobType": "full_sync",
  "status": "pending",
  "phase": "queued",
  "startedAt": null,
  "finishedAt": null,
  "error": null
}
```

Poll the job until it reaches `success` or `failed`:

```http
GET /federations/{federation_id}/jobs/{job_id}
```

Example terminal response:

```json
{
  "id": "job_demo_id",
  "federationId": "federation_demo_id",
  "jobType": "full_sync",
  "status": "success",
  "phase": "completed",
  "startedAt": "2026-03-26T07:21:00Z",
  "finishedAt": "2026-03-26T07:21:05Z",
  "error": null
}
```

The federation detail/list response is the authoritative source for the final `stats`,
`syncMessage`, and `lastSync` snapshot.

### Partial Success Result

When some runtimes fail but at least one runtime is fully imported, both the job and federation are
marked `success`. Failure information is deliberately retained:

- the initial POST still returns `202` with a pending job
- the terminal job returned by the polling endpoint has `status="success"`, `phase="completed"`, and
  a non-null `error`
- the federation has `syncStatus="success"` and a non-null `syncMessage`
- `lastSync.status` is `success`
- `lastSync.summary` contains failure counters and messages
- failed enrichment resources are not persisted or vector-synced

```json
{
  "id": "job_demo_id",
  "federationId": "federation_demo_id",
  "jobType": "full_sync",
  "status": "success",
  "phase": "completed",
  "startedAt": "2026-03-26T07:21:00Z",
  "finishedAt": "2026-03-26T07:21:08Z",
  "error": "A2A agent pharmacy_fraud_a2a: enrichment failed: 403 Forbidden"
}
```

The federation detail will contain corresponding per-run stats and `lastSync` data:

```json
{
  "syncStatus": "success",
  "syncMessage": "A2A agent pharmacy_fraud_a2a: enrichment failed: 403 Forbidden",
  "stats": {
    "mcpServerCount": 0,
    "agentCount": 3,
    "toolCount": 0,
    "importedTotal": 2,
    "unimportedTotal": 1
  },
  "lastSync": {
    "status": "success",
    "summary": {
      "discoveredMcpServers": 0,
      "discoveredAgents": 3,
      "createdMcpServers": 0,
      "updatedMcpServers": 0,
      "deletedMcpServers": 0,
      "unchangedMcpServers": 0,
      "skippedMcpServers": 0,
      "conflictSkippedMcpServers": 0,
      "createdAgents": 2,
      "updatedAgents": 0,
      "deletedAgents": 0,
      "unchangedAgents": 0,
      "skippedAgents": 0,
      "conflictSkippedAgents": 0,
      "vectorSyncFailedMcpServers": 0,
      "vectorSyncFailedAgents": 0,
      "errors": 1,
      "errorMessages": [
        "A2A agent pharmacy_fraud_a2a: enrichment failed: 403 Forbidden"
      ]
    }
  }
}
```

If discovery returns one or more resources but `importedTotal == 0`, the job, federation, and
`lastSync` are marked `failed`. If discovery returns zero resources, the sync is a successful empty
run rather than a failure.

### Dry-Run Success Response

Status: `200 OK`

```json
{
  "dryRun": true,
  "providerType": "aws_agentcore",
  "providerConfig": {
    "region": "us-east-1",
    "assumeRoleArn": "arn:aws:iam::123456789012:role/TestRole"
  },
  "summary": {
    "discoveredMcpServers": 2,
    "discoveredAgents": 1,
    "createdMcpServers": 0,
    "updatedMcpServers": 1,
    "deletedMcpServers": 0,
    "unchangedMcpServers": 1,
    "skippedMcpServers": 0,
    "conflictSkippedMcpServers": 0,
    "createdAgents": 0,
    "updatedAgents": 0,
    "deletedAgents": 0,
    "unchangedAgents": 1,
    "skippedAgents": 0,
    "conflictSkippedAgents": 0,
    "errors": 0,
    "errorMessages": []
  },
  "message": null
}
```

When `dryRun=true`:
- no `FederationSyncJob` is created
- federation `syncStatus`, `lastSync`, `stats`, and child resources are unchanged
- provider discovery and runtime enrichment operate on temporary in-memory resources only
- runtime type transitions such as `MCP → A2A` or `A2A → MCP` are previewed in the diff only; persisted child resources are not mutated during discovery
- vector sync is not executed

### Error Responses

Syncing a Foundry federation with a malformed stored endpoint returns the [Foundry `400 Bad Request` response](#invalid-foundry-project-endpoint), including for dry runs.

`400 Bad Request`

```json
{
  "detail": {
    "error": "invalid_request",
    "message": "AWS AgentCore federation requires providerConfig.region, providerConfig.assumeRoleArn"
  }
}
```

`403 Forbidden`

```json
{
  "detail": "Insufficient permissions"
}
```

`404 Not Found`

```json
{
  "detail": {
    "error": "not_found",
    "message": "Federation not found"
  }
}
```

`409 Conflict`

```json
{
  "detail": {
    "error": "conflict",
    "message": "Federation in sync status 'syncing' cannot start a new sync"
  }
}
```

`409 Conflict`

```json
{
  "detail": {
    "error": "conflict",
    "message": "Federation in status 'disabled' cannot be synced"
  }
}
```

`502 Bad Gateway`

```json
{
  "detail": {
    "error": "external_service_error",
    "message": "Failed to list AgentCore runtimes in us-east-1: Token has expired and refresh failed"
  }
}
```

## 6. Delete Federation

`DELETE /federations/{federation_id}`

### Success Response

Status: `200 OK`

```json
{
  "federationId": "federation_demo_id",
  "jobId": "delete_job_demo_id",
  "status": "deleted"
}
```

### Error Responses

`404 Not Found`

```json
{
  "detail": {
    "error": "not_found",
    "message": "Federation not found"
  }
}
```

`409 Conflict`

```json
{
  "detail": {
    "error": "conflict",
    "message": "Federation in status 'disabled' cannot be deleted"
  }
}
```

## 7. Manual AgentCore Runtime Sync

This is the legacy manual AgentCore runtime sync endpoint, not federation CRUD.

`POST /federation/agentcore/runtime/sync`

### Request Body

```json
{
  "dryRun": false,
  "awsRegion": "us-east-1",
  "runtimeArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/demo"
}
```

### Request Fields

| Field | Type | Required | Description |
|---|---|---:|---|
| `dryRun` | `boolean` | No | Preview only, default `false` |
| `awsRegion` | `string \| null` | No | Optional region override. If omitted, uses the configured default AgentCore region. |
| `runtimeArn` | `string \| null` | No | Optional single runtime sync. If omitted, scans all AgentCore runtimes in the selected region. |

### Success Response

Status: `200 OK`

```json
{
  "runtime_filter_count": 1,
  "discovered": {
    "mcp_servers": 1,
    "a2a_agents": 0,
    "skipped_runtimes": 0
  },
  "created": {
    "mcp_servers": 1,
    "a2a_agents": 0
  },
  "updated": {
    "mcp_servers": 0,
    "a2a_agents": 0
  },
  "deleted": {
    "mcp_servers": 0,
    "a2a_agents": 0
  },
  "skipped": {
    "mcp_servers": 0,
    "a2a_agents": 0
  },
  "errors": [],
  "mcp_servers": [
    {
      "action": "created",
      "server_name": "demo-runtime",
      "server_id": "server_demo_id",
      "changes": ["new server"],
      "error": null,
      "agent_name": null,
      "agent_id": null
    }
  ],
  "a2a_agents": [],
  "skipped_runtimes": [],
  "duration_seconds": 0.52
}
```

### Error Responses

`400 Bad Request`

```json
{
  "detail": {
    "error": "invalid_request",
    "message": "runtime_arn is required"
  }
}
```

`403 Forbidden`

```json
{
  "detail": "Insufficient permissions"
}
```

`500 Internal Server Error`

```json
{
  "detail": {
    "error": "internal_error",
    "message": "AgentCore runtime sync failed: ..."
  }
}
```

## Frontend Notes

- `tags` is used for federation list classification and filtering.
- `providerConfig` stores provider-level control-plane configuration only. It does not store runtime auth.
- `assumeRoleArn` belongs to AWS federation `providerConfig`. It controls control-plane access for this federation and must not be stored on MCP servers or A2A agents.
- `providerConfig.runtimeAccess` is not supported and will be rejected with `400`. Runtime auth is inferred per discovered resource during sync.
- Creating a federation does not trigger a sync job automatically.
- For `aws_agentcore`, create may save an incomplete provider config, but update and sync require both `providerConfig.region` and `providerConfig.assumeRoleArn`.
- For `aws_agentcore`, `providerConfig.resourceTagsFilter` is applied during sync as an AND filter. A runtime is imported only if all configured tag key:value pairs match its AWS resource tags.
- The UI-friendly string form `env:production, team:platform` must be converted by the frontend into `{ "env": "production", "team": "platform" }`.
- `toolCount` is returned in federation stats and can be displayed directly.
- `unimportedTotal` is returned by the backend. The current backend-only branch does not yet add the
  corresponding frontend type or fourth statistics tile; that UI work is a follow-up.
- `POST /federations/{federation_id}/sync` with `dryRun=false` returns `202 Accepted` with the initial
  pending job. Poll `GET /federations/{federation_id}/jobs/{job_id}` for terminal status, then fetch
  the federation detail for final stats and lastSync.
- `POST /federations/{federation_id}/sync` with `dryRun=true` executes inline and returns `200 OK`
  with the preview; it creates no job.
- `unchangedMcpServers` and `unchangedAgents` in the summary mean the runtime was discovered but its version matched what is already stored — MongoDB was not written. Weaviate consistency is still checked and repaired if stale.
- Per-resource enrichment errors (e.g. IAM 403, JWT 401) do not abort sibling resources. Failed
  resources are not persisted or vector-synced. If at least one resource is fully imported, the
  overall job remains `success` while `job.error`, `syncMessage`, and `summary.errorMessages` retain
  the failures.
