# Deploy Assets — Maintainer Guide

This directory contains the Helm chart, Terraform modules, runnable example roots, and deployment helper scripts for Jarvis Registry.

## Directory Layout

```text
deploy/
├── .tflint.hcl                        # Shared TFLint config (Terraform + AWS ruleset)
├── README.md                          # This guide (maintainer-facing)
├── helm/
│   └── jarvis-registry/               # Public Helm chart (Chart.yaml stays at 0.0.0-dev in git)
│       ├── templates/                 # Workloads, Ingress, SecretStore, Reloader, bundled DBs, monitoring
│       └── tests/                     # helm-unittest suites and scenario values files
├── terraform/
│   └── modules/
│       ├── eks-cluster/               # VPC + EKS Auto Mode + cluster-defaults chart + ESO
│       └── registry-aws/              # IRSA roles, Secrets Manager secret (+ ephemeral seed), Helm release
├── examples/
│   ├── bootstrap-state/               # Local-state root that creates the Terraform state S3 bucket
│   ├── quickstart/                    # Full greenfield stack (eks-cluster + registry-aws)
│   └── existing-cluster/              # Installs registry-aws onto an existing EKS cluster
└── scripts/
    ├── plan-destroy-guard.sh          # Fails if a Terraform JSON plan deletes/replaces any resource
    ├── smoke-test.sh                  # Dependency-free (curl + jq) post-deploy health check
    └── tests/                         # Fixture plans and offline test runners for deploy scripts
```

## Lockstep Versioning & Chart Publishing

- In git, `deploy/helm/jarvis-registry/Chart.yaml` remains pinned at `version: 0.0.0-dev` and `appVersion: "0.0.0-dev"`.
- Releases are cut via `.github/workflows/tag_build_images.yaml`:
  1. `bump-version-and-tag` creates tag `ascX.Y.Z`.
  2. `build-images` builds and pushes all application images tagged `ascX.Y.Z` to `ghcr.io/ascending-llc/jarvis/*`.
  3. `publish-chart` packages `deploy/helm/jarvis-registry` with `--version X.Y.Z --app-version ascX.Y.Z` and pushes it to `oci://ghcr.io/ascending-llc/jarvis-chart/jarvis-registry`.
- Because `jarvis-registry.imageTag` defaults to `.Chart.AppVersion`, selecting chart `X.Y.Z` moves every Registry container image in lockstep unless `registry.imageTag` / `image_tag` overrides it.

## Running Tests Locally

All chart, Terraform, and script checks run offline without AWS credentials:

```bash
# Run all Helm + Terraform checks (matches CI)
uv run poe check-deploy

# Run individually
uv run poe check-helm
uv run poe check-terraform

# Run deploy script tests (destroy-guard fixtures + smoke-test mock HTTP tests)
./deploy/scripts/tests/test-plan-destroy-guard.sh
./deploy/scripts/tests/test-smoke-test.sh

# Lint scripts and GitHub workflows
shellcheck deploy/scripts/*.sh deploy/scripts/tests/*.sh
actionlint
```

CI enforces these in `.github/workflows/helm-chart.yml`, `.github/workflows/terraform-modules.yml`, and `.github/workflows/lint.yml`.

## `e2e-sandbox` Setup (One-Time Maintainer Setup)

`.github/workflows/e2e-quickstart.yml` deploys `deploy/examples/quickstart/` into a dedicated sandbox AWS account against the in-repo chart, runs `smoke-test.sh`, always tears everything down, and runs a daily `leftover-check`.

### 1. Sandbox AWS Account Prerequisites

1. **Dedicated sandbox AWS account** (isolated from DEMO/PROD/client accounts) with an **AWS Budget alarm** (e.g. $50–$100/month threshold alerting engineering) as a backstop against leaked resources.
2. **GitHub OIDC identity provider** (`https://token.actions.githubusercontent.com`, audience `sts.amazonaws.com`) and a deploy IAM role trusted only by this repository's protected `e2e-sandbox` environment:
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Principal": {
           "Federated": "arn:aws:iam::<SANDBOX_ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com"
         },
         "Action": "sts:AssumeRoleWithWebIdentity",
         "Condition": {
           "StringEquals": {
             "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
             "token.actions.githubusercontent.com:sub": "repo:ascending-llc/jarvis-registry:environment:e2e-sandbox"
           }
         }
       }
     ]
   }
   ```
   *(AWS IAM only evaluates `aud` and `sub` for GitHub OIDC; enforce Environment protection rules on `e2e-sandbox`, or customize the repository's `sub` claim to embed `workflow_ref` if you also want IAM-level workflow scoping.)*
   Grant the role permissions to manage VPC, EKS, IAM, KMS, EC2, ELBv2, Secrets Manager, S3 state objects, and CloudWatch Logs in the sandbox account (in a dedicated isolated sandbox account, `AdministratorAccess` + an AWS Budget alarm is simplest).
3. **S3 Terraform state bucket** in the target region (versioning + SSE-S3 enabled; you can create it with `deploy/examples/bootstrap-state/`).
4. **ACM certificate** for `E2E_DOMAIN` in the target region. An imported self-signed certificate is sufficient because `smoke-test.sh --connect-to` passes `-k` to `curl`.

### 2. GitHub Environment `e2e-sandbox`

Create a GitHub Environment named `e2e-sandbox` in `ascending-llc/jarvis-registry` (enable **Required reviewers** or restrict deployment branches to protect the sandbox role) with:

**Environment Secrets:**

| Secret | Value |
|---|---|
| `AWS_ROLE_ARN` | Sandbox OIDC IAM role ARN |
| `E2E_APP_SECRETS` | JSON map of placeholder IdP settings satisfying backend startup validation (see below) |

**Environment Variables:**

| Variable | Value |
|---|---|
| `AWS_REGION` | Target AWS region (e.g. `us-east-1`) |
| `TF_STATE_BUCKET` | Sandbox S3 state bucket name |
| `E2E_DOMAIN` | Hostname matching the ACM certificate (e.g. `e2e.registry.internal`) |
| `E2E_CERTIFICATE_ARN` | ACM certificate ARN in `AWS_REGION` |

**Minimal valid `E2E_APP_SECRETS` JSON placeholder (Entra mode):**

> All four Entra group Object IDs must be valid, distinct UUIDs so `registry-backend` and `auth-server` pass startup validation.

```json
{
  "AUTH_PROVIDER": "entra",
  "ENTRA_TENANT_ID": "00000000-0000-4000-8000-000000000001",
  "ENTRA_CLIENT_ID": "00000000-0000-4000-8000-000000000002",
  "ENTRA_CLIENT_SECRET": "e2e-placeholder-secret",
  "JARVIS_REGISTRY_ADMIN_GROUP_OBJECT_ID": "11111111-1111-4111-8111-111111111111",
  "JARVIS_REGISTRY_POWER_USER_GROUP_OBJECT_ID": "22222222-2222-4222-8222-222222222222",
  "JARVIS_REGISTRY_USER_GROUP_OBJECT_ID": "33333333-3333-4333-8333-333333333333",
  "JARVIS_REGISTRY_READ_ONLY_GROUP_OBJECT_ID": "44444444-4444-4444-8444-444444444444"
}
```

## Release Procedure (Pre-Tag E2E Check)

Before cutting a new chart/app release via `.github/workflows/tag_build_images.yaml`:

1. Trigger **Actions → E2E Quickstart (`e2e-quickstart.yml`)** manually on the release candidate commit:
   - `ref`: release commit SHA or branch name
   - `image_tag`: an existing published image tag (e.g. the latest `asc*` release or a candidate build tag, since `Chart.yaml` in git uses `0.0.0-dev`)
2. Confirm that:
   - `apply` provisions `deploy/examples/quickstart/` with the in-repo chart and passes `smoke-test.sh` (verifying built-in MongoDB replica-set initialization, credential injection, and seeded secret completeness);
   - `destroy` completes cleanly with zero leftover resources for that run.
3. Proceed with `tag_build_images.yaml`.

> `e2e-quickstart` is intentionally **not** a hard gate on `tag_build_images.yaml`, so a transient AWS sandbox outage cannot block an urgent release.
