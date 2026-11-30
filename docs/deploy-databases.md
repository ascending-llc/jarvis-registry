# Bring Your Own Databases

Jarvis Registry depends on three data stores: **MongoDB** (primary metadata, users, RBAC, OAuth tokens), **Redis** (sessions, locks, queues), and **Weaviate** (vector search for MCP servers, A2A agents, and skills).

## Defaults (Bundled Databases)

By default, the `registry-aws` Terraform module sets `create_databases = true`, which maps directly to the three Helm chart switches:

- `registry.mongodb.enabled: true`
- `registry.redis.enabled: true`
- `registry.weaviate.enabled: true`

The bundled MongoDB is a **single-member replica set (`rs0`) StatefulSet** with no operator and no multi-node failover. The bundled Redis and Weaviate are likewise single-replica instances. They are designed for fast trials and sandboxes; **production deployments should bring managed or HA databases**.

## Bringing Your Own Databases

### Disable All Bundled Databases

Set `create_databases = false` in `deploy/examples/existing-cluster/terraform.tfvars` (the stock `quickstart` root does not expose this switch; if you start from `quickstart`, declare a boolean `create_databases` variable and pass `create_databases = var.create_databases` to `module.registry`):

```hcl
create_databases = false
```

### Mix Bundled and External Databases

Because the `registry-aws` Terraform module appends its generated values after `var.values`, `create_databases` toggles all three bundled databases together (`true` or `false`) when deploying through `registry-aws`. If you need a mix of bundled and external databases, configure the Helm chart directly with explicit per-database switches:

```yaml
registry:
  mongodb:
    enabled: false
  redis:
    enabled: false
  weaviate:
    enabled: true
```

### Required Secret Keys

For every database you supply externally, add its connection keys to the Registry secret (AWS Secrets Manager JSON blob, or Kubernetes `registry-env` Secret):

| Database | Keys in Registry Secret | Notes |
|---|---|---|
| **MongoDB** | `MONGO_URI` | Must point to a **replica set** (see below). Example: `mongodb+srv://<user>:<password>@cluster.example.net/jarvis?retryWrites=true&w=majority` |
| **Redis** | `REDIS_URI` | Example: `rediss://:<password>@redis.example.com:6379/0` |
| **Weaviate** | `WEAVIATE_HOST`, `WEAVIATE_PORT`, `WEAVIATE_API_KEY` | The current client uses plaintext HTTP on the configured port (default `8080`) and plaintext gRPC on fixed port `50051`. Use a privately reachable endpoint exposing both; TLS-only managed endpoints require additional client/configuration support. |

> **MongoDB must be a replica set.** Jarvis Registry uses multi-document MongoDB transactions during coordinated OAuth token refreshes (`registry-pkgs/src/registry_pkgs/oauth/token_service.py`), which standalone `mongod` instances do not support. MongoDB Atlas, self-managed replica sets, and single-node replica sets initialized with `--replSet` all satisfy this requirement.

> **Skill Scan Worker egress policy:** If you enable `registry.skillScan.enabled: true` with an external MongoDB (outside the bundled StatefulSet or Jarvis Chat pods), configure `registry.skillScan.networkPolicy.mongodbEgressTo` in Helm values so the worker's egress `NetworkPolicy` allows traffic to your MongoDB endpoint.

## Running Alongside Jarvis Chat

When Jarvis Registry is co-deployed with **Jarvis Chat**:

- **`MONGO_URI` must point to Jarvis Chat's MongoDB.** Jarvis Registry and Jarvis Chat share MongoDB collections (users, sessions, permissions, and configuration). Running separate MongoDB instances breaks cross-product identity and data sharing.
- **Sharing Redis and Weaviate with Jarvis Chat is optional.** Pointing `REDIS_URI` and `WEAVIATE_*` at Chat's instances reduces operational overhead and matches how ASCENDING operates its own and client environments, though dedicated instances also work.
- **Set `seed_secret = false`** in `registry-aws` when adopting an existing AWS Secrets Manager secret populated for the environment, and `create_databases = false` so Helm does not deploy duplicate databases.
- See `deploy/examples/existing-cluster/terraform.tfvars.example` for a complete co-deployed configuration (including `alb_join_existing = true` to share Chat's ALB IngressGroup).

## Upgrading from Chart `<= 0.4.0`

In chart versions `<= 0.4.0`, the bundled databases were gated behind `standalone: false` (off by default). Starting with the restructured chart, `registry.mongodb.enabled`, `registry.redis.enabled`, and `registry.weaviate.enabled` all default to **`true`**.

When upgrading an existing co-deployed or bring-your-own-database installation from chart `<= 0.4.0`:

1. Set all three database switches to `false` **in the exact same Terraform/Helm change as the chart version bump**:
   - Via Terraform (`registry-aws`): `create_databases = false`
   - Via Helm values:
     ```yaml
     registry:
       mongodb:
         enabled: false
       redis:
         enabled: false
       weaviate:
         enabled: false
     ```
2. Run `terraform plan` (or `helm diff`) and verify that no `*-mongodb`, `*-redis`, or `*-weaviate` StatefulSets/Deployments are being created before applying.

Omitting these switches during the upgrade causes Helm to provision new empty in-cluster databases and override `MONGO_URI`/`REDIS_URI`/`WEAVIATE_*` in the application pods.
