# AWS Quickstart (Terraform & EKS)

Deploy Jarvis Registry to Amazon EKS with Terraform in a single repeatable workflow.

[Request a Jarvis Registry demo](https://ascendingdc.com/about/contact-us/?p=https%3A%2F%2Fjarvisregistry.com%2Fdeploy-aws-quickstart%2F){ .md-button .md-button--primary }

## What You Get

Running the `quickstart` root provisions:

- A dedicated VPC (public and private subnets across 2 Availability Zones, NAT gateway) and an **Amazon EKS Auto Mode** cluster with managed compute, EBS CSI (`gp3` default `StorageClass`), native ALB load balancing (`alb` `IngressClass`), and the External Secrets Operator.
- **Jarvis Registry** (`registry-backend`, `registry-frontend`, `auth-server`, `workflow-worker`, and Secret Reloader) plus built-in **MongoDB**, **Redis**, and **Weaviate** for quick trials.
- An AWS Secrets Manager secret seeded once on first install via Terraform write-only arguments (`secret_string_wo`) and `ephemeral` generators—neither generated keys nor identity-provider credentials are written to Terraform plan or state.
- HTTPS ingress reachable at `https://<your-domain>/gateway`.

### Prerequisites

- An **AWS account** with CLI credentials (`aws sts get-caller-identity` succeeds) and permissions to create VPC, EKS, IAM, Secrets Manager, and S3 resources.
- **Terraform** `>= 1.11` and **`kubectl`** installed locally.
- A **DNS domain** you control and an **AWS Certificate Manager (ACM)** certificate covering that domain in your target AWS region.
- An **Identity Provider** app registration for login:
  - Microsoft Entra ID: follow [Entra ID Setup](entra-id-setup.md) and [Entra Scope Groups](runbooks/entra-scope-groups.md).
  - Google Workspace: follow [Google SSO Onboarding](runbooks/google-sso-onboarding.md).

## Where to Keep Your Configuration

Copy `deploy/examples/` from `ascending-llc/jarvis-registry` into **your own private repository**.

> **Do not fork `ascending-llc/jarvis-registry` for your deployment config.** On GitHub, a fork of a public repository is always public, and its GitHub Actions logs are public too.

When you copy `deploy/examples/quickstart/` (or `existing-cluster/`) into your private repository, replace the local relative module paths (`../../terraform/modules/...`) in `main.tf` with pinned Git module sources referencing a release tag:

```hcl
# Replace <release-tag> with a GitHub Release tag (ascX.Y.Z) that includes deploy/terraform/modules/.
module "eks_cluster" {
  source = "git::https://github.com/ascending-llc/jarvis-registry.git//deploy/terraform/modules/eks-cluster?ref=<release-tag>"
  # ...
}

module "registry" {
  source = "git::https://github.com/ascending-llc/jarvis-registry.git//deploy/terraform/modules/registry-aws?ref=<release-tag>"
  # ...
}
```

### Customizing Beyond the Module Inputs

Most changes need no code changes: set module inputs, and pass extra Helm chart settings through the `registry-aws` module's `values` input. Upgrading is then a change of release tag. If you need something the inputs can't express, open an issue or pull request upstream asking for a new input.

If you must change the modules, chart, or workflows themselves, don't fork. Make a **private duplicate** instead, and keep this repository as an upstream remote so you can merge new releases:

```bash
git clone --bare https://github.com/ascending-llc/jarvis-registry.git
cd jarvis-registry.git
git push --mirror https://github.com/<your-org>/<your-private-repo>.git
```

In the duplicate:

- Point `chart_path` at your modified chart (container images still come from the public `ghcr.io/ascending-llc/jarvis/*`).
- Call your copy of `terraform-deploy.yaml`, and name your repository in the deploy role's `job_workflow_ref` condition.
- Disable workflows that only make sense for ASCENDING, such as `deploy.yaml` and the image and chart publishing workflows.

Every upstream release then means merging into your changes, so keep them small.

## Steps

### 1. Bootstrap Remote State

Create the S3 bucket that stores Terraform state. Terraform 1.11+ uses S3 native lockfiles (`use_lockfile = true`), so no DynamoDB table is required.

```bash
cd deploy/examples/bootstrap-state
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars and set a globally unique bucket_name and your region
terraform init
terraform apply
```

Note the `bucket_name` and `region` outputs.

### 2. Configure the Quickstart Root

```bash
cd ../quickstart
cp backend.hcl.example backend.hcl
cp terraform.tfvars.example terraform.tfvars
```

Edit `backend.hcl` with the S3 bucket name and region from Step 1, then edit `terraform.tfvars`:

- `region`: target AWS region (must match your ACM certificate's region)
- `name`: short resource prefix (e.g. `jarvis-registry-trial`)
- `domain`: public hostname for Registry (e.g. `registry.example.com`)
- `certificate_arn`: ARN of your ACM certificate
- `admin_principal_arns`: IAM user or role ARNs granted EKS cluster-admin access
- `chart_version`: release version from [GitHub Releases](https://github.com/ascending-llc/jarvis-registry/releases) (without the `asc` prefix, e.g. `0.5.21`)

### 3. Supply Identity-Provider Settings

Pass identity-provider settings through `app_secrets` (marked `ephemeral` and `sensitive` so values never enter Terraform plan or state). Use either an untracked, gitignored `secrets.auto.tfvars` file or the `TF_VAR_app_secrets` environment variable.

`app_secrets` is read only on the first apply: the module seeds the Secrets Manager secret once, so later edits to `app_secrets` (or to `TF_VAR_APP_SECRETS` in CI) have no effect. Remove `secrets.auto.tfvars` after the first successful apply, and change values afterwards as described in [Changing Secrets Later](#changing-secrets-later).

**Entra ID example (`secrets.auto.tfvars`):**

```hcl
app_secrets = {
  AUTH_PROVIDER                              = "entra"
  ENTRA_TENANT_ID                            = "<tenant-id>"
  ENTRA_CLIENT_ID                            = "<client-id>"
  ENTRA_CLIENT_SECRET                        = "<client-secret-value>"
  JARVIS_REGISTRY_ADMIN_GROUP_OBJECT_ID      = "<admin-group-uuid>"
  JARVIS_REGISTRY_POWER_USER_GROUP_OBJECT_ID = "<power-user-group-uuid>"
  JARVIS_REGISTRY_USER_GROUP_OBJECT_ID       = "<user-group-uuid>"
  JARVIS_REGISTRY_READ_ONLY_GROUP_OBJECT_ID  = "<read-only-group-uuid>"
}
```

All four Entra group Object IDs must be valid, distinct UUIDs, or the backend and auth-server pods will fail startup validation. Register `https://<your-domain>/auth/oauth2/callback/entra` as a **Web** redirect URI in your Entra app registration.

**Google Workspace-only example (`secrets.auto.tfvars`):**

```hcl
app_secrets = {
  AUTH_PROVIDER                   = "google"
  ENTRA_ENABLED                   = "false"
  GOOGLE_ENABLED                  = "true"
  GOOGLE_CLIENT_ID                = "<client-id>.apps.googleusercontent.com"
  GOOGLE_CLIENT_SECRET            = "<client-secret>"
  GOOGLE_ALLOWED_HD               = "example.com"
  GOOGLE_CUSTOMER_ID              = "C0xxxxxxx"
  GOOGLE_SERVICE_ACCOUNT_KEY_JSON = "{\"type\":\"service_account\",...}"
}
```

> Always set `ENTRA_ENABLED = "false"` for Google-only installs; otherwise `auth-server` expects the four Entra group UUIDs at startup. Register `https://<your-domain>/auth/oauth2/callback/google` as an Authorized redirect URI.

### 4. Initialize and Apply

```bash
terraform init -backend-config=backend.hcl
terraform apply
```

The first apply typically takes 15–20 minutes (VPC, EKS Auto Mode cluster, External Secrets Operator, Helm release, and built-in database initialization).

### 5. Point DNS at the ALB

Configure `kubectl` and read the provisioned ALB hostname from the Registry Ingress:

```bash
aws eks update-kubeconfig --name "$(terraform output -raw cluster_name)" --region <region>
kubectl get ingress -n jarvis-registry
```

Create a DNS **CNAME** (or Route 53 Alias) record pointing `<your-domain>` to the ALB `ADDRESS` hostname.

### 6. Open Jarvis Registry

Once DNS propagates, open the `registry_url` output (`https://<your-domain>/gateway`) and sign in through your configured identity provider:

```bash
terraform output -raw registry_url
```

## Existing Cluster

If you already operate an Amazon EKS cluster, start from `deploy/examples/existing-cluster/` instead of `quickstart/`. It calls only the `registry-aws` module and leaves cluster lifecycle to your existing tooling.

Your existing EKS cluster must already provide:

1. An **IAM OIDC provider** registered for IRSA.
2. An **ALB Ingress controller** (EKS Auto Mode or self-managed AWS Load Balancer Controller) and an `IngressClass` matching `var.ingress_class_name` (default `alb`).
3. A **default `StorageClass`** if you keep `create_databases = true` (not needed when bringing your own databases).
4. The **External Secrets Operator** (CRDs and controller).

See [Bring Your Own Databases](deploy-databases.md) for sharing databases with Jarvis Chat or connecting managed databases.

## Run It from CI

Call the reusable workflow in `ascending-llc/jarvis-registry` pinned to a release tag from your private repository:

```yaml
name: Deploy Jarvis Registry

on:
  workflow_dispatch:
    inputs:
      action:
        type: choice
        default: plan
        options: [plan, apply]
      allow_destroy:
        type: boolean
        default: false

permissions:
  id-token: write
  contents: read

jobs:
  deploy:
    # Replace <release-tag> with a GitHub Release tag (ascX.Y.Z) that includes terraform-deploy.yaml.
    uses: ascending-llc/jarvis-registry/.github/workflows/terraform-deploy.yaml@<release-tag>
    with:
      environment: production
      working_directory: quickstart
      backend_config_file: backend.hcl
      var_files: |
        terraform.tfvars
      action: ${{ inputs.action }}
      allow_destroy: ${{ inputs.allow_destroy }}
      aws_region: us-east-1
      smoke_test_namespace: jarvis-registry
      smoke_test_base_url: https://registry.example.com
      # Reach the ALB directly, so the smoke test also passes on the first apply,
      # before your DNS record points at the ALB:
      smoke_test_connect_to: ingress
    # Inherit environment secrets (AWS_ROLE_ARN, plus TF_VAR_APP_SECRETS on the first apply only)
    # resolved inside the called job's `environment: production` scope:
    secrets: inherit
```

### GitHub Environment & AWS OIDC Deploy Role

1. Create a GitHub **Environment** (e.g. `production`) in your private repo, enable **Required reviewers** for production approvals, and add `AWS_ROLE_ARN` and `TF_VAR_APP_SECRETS` as **environment secrets**. `TF_VAR_APP_SECRETS` holds the same identity-provider map as Step 3, written as a JSON object (for example `{"AUTH_PROVIDER":"entra","ENTRA_TENANT_ID":"..."}`). Add `TF_VAR_APP_SECRETS` before the first apply and delete it from the Environment once that apply succeeds; from then on the Environment holds only `AWS_ROLE_ARN`, and application secrets are changed in Secrets Manager (see [Changing Secrets Later](#changing-secrets-later)). A root that sets `seed_secret = false` (such as `existing-cluster` adopting an existing secret) never needs it. `TF_VAR_APP_SECRETS` is an Environment **secret** rather than a `workflow_dispatch` input, even though it is used only once, because secrets are encrypted at rest, masked in logs and scoped to the Environment's protection rules, whereas dispatch inputs are stored in plain text in the run's event payload and shown in the run UI. Using `secrets: inherit` lets the called workflow's `environment` job resolve those environment-scoped secrets by matching name. *(If you prefer explicit mapping such as `aws_role_arn: ${{ secrets.AWS_DEPLOY_ROLE_ARN }}`, store those as **repository secrets**, because a caller job cannot evaluate environment-only secrets.)*
2. Customize your private repository's OIDC `sub` claim so it includes `job_workflow_ref` (AWS IAM only evaluates `aud` and `sub` for GitHub OIDC—custom JWT claims like `job_workflow_ref` must be embedded in `sub`):

```bash
gh api --method PUT \
  /repos/<your-org>/<your-private-repo>/actions/oidc/customization/sub \
  -f use_default=false \
  -f 'include_claim_keys[]=repo' \
  -f 'include_claim_keys[]=environment' \
  -f 'include_claim_keys[]=job_workflow_ref'
```

3. Create an IAM Role in AWS whose trust policy restricts assumption to **your repository and environment** via **this reusable workflow at a released tag**:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {
        "Federated": "arn:aws:iam::<ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com"
      },
      "Action": "sts:AssumeRoleWithWebIdentity",
      "Condition": {
        "StringEquals": {
          "token.actions.githubusercontent.com:aud": "sts.amazonaws.com"
        },
        "StringLike": {
          "token.actions.githubusercontent.com:sub": "repo:<your-org>/<your-private-repo>:environment:production:job_workflow_ref:ascending-llc/jarvis-registry/.github/workflows/terraform-deploy.yaml@refs/tags/*"
        }
      }
    }
  ]
}
```

*(If you keep GitHub's default `sub` claim without customization, match `"StringEquals": { "token.actions.githubusercontent.com:sub": "repo:<your-org>/<your-private-repo>:environment:production" }` and rely on Environment required reviewers.)*

### Destroy Guard and Plan Summaries

- The reusable workflow masks your AWS Account ID immediately after OIDC login and **never prints the full `terraform plan` text** to job logs. Instead, it writes only resource change counts and addresses to `$GITHUB_STEP_SUMMARY` and uploads a `plan-summary-<environment>` artifact.
- Before applying, `deploy/scripts/plan-destroy-guard.sh` inspects `terraform show -json tfplan` and **fails the job** if any resource would be deleted or replaced (`"delete"` in `change.actions`) unless `allow_destroy: true` is explicitly passed. `import` and `forget` (`removed { lifecycle { destroy = false } }`) operations pass the guard.
- After an `apply`, `smoke_test_namespace` waits for every `jarvis-registry-*` Deployment to roll out, and `smoke_test_base_url` runs `deploy/scripts/smoke-test.sh`. With `smoke_test_connect_to: ingress`, the smoke test connects to the Registry Ingress's ALB hostname instead of resolving your domain through DNS, and skips TLS verification. That keeps the first apply of a new install green before you create the DNS record in [Step 5](#5-point-dns-at-the-alb). Once DNS is in place, you can remove the input so the smoke test also checks DNS and the certificate.

## Cost

Approximate monthly on-demand AWS cost in `us-east-1` for the default `quickstart` configuration (all built-in databases enabled; default pod requests total ~2.7 vCPU, ~4.8 GiB RAM, and 40 GiB gp3 EBS):

| Component | Default Quickstart Sizing | Estimated Monthly Cost (USD) |
|---|---|---|
| EKS control plane | 1 cluster (`$0.10/hr`) | ~$73 |
| Application Load Balancer | 1 internet-facing ALB + low LCU | ~$20–$25 |
| NAT Gateway | 1 NAT Gateway (`single_nat_gateway = true`) + data processing | ~$33+ |
| EKS Auto Mode compute + management fee | ~1–2 nodes (`m6i/m7i.large` class + ~12% Auto Mode fee) | ~$80–$150 |
| EBS `gp3` storage | 40 GiB (MongoDB 10 GiB + Redis 5 GiB + Weaviate 25 GiB) | ~$3.20 |
| AWS Secrets Manager | 1 secret | ~$0.40 |
| **Estimated total (trial)** | **Single NAT Gateway** | **~$210–$285 / month** |

> **Production high availability:** Set `single_nat_gateway = false` in `terraform.tfvars` to deploy one NAT Gateway per Availability Zone (+~$33/month for 2 AZs), and move stateful databases out of the cluster (see [Bring Your Own Databases](deploy-databases.md)).

## Choosing Versions

Jarvis Registry uses **lockstep versioning**:

- Helm chart version `X.Y.Z` (published to `oci://ghcr.io/ascending-llc/jarvis-chart/jarvis-registry`) sets `appVersion: ascX.Y.Z`, deploying `registry`, `registry-frontend`, `auth-server`, `workflow-worker`, and `skill-scan-worker` at tag `ascX.Y.Z`.
- Setting one value—`chart_version = "0.5.21"`—selects the entire release cleanly.
- To test a different container build without changing the chart version, set `image_tag = "asc0.5.22"` (or a commit SHA) to override `appVersion`.

## Teardown

1. If you used the built-in databases (`create_databases = true`), delete the database `StatefulSet`s and their PVCs first while the EKS cluster is still running. Kubernetes retains `StatefulSet` PVCs after `helm uninstall`, so deleting them upfront ensures the EBS CSI driver removes the underlying EBS volumes instead of leaving orphaned volumes behind. Delete the `StatefulSet`s first: a PVC isn't removed while a pod still mounts it, and `--cascade=foreground` waits until those pods are gone:

```bash
kubectl delete statefulset --all -n jarvis-registry --cascade=foreground --wait=true --timeout=300s
kubectl delete pvc --all -n jarvis-registry --wait=true --timeout=180s
```

2. Destroy the quickstart infrastructure from `deploy/examples/quickstart/`:

```bash
terraform destroy
```

3. Once teardown finishes, empty and delete the S3 state bucket created by `bootstrap-state` (or run `terraform destroy` in `deploy/examples/bootstrap-state/` after emptying the versioned bucket).

> The quickstart example sets `secret_recovery_window_in_days = 0`, which deletes the AWS Secrets Manager secret immediately so you can re-apply a trial with the same `name` right away. In production, leave the module default (`30` days) to protect against accidental deletion.

## Changing Secrets Later

After the initial install, **edit application secrets directly in AWS Secrets Manager** (Console, CLI, or your secret-rotation pipeline), in the secret named by `terraform output -raw secret_name` (`<name>/registry-env` unless `existing-cluster` overrides `secret_name`). No `terraform apply` is needed: `app_secrets` and `TF_VAR_APP_SECRETS` are not read after the first apply. Do **not** increment `secret_string_wo_version` in Terraform—doing so regenerates all ephemeral keys (`SECRET_KEY`, `CREDS_KEY`, JWT keys, database passwords) and overwrites the entire secret.

External Secrets Operator polls AWS Secrets Manager on `registry.env.refreshInterval` (default `1h`), and the bundled **Reloader** automatically performs a rolling restart of Registry workloads whenever `registry-env` changes. To sync immediately:

```bash
kubectl -n <namespace> annotate externalsecret registry-env force-sync=$(date +%s) --overwrite
```

**If the first apply ran without `app_secrets`:** the plan succeeds (Terraform cannot tell a first apply from a later one), but the backend and auth-server pods crash-loop on startup validation because the identity-provider keys are missing, and the apply times out after `helm_timeout_seconds` (default `1200`). To recover, add the identity-provider keys from [Step 3](#3-supply-identity-provider-settings) to that secret (`terraform output -raw secret_name`) and force a sync as above, then re-run the apply.
