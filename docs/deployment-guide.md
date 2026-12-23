# [Jarvis Registry](https://ascendingdc.com/jarvis-ai/jarvis-registry) Deployment Guide — Production (Component Reference)

> **Looking to deploy on AWS?** Start with the [AWS Quickstart (Terraform & EKS)](deploy-aws-quickstart.md) and [Bring Your Own Databases](deploy-databases.md). On AWS, the Terraform modules under `deploy/terraform/modules/` are the supported entry point—this page serves as the cloud-platform-agnostic **component reference** explaining what each phase creates and why.
>
> **Azure (AKS):** Terraform modules cover AWS only; Azure installs configure the chart directly.

[Request a Jarvis Registry demo](https://ascendingdc.com/about/contact-us/?p=https%3A%2F%2Fjarvisregistry.com%2Fdeployment-guide%2F){ .md-button .md-button--primary }

---

## Prerequisites

Before starting a production deployment, ensure you have:

- ✅ A **target Kubernetes cluster** (or, on AWS, use the `eks-cluster` Terraform module to provision a new EKS Auto Mode cluster)
- ✅ `kubectl` configured and connected to the cluster
- ✅ **OIDC / Workload Identity** enabled on the cluster (required for pod-level cloud identity)
- ✅ An **Identity Provider (IdP)** configured — Microsoft Entra ID or Google Workspace (see [Entra ID Setup](entra-id-setup.md) or [Google SSO Onboarding](runbooks/google-sso-onboarding.md))

> **AWS (EKS):** Admin access to the target AWS account and an ACM certificate in the target region for your Registry domain. On a new cluster, `deploy/terraform/modules/eks-cluster` provisions the VPC, EKS Auto Mode cluster, OIDC provider, default `gp3` StorageClass, `alb` IngressClass, and External Secrets Operator automatically.

> **Azure (AKS):** Admin access to the Azure subscription and an existing Resource Group. Both OIDC Issuer and Workload Identity must be enabled on the cluster, with a **System node pool** (system components) and a **User node pool** (application workloads). `cert-manager` handles TLS certificate issuance automatically.

---

## Overview — Deployment Phases

```mermaid
flowchart LR
    %% ===== Identity Provider =====
    subgraph IdP["🔐 Identity Provider (IdP)"]
        direction TB
        Entra["Entra ID"]
        Google["Google Workspace"]
    end

    %% ===== Kubernetes Cluster =====
    subgraph K8s["☸️ Kubernetes Cluster"]
        direction TB

        subgraph Ingress["🌐 Ingress"]
            ALB["ALB (AWS) /<br/>App Gateway for Containers (Azure)"]
        end

        subgraph AppPods["⚙️ Application Pods"]
            direction LR
            AuthServer["Auth Server"]
            Frontend["Registry Frontend"]
            Backend["Registry Backend"]
            Workers["Workflow & Skill Scan Workers"]
        end

        subgraph DataCache["💾 Data & Cache"]
            direction TB
            Redis["Redis"]
            MongoDB["MongoDB"]
            Weaviate["Weaviate"]
        end

        subgraph Observability["📊 Observability"]
            direction TB
            Grafana["Grafana<br/><i>(optional)</i>"]
            Prometheus["Prometheus<br/><i>(optional)</i>"]
            OTel["OTel Collector"]
        end
    end

    %% ===== External Services =====
    subgraph Remote["🔌 MCP Servers"]
        direction TB
        RMCP1["MCP Server 1"]
        RMCP2["MCP Server 2"]
    end

    subgraph ExtObs["📈 Your Own Observability Tool"]
        direction TB
        Datadog["Datadog"]
        Splunk["Splunk"]
        NewRelic["New Relic"]
    end

    %% ===== Connections =====
    ALB ==> AuthServer
    ALB ==> Frontend
    Frontend ==> Backend
    AuthServer <==> IdP
    Backend ==> Remote
    OTel -.-> ExtObs

    %% Keep Data & Cache and Observability on the same row
    DataCache ~~~ Observability

    %% ===== Styling =====
    classDef idpStyle fill:#d4f5d4,stroke:#4a9d4a,stroke-width:2px
    classDef k8sStyle fill:#fff8d6,stroke:#c9a227,stroke-width:2px
    classDef ingressStyle fill:#d6e8e3,stroke:#5a9b8c,stroke-width:1.5px
    classDef podsStyle fill:#fce5b6,stroke:#d99a3a,stroke-width:1.5px
    classDef dataStyle fill:#fce5b6,stroke:#d99a3a,stroke-width:1.5px
    classDef obsStyle fill:#fce5b6,stroke:#d99a3a,stroke-width:1.5px
    classDef remoteStyle fill:#d4f5d4,stroke:#4a9d4a,stroke-width:2px
    classDef nodeStyle fill:#dcd6f7,stroke:#6b5fb5,stroke-width:1px
    classDef extStyle fill:#f7d6e0,stroke:#b55f7c,stroke-width:1.5px

    class IdP idpStyle
    class K8s k8sStyle
    class Ingress ingressStyle
    class AppPods podsStyle
    class DataCache dataStyle
    class Observability obsStyle
    class Remote remoteStyle
    class ExtObs extStyle
    class Entra,Google,ALB,AuthServer,Frontend,Backend,Workers,Redis,MongoDB,Weaviate,Grafana,Prometheus,OTel,RMCP1,RMCP2,Datadog,Splunk,NewRelic nodeStyle
```

| # | Phase | Description | AWS Automation |
|---|---|---|---|
| 1 | Cluster Drivers & Add-ons | Load balancing, default storage, and External Secrets Operator | `deploy/terraform/modules/eks-cluster` |
| 2 | Identity & Permissions | Fine-grained pod-level cloud access (IRSA / Workload Identity) | `deploy/terraform/modules/registry-aws` |
| 3 | Application Cloud Resources | Cloud secrets store (Secrets Manager / Key Vault) | `deploy/terraform/modules/registry-aws` |
| 4 | Application Secrets | Runtime environment variables and cryptographic keys | `deploy/terraform/modules/registry-aws` (`seed_secret`) |
| 5 | Registry Helm Chart Deployment | Workloads, optional bundled DBs, chart-owned Ingress & SecretStore | `deploy/terraform/modules/registry-aws` (`helm_release`) |
| 6 | DNS Finalization | Domain wiring and HTTPS verification | Manual DNS record (CNAME / Alias) |

---

## Phase 1 — Cluster Drivers & Add-ons

> **AWS (`eks-cluster` module):** On AWS, `deploy/terraform/modules/eks-cluster` provisions this entire phase automatically using **EKS Auto Mode** (built-in ALB controller + EBS CSI), a local `cluster-defaults` Helm chart (`gp3` default `StorageClass`, `alb` `IngressClass` + `IngressClassParams`), and the External Secrets Operator. If deploying onto an existing EKS cluster (`deploy/examples/existing-cluster`), ensure these cluster-wide prerequisites are already installed.

### Shared (Both Platforms)

| Driver / Add-on | Delivery | Purpose |
|---|---|---|
| **External Secrets Operator** | Helm Release | Watches `ExternalSecret` resources and syncs secrets from the cloud secrets store into Kubernetes `Secret` objects. Requires cloud identity. |
| **Databases (MongoDB, Redis, Weaviate)** | Built-in StatefulSet/Deployment or Bring-Your-Own | No database operator is required. By default the chart bundles a single-member MongoDB replica set (`rs0`) StatefulSet plus single-replica Redis and Weaviate for trials; production environments should bring their own managed or HA databases (see [Bring Your Own Databases](deploy-databases.md)). |

### AWS (EKS)

| Driver / Add-on | Delivery | Purpose |
|---|---|---|
| **ALB Load Balancing** | EKS Auto Mode (`eks.amazonaws.com/alb`) or AWS Load Balancer Controller | Provisions and manages AWS ALBs from the chart-owned Kubernetes `Ingress`. Managed by `eks-cluster` via Auto Mode and the `alb` `IngressClass`. |
| **EBS Storage (`gp3`)** | EKS Auto Mode (`ebs.csi.eks.amazonaws.com`) or EBS CSI Driver | Dynamic encrypted EBS volume provisioning when bundled databases (`create_databases = true`) are enabled. Managed by `eks-cluster` via the default `gp3` `StorageClass`. |
| **Amazon CloudWatch Observability** | EKS Managed Add-on *(optional)* | Forwards container logs and metrics to CloudWatch when desired. |

### Azure (AKS)

> Terraform modules cover AWS only; Azure installs configure the chart directly.

| Driver / Add-on | Delivery | Purpose |
|---|---|---|
| **Azure ALB Controller** | Helm Release | Manages Azure Application Gateway for Containers from Kubernetes Ingress resources. Requires a Managed Identity with Workload Identity federation. |
| **cert-manager** | Helm Release | Automates TLS certificate issuance and renewal for the Registry Ingress domain. |

> ⚠️ Note: AKS has Azure Disk CSI built in — no separate storage driver installation is needed. The ALB Controller and External Secrets Operator each require their Federated Identity Credentials to be configured before their Helm releases are installed (see Phase 2).

---

## Phase 2 — Identity & Permissions

Pod-level cloud access is granted through each platform's workload identity mechanism. No static credentials or secrets are mounted into pods.

### AWS (EKS) — IRSA (managed by `registry-aws`)

`deploy/terraform/modules/registry-aws` creates and binds the IAM roles below via the cluster's OIDC provider:

| Role | Permissions | Used By |
|---|---|---|
| **Registry Role** (`aws_iam_role.registry`) | `s3:ListAllMyBuckets`, Secrets Manager read on the Registry secret ARN, Bedrock APIs | Registry workloads and the chart-owned ESO `SecretStore` (via `registry-service-account`) |
| **AgentCore Federation Role** (`aws_iam_role.agentcore`, optional) | `bedrock-agentcore:ListAgentRuntimes`, `GetAgentRuntime`, `InvokeAgentRuntime` — assumed by the Registry role | AgentCore integration (`agentcore_federation_enabled = true`) |

*(Cluster-level ALB and EBS CSI roles are handled automatically by EKS Auto Mode in `eks-cluster`, or by your existing cluster tooling on self-managed EKS.)*

### Azure (AKS) — Workload Identity

> Terraform modules cover AWS only; Azure installs configure these resources directly.

Kubernetes service accounts are federated to Azure Managed Identities through the AKS OIDC issuer.

**Managed Identities and their Azure RBAC roles:**

| Identity | Azure Role | Scope | Used By |
|---|---|---|---|
| **ALB Controller MI** | Network Contributor | Resource Group + AKS node resource group (`MC_*`) | Azure ALB Controller |
| **ALB Controller MI** | AppGw for Containers Configuration Manager | AKS node resource group (`MC_*`) | Azure ALB Controller |
| **External Secrets MI** | Key Vault Secrets User | Key Vault | External Secrets Operator (operator + SecretStore) |
| **Registry MI** | Key Vault Secrets User | Key Vault | Registry backend pod |

**Federated Identity Credentials** (binds each MI to a specific Kubernetes service account via the AKS OIDC issuer):

| Federated Credential | Managed Identity | Kubernetes Service Account |
|---|---|---|
| ALB Controller FIC | ALB Controller MI | `azure-alb-system` namespace → `alb-controller-sa` |
| ESO Operator FIC | External Secrets MI | `external-secrets` namespace → `external-secrets` |
| ESO SecretStore FIC | External Secrets MI | `jarvis` namespace → `external-secrets-service-account` |
| Registry FIC | Registry MI | `jarvis` namespace → `registry-service-account` |

---

## Phase 3 — Application Cloud Resources

### AWS (EKS) — managed by `registry-aws`

| Resource | Purpose |
|---|---|
| **Secrets Manager — Registry Secret** (`aws_secretsmanager_secret.registry`) | Stores all Registry application environment variables as a single JSON blob (default name `<name>/registry-env`). Synced into the cluster as `registry-env` by External Secrets Operator. |

### Azure (AKS)

| Resource | Purpose |
|---|---|
| **Azure Key Vault** | Stores Registry application secrets as individual Key Vault Secrets. Accessed by pods via External Secrets Operator using Workload Identity. RBAC-based authorization enabled. Soft-delete enabled (7-day retention). |

---

## Phase 4 — Application Secrets

All secrets must be populated **before** application pods start.

> **AWS (EKS — managed by `registry-aws`):** On first install (`seed_secret = true`), `registry-aws` automatically generates all cryptographic keys and built-in database credentials using Terraform `ephemeral` resources and merges them with your `app_secrets` (IdP credentials) into AWS Secrets Manager via write-only `secret_string_wo` (nothing enters Terraform plan or state) on the first apply only; afterwards, edit the Secrets Manager JSON directly (External Secrets and Reloader roll it out). Non-sensitive domain/routing variables (`REGISTRY_URL`, `REGISTRY_CLIENT_URL`, `AUTH_SERVER_*`, `NGINX_BASE_PATH`, `MCPGW_ALLOWED_*`, `AWS_REGION`) are injected via `registry.extraEnv`. For adopted environments (`seed_secret = false`), populate the existing Secrets Manager JSON blob directly.

> **Azure (AKS):** Secrets are stored as **individual secrets** in Azure Key Vault and synced via the chart's `SecretStore` and `ExternalSecret`.

| Category | Keys | Notes |
|---|---|---|
| **Crypto / Auth Tokens** | `SECRET_KEY`, `CREDS_KEY`, `REGISTRY_CLIENT_SECRET`, `JWT_PRIVATE_KEY`, `JWT_PUBLIC_KEY` | Auto-generated on AWS when `seed_secret = true`; otherwise generate using the [Generate Secrets](generate-secrets.md) page |
| **Identity Provider** | Entra ID: `AUTH_PROVIDER=entra`, `ENTRA_TENANT_ID`, `ENTRA_CLIENT_ID`, `ENTRA_CLIENT_SECRET`, and the four `JARVIS_REGISTRY_*_GROUP_OBJECT_ID` UUIDs; or Google Workspace: `AUTH_PROVIDER=google`, `ENTRA_ENABLED=false`, `GOOGLE_ENABLED=true`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, etc. | See [Entra ID Setup](entra-id-setup.md) or [Google SSO Onboarding](runbooks/google-sso-onboarding.md) |
| **Built-in / External Databases** | Built-in (`seed_secret = true`): `MONGODB_ADMIN_PASSWORD`, `MONGODB_KEYFILE`, `WEAVIATE_API_KEY` (auto-generated). External: `MONGO_URI`, `REDIS_URI`, `WEAVIATE_HOST`, `WEAVIATE_PORT`, `WEAVIATE_API_KEY` | See [Bring Your Own Databases](deploy-databases.md) |
| **AgentCore / AI Foundry** *(optional)* | Foundry endpoint, project endpoint, model deployment names | Required if Azure AI Foundry or AgentCore is used as the LLM/agent backend |

---

## Phase 5 — Registry Helm Chart Deployment

On **AWS**, the Helm release (`jarvis-registry` from `oci://ghcr.io/ascending-llc/jarvis-chart/jarvis-registry`) is managed by `deploy/terraform/modules/registry-aws` (`helm_release.registry`). See [AWS Quickstart](deploy-aws-quickstart.md) for the complete Terraform and CI workflow.

On **Azure**, Terraform modules cover AWS only; Azure installs configure the Helm chart (`deploy/helm/jarvis-registry` / `oci://ghcr.io/ascending-llc/jarvis-chart/jarvis-registry`) directly with your Azure Key Vault `SecretStore`, Workload Identity annotations, and Application Gateway Ingress settings.

### 5.1 Application Workloads

| Component | Role | Default Enabled |
|---|---|---|
| **Registry Backend** | Core API, [MCP server registry](https://exploreagentic.ai/), [A2A agent registry](https://ascendingdc.com/jarvis-ai/agent-flow/), tool discovery; runs DB migrations as an initContainer | Always |
| **Registry Frontend** | Web UI & Nginx reverse proxy serving `/gateway/` and rewriting `/gateway/api/` and `/gateway/proxy/` to the backend | Always |
| **[Auth Server](https://ascendingdc.com/jarvis-ai/governed-ai/)** | OAuth2/OIDC authorization server and IdP login proxy (`/.well-known/*`, `/auth/*`) | Always |
| **Workflow Worker** | Executes scheduled and triggered agent workflows | Always |
| **Skill Scan Worker** *(optional)* | Scans private skills in an isolated egress `NetworkPolicy` (`registry.skillScan.enabled`) | Off |
| **Secret Reloader** | Watches `registry-env` and rolling-restarts Registry Deployments on secret updates | Always |
| **MongoDB** *(optional)* | Single-member replica set (`rs0`) StatefulSet for trials (`registry.mongodb.enabled`) | On (set `create_databases = false` in prod) |
| **Weaviate** *(optional)* | Vector database for semantic search (`registry.weaviate.enabled`) | On (set `create_databases = false` in prod) |
| **Redis** *(optional)* | Session cache and lock/task broker (`registry.redis.enabled`) | On (set `create_databases = false` in prod) |
| **Monitoring Stack** *(optional)* | OpenTelemetry Collector + optional Prometheus/Grafana (`registry.monitoring.enabled`) | Off |

### 5.2 Kubernetes Resources Created by the Helm Chart

| Resource | Purpose |
|---|---|
| **Ingress** (`registry.ingress.enabled: true`) | Chart-owned Ingress routing `/.well-known` and `/auth` (configurable via `authServerPathPrefix`) to `auth-server`, and `/gateway` to `registry-frontend`. Supports standalone ALBs and co-deployed ALB IngressGroups (`alb_join_existing = true`). |
| **SecretStore** | Chart-owned ESO `SecretStore` connecting to AWS Secrets Manager (IRSA) or Azure Key Vault (Workload Identity) via `registry.secretStore.provider`. |
| **ExternalSecret** | Pulls secrets from the cloud store into the `registry-env` Kubernetes `Secret` in the release namespace. |
| **ServiceAccount** | Workload identity ServiceAccount annotated with the AWS IRSA role ARN or Azure Workload Identity client ID. |
| **Reloader** | Namespace-scoped Stakater Reloader Deployment + RBAC scoped strictly to `jarvis-registry.reloader/auto` so it never restarts Jarvis Chat pods in shared namespaces. |

### 5.3 Key Configuration Inputs

**AWS (Terraform `registry-aws` variables):**
- `chart_version` (lockstep release version; optional `image_tag` override)
- `domain`, `ingress_class_name`, `certificate_arn` (or `alb_group_name` + `alb_join_existing = true` when sharing an ALB with Jarvis Chat)
- `create_databases` (`true` for trial built-in DBs; `false` for bring-your-own or shared Jarvis Chat DBs)
- `seed_secret` (`true` on fresh installs, with `app_secrets` supplied on the first apply only; `false` when adopting an existing Secrets Manager secret)
- `monitoring_enabled` and `agentcore_federation_enabled` (optional integrations)

**Azure (AKS Helm chart values):**
- `registry.secretStore.provider.azurekv` (Key Vault URI, tenant ID, Workload Identity `serviceAccountRef`)
- `registry.serviceAccount.annotations` (Workload Identity client ID)
- `registry.ingress` (`enabled: true`, `host`, `className`, `annotations`, `tls`)
- `registry.mongodb.enabled`, `registry.redis.enabled`, `registry.weaviate.enabled`
- `registry.extraEnv` or Key Vault entries for service URLs and AI Foundry settings

#### Dedicated hostname and HTTP Strict Transport Security (HSTS)

Serve Registry and Chat on a dedicated subdomain such as `jarvis.client.com`. HSTS covers every path on the hostname, including `/gateway` and `/auth`. Keep the HTTP-to-HTTPS redirect because browsers learn the policy only after receiving a valid HTTPS response.

Once HTTPS works, enable HSTS where TLS terminates. Check every hostname on the listener first, since the ALB adds the header to all of its responses.

- **Standalone AWS ALB** — Set `hsts_header_value = "max-age=300"` in Terraform. The default `""` omits the annotation. A configured domain and certificate are required.

    If your custom Helm values already set `alb.ingress.kubernetes.io/listener-attributes.HTTPS-443`, enabling `hsts_header_value` replaces the entire annotation. To preserve other listener attributes, leave `hsts_header_value` empty and add `routing.http.response.strict_transport_security.header_value=max-age=300` to the existing comma-separated list.

- **Shared AWS ALB** — Leave `hsts_header_value` empty. Set the following annotation once on the primary (Chat) Ingress, even if several environments share the listener.

  ```yaml
  alb.ingress.kubernetes.io/listener-attributes.HTTPS-443: routing.http.response.strict_transport_security.header_value=max-age=300
  ```

- **Azure** — Set `Strict-Transport-Security` at Application Gateway for Containers or the gateway that terminates TLS.

For a self-managed AWS Load Balancer Controller, verify that the running controller image is [v2.10.1](https://github.com/kubernetes-sigs/aws-load-balancer-controller/releases/tag/v2.10.1) or later for [HTTPS listener attributes](https://kubernetes-sigs.github.io/aws-load-balancer-controller/latest/guide/ingress/annotations/#listener-attributes). Check that the controller's IAM role allows `elasticloadbalancing:DescribeListenerAttributes` and `elasticloadbalancing:ModifyListenerAttributes` on the target listener. For EKS Auto Mode, check whether `IngressClassParams.spec.listeners` overrides the annotation.

Start with `max-age=300` (five minutes). After a full day without HTTPS issues, increase it to `max-age=31536000` (one year). Omit `preload`. Use `includeSubDomains` only if you control every subdomain below the hostname and all of them support HTTPS. Never use it on an apex domain shared with other services.

To withdraw the policy, serve `max-age=0` over valid HTTPS. Removing the annotation alone does not clear a browser's cached policy.

### 5.4 Outbound Network Policy

Jarvis Registry enforces a configurable outbound network policy on all user-registered MCP servers, A2A agents and their OAuth endpoints (in both `registry-backend` and `registry-workflow-worker`).

- **Default behaviour:** Public (globally routable) addresses are allowed. Private / non-global addresses (RFC 1918, CGNAT, ULA, the NAT64 local-use prefix `64:ff9b:1::/48`) are denied unless explicitly allowlisted. Loopback, link-local, multicast and reserved non-routable ranges are always denied and cannot be allowlisted; configuring a CIDR that overlaps an always-denied range fails startup.
- **IPv4 inside IPv6:** IPv4-mapped (`::ffff:a.b.c.d`) and well-known NAT64 (`64:ff9b::a.b.c.d`) addresses are checked as the IPv4 address they embed. Public IPv4 servers reached through DNS64/NAT64 therefore need no allowlist entry, and private ones are allowlisted with their IPv4 CIDR (e.g. `10.20.0.0/16`). CIDRs written in these IPv6 forms are rejected at startup.
- **Environment variables:**
  - `EGRESS_ALLOWED_CIDRS` — JSON list of allowlisted CIDR blocks (e.g. `["10.20.0.0/16"]`).
  - `EGRESS_ALLOWED_HOSTS` — JSON list of allowlisted hostnames, either exact lower-case names or wildcard suffixes `*.suffix` (e.g. `["mcp.internal.example.com", "*.mcp.svc.cluster.local"]`).
- **Helm values:**

```yaml
registry:
  egress:
    allowedCidrs:
      - "10.20.0.0/16"
    allowedHosts:
      - "mcp.internal.example.com"
      - "*.mcp.svc.cluster.local"
```

> **Warning:** Prefer allowlisting specific internal hostnames (`allowedHosts`) over broad VPC or cluster CIDRs. Avoid allowlisting a CIDR that contains the cluster's own pod or service network where `auth-server`, Redis, MongoDB or Weaviate run.

---

## Phase 6 — DNS Finalization

### AWS (EKS)

After Terraform finishes, fetch the ALB hostname from the chart-owned Ingress:

```bash
kubectl get ingress -n jarvis-registry
```

1. Create a **CNAME** (or Route 53 Alias) record pointing your domain → the ALB `ADDRESS` hostname.
2. Confirm the ACM certificate is in **Issued** status.
3. Verify `https://<your-domain>/gateway/`, `https://<your-domain>/gateway/api/auth/config`, and `https://<your-domain>/.well-known/openid-configuration` return HTTP 200 (or run `deploy/scripts/smoke-test.sh https://<your-domain>`).

### Azure (AKS)

After the Helm release is deployed, read the **Application Gateway for Containers** frontend hostname or IP from the Azure Portal or Ingress status:

1. Create a **CNAME** (or A record) pointing your domain → the Application Gateway address.
2. Confirm **cert-manager** has issued the TLS certificate (`kubectl get certificate -n <namespace>`).
3. Verify HTTPS resolves cleanly on your domain.

---

## Post-Deployment Checklist

- [ ] All `jarvis-registry-*` Deployments in the target namespace are **Available** (`kubectl rollout status`)
- [ ] `deploy/scripts/smoke-test.sh https://<your-domain>` passes all three checks (`/gateway/`, `/gateway/api/auth/config`, `/.well-known/openid-configuration`)
- [ ] HTTPS is accessible on the domain with a valid TLS certificate
- [ ] If HSTS is enabled on AWS, `aws elbv2 describe-listener-attributes --listener-arn "$LISTENER_ARN"` shows the expected `routing.http.response.strict_transport_security.header_value` on HTTPS 443 with no embedded quotes.
- [ ] If HSTS is enabled, `curl -sSI https://<domain>/gateway/ | grep -i '^strict-transport-security:'` returns exactly one header with the configured value and no extra quotes. Verify the same header on the auth endpoint with `curl -sS -D - -o /dev/null https://<domain>/auth/oauth2/providers | grep -i '^strict-transport-security:'` (GET).
- [ ] Users can sign in via Entra ID or Google Workspace
- [ ] [MCP servers and agents](https://exploreagentic.ai/) are visible and discoverable in the Registry UI
