# Mock cloud providers only; random and tls run locally with no AWS credentials,
# which also exercises ephemeral secret generation (Terraform mock_provider does not
# support ephemeral resources).
mock_provider "aws" {
  mock_data "aws_region" {
    defaults = {
      region = "us-east-1"
    }
  }

  mock_data "aws_eks_cluster" {
    defaults = {
      name = "test-cluster"
      identity = [
        {
          oidc = [
            {
              issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE000000000000000000000000"
            },
          ]
        },
      ]
      vpc_config = [
        {
          vpc_id = "vpc-0123456789abcdef0"
        },
      ]
    }
  }

  mock_data "aws_iam_openid_connect_provider" {
    defaults = {
      arn = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE000000000000000000000000"
      url = "https://oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE000000000000000000000000"
    }
  }

  mock_data "aws_vpc" {
    defaults = {
      id         = "vpc-0123456789abcdef0"
      cidr_block = "10.0.0.0/16"
      cidr_block_associations = [
        {
          association_id = "vpc-cidr-assoc-1"
          cidr_block     = "10.0.0.0/16"
          state          = "associated"
        },
        {
          association_id = "vpc-cidr-assoc-2"
          cidr_block     = "100.64.0.0/16"
          state          = "associated"
        },
      ]
    }
  }
}

mock_provider "helm" {}

# Make the computed role ARN known during plan so yamlencode(local.generated_values)
# in helm_release.registry.values[0] can be decoded and asserted under command = plan.
override_resource {
  target          = aws_iam_role.registry
  override_during = plan
  values = {
    arn  = "arn:aws:iam::123456789012:role/jarvis-test-role"
    name = "jarvis-test-role"
  }
}

variables {
  name         = "jarvis-test"
  cluster_name = "test-cluster"
}

run "seed_secret_disabled_creates_no_seed_version" {
  command = plan

  variables {
    seed_secret = false
  }

  assert {
    condition     = length(aws_secretsmanager_secret_version.seed) == 0
    error_message = "Expected zero aws_secretsmanager_secret_version.seed instances when seed_secret is false."
  }

  assert {
    condition     = !contains(keys(yamldecode(helm_release.registry.values[0]).registry), "extraEnv")
    error_message = "Adopted environments (seed_secret = false) must not render registry.extraEnv."
  }
}

# A later run after the GitHub secret is deleted: the write-once seed ignores app_secrets.
run "seed_secret_with_empty_app_secrets_plans" {
  command = plan

  variables {
    seed_secret = true
    app_secrets = {}
  }

  assert {
    condition     = length(aws_secretsmanager_secret_version.seed) == 1
    error_message = "Expected one aws_secretsmanager_secret_version.seed instance when seed_secret is true, even with empty app_secrets."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.extraEnv.AUTH_SERVER_URL == "http://auth-server:8888"
    error_message = "Expected registry.extraEnv to still render when seed_secret is true and app_secrets is empty."
  }
}

run "seed_secret_non_empty_app_secrets_requires_auth_provider" {
  command = plan

  variables {
    seed_secret = true
    app_secrets = {
      ENTRA_CLIENT_ID = "x"
    }
  }

  expect_failures = [
    var.app_secrets,
  ]
}

run "seed_secret_entra_requires_credentials_and_groups" {
  command = plan

  variables {
    seed_secret = true
    app_secrets = {
      AUTH_PROVIDER = "entra"
    }
  }

  expect_failures = [
    var.app_secrets,
  ]
}

run "seed_secret_google_requires_google_enabled" {
  command = plan

  variables {
    seed_secret = true
    app_secrets = {
      AUTH_PROVIDER        = "google"
      ENTRA_ENABLED        = "false"
      GOOGLE_CLIENT_ID     = "client.apps.googleusercontent.com"
      GOOGLE_CLIENT_SECRET = "google-secret"
    }
  }

  expect_failures = [
    var.app_secrets,
  ]
}

run "seed_secret_google_with_entra_left_enabled_requires_entra_keys" {
  command = plan

  variables {
    seed_secret = true
    app_secrets = {
      AUTH_PROVIDER        = "google"
      GOOGLE_ENABLED       = "true"
      GOOGLE_CLIENT_ID     = "client.apps.googleusercontent.com"
      GOOGLE_CLIENT_SECRET = "google-secret"
    }
  }

  expect_failures = [
    var.app_secrets,
  ]
}

run "seed_secret_google_only_without_domain_sets_in_cluster_env" {
  command = plan

  variables {
    seed_secret = true
    app_secrets = {
      AUTH_PROVIDER        = "google"
      ENTRA_ENABLED        = "false"
      GOOGLE_ENABLED       = "true"
      GOOGLE_CLIENT_ID     = "client.apps.googleusercontent.com"
      GOOGLE_CLIENT_SECRET = "google-secret"
    }
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.extraEnv.AUTH_SERVER_URL == "http://auth-server:8888" && yamldecode(helm_release.registry.values[0]).registry.extraEnv.AUTH_SERVER_API_PREFIX == "/auth" && yamldecode(helm_release.registry.values[0]).registry.extraEnv.AWS_REGION == "us-east-1"
    error_message = "Fresh installs without a domain must still set the in-cluster auth-server URL, API prefix and AWS region."
  }

  assert {
    condition     = !contains(keys(yamldecode(helm_release.registry.values[0]).registry.extraEnv), "REGISTRY_URL") && !contains(keys(yamldecode(helm_release.registry.values[0]).registry.extraEnv), "AUTH_SERVER_EXTERNAL_URL")
    error_message = "Public-host settings must only be rendered when domain is set."
  }
}

run "create_databases_false_disables_all_three_databases" {
  command = plan

  variables {
    seed_secret      = false
    create_databases = false
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.mongodb.enabled == false
    error_message = "Expected registry.mongodb.enabled to be false."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.redis.enabled == false
    error_message = "Expected registry.redis.enabled to be false."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.weaviate.enabled == false
    error_message = "Expected registry.weaviate.enabled to be false."
  }
}

run "agentcore_disabled_creates_no_agentcore_resources" {
  command = plan

  variables {
    seed_secret                  = false
    agentcore_federation_enabled = false
  }

  assert {
    condition     = length(aws_iam_role.agentcore) == 0
    error_message = "Expected zero aws_iam_role.agentcore instances."
  }

  assert {
    condition     = length(aws_iam_policy.agentcore) == 0
    error_message = "Expected zero aws_iam_policy.agentcore instances."
  }

  assert {
    condition     = length(aws_iam_role_policy_attachment.agentcore) == 0
    error_message = "Expected zero aws_iam_role_policy_attachment.agentcore instances."
  }

  assert {
    condition     = length(aws_iam_role_policy.registry_assume_agentcore) == 0
    error_message = "Expected zero aws_iam_role_policy.registry_assume_agentcore instances."
  }
}

run "domain_without_certificate_arn_fails_validation" {
  command = plan

  variables {
    seed_secret     = false
    domain          = "registry.example.com"
    certificate_arn = ""
  }

  expect_failures = [
    var.certificate_arn,
  ]
}

run "domain_without_alb_group_sets_certificate_and_no_group_name" {
  command = plan

  variables {
    seed_secret     = true
    domain          = "registry.example.com"
    certificate_arn = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    app_secrets = {
      AUTH_PROVIDER                              = "entra"
      ENTRA_TENANT_ID                            = "00000000-0000-0000-0000-000000000000"
      ENTRA_CLIENT_ID                            = "00000000-0000-0000-0000-000000000001"
      ENTRA_CLIENT_SECRET                        = "SENTINEL_EPHEMERAL_SECRET_CHECK"
      JARVIS_REGISTRY_ADMIN_GROUP_OBJECT_ID      = "00000000-0000-0000-0000-00000000000a"
      JARVIS_REGISTRY_POWER_USER_GROUP_OBJECT_ID = "00000000-0000-0000-0000-00000000000b"
      JARVIS_REGISTRY_USER_GROUP_OBJECT_ID       = "00000000-0000-0000-0000-00000000000c"
      JARVIS_REGISTRY_READ_ONLY_GROUP_OBJECT_ID  = "00000000-0000-0000-0000-00000000000d"
    }
  }

  assert {
    condition     = length(aws_secretsmanager_secret_version.seed) == 1 && aws_secretsmanager_secret_version.seed[0].secret_string == null && aws_secretsmanager_secret_version.seed[0].secret_string_wo_version == 1
    error_message = "Expected aws_secretsmanager_secret_version.seed[0] using write-only secret_string_wo (secret_string must remain null)."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/certificate-arn"] == "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    error_message = "Expected certificate-arn annotation on standalone Ingress."
  }

  assert {
    condition     = !contains(keys(yamldecode(helm_release.registry.values[0]).registry.ingress.annotations), "alb.ingress.kubernetes.io/group.name")
    error_message = "Expected no group.name annotation when alb_group_name is empty."
  }

  assert {
    condition     = !contains(keys(yamldecode(helm_release.registry.values[0]).registry.ingress.annotations), "alb.ingress.kubernetes.io/listener-attributes.HTTPS-443")
    error_message = "Standalone Ingress must omit HTTPS listener attributes by default."
  }

  assert {
    condition     = local.seeded_weaviate_settings.ENABLE_MODULES == "text2vec-aws"
    error_message = "Seeded secret must enable Weaviate's text2vec-aws module (Registry's default vectorizer)."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.extraEnv.AUTH_SERVER_API_PREFIX == "/auth"
    error_message = "Expected AUTH_SERVER_API_PREFIX=/auth in extraEnv on new installs."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.extraEnv.REGISTRY_URL == "https://registry.example.com/gateway"
    error_message = "Expected REGISTRY_URL in extraEnv on new installs."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.extraEnv.REGISTRY_CLIENT_URL == "https://registry.example.com/gateway"
    error_message = "Expected REGISTRY_CLIENT_URL to match REGISTRY_URL path in extraEnv."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.extraEnv.NGINX_BASE_PATH == "/gateway"
    error_message = "Expected NGINX_BASE_PATH=/gateway in extraEnv."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.authServer.forwardedAllowIps == "10.0.0.0/16,100.64.0.0/16"
    error_message = "Expected plain comma-joined VPC CIDRs in forwardedAllowIps."
  }
}

run "domain_with_alb_group_sets_group_name_and_certificate" {
  command = plan

  variables {
    seed_secret     = false
    domain          = "registry.example.com"
    certificate_arn = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    alb_group_name  = "shared-group"
    alb_group_order = 20
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/group.name"] == "shared-group"
    error_message = "Expected group.name annotation when alb_group_name is set."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/group.order"] == "20"
    error_message = "Expected group.order annotation matching alb_group_order."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/certificate-arn"] == "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    error_message = "Expected certificate-arn annotation when alb_join_existing is false."
  }
}

run "alb_join_existing_emits_only_per_ingress_annotations" {
  command = plan

  variables {
    seed_secret       = false
    domain            = "jarvis.example.com"
    alb_group_name    = "group"
    alb_group_order   = 10
    alb_join_existing = true
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/group.name"] == "group"
    error_message = "Expected group.name annotation in alb_join_existing mode."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/group.order"] == "10"
    error_message = "Expected group.order annotation in alb_join_existing mode."
  }

  assert {
    condition     = jsondecode(yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/listen-ports"]) == [{ HTTPS = 443 }]
    error_message = "Expected listen-ports HTTPS:443 in alb_join_existing mode; without it the controller attaches the rules to HTTP:80 only."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/target-type"] == "ip"
    error_message = "Expected target-type annotation in alb_join_existing mode."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/healthcheck-path"] == "/health"
    error_message = "Expected healthcheck-path annotation in alb_join_existing mode."
  }

  assert {
    condition = alltrue([
      for forbidden in [
        "alb.ingress.kubernetes.io/scheme",
        "alb.ingress.kubernetes.io/subnets",
        "alb.ingress.kubernetes.io/ssl-redirect",
        "alb.ingress.kubernetes.io/certificate-arn",
        "alb.ingress.kubernetes.io/listener-attributes.HTTPS-443",
      ] : !contains(keys(yamldecode(helm_release.registry.values[0]).registry.ingress.annotations), forbidden)
    ])
    error_message = "Joined Ingress must leave ALB and HTTPS listener settings to the primary Ingress."
  }
}

run "standalone_hsts_applies_only_to_https" {
  command = plan

  variables {
    seed_secret       = false
    domain            = "registry.example.com"
    certificate_arn   = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    hsts_header_value = "max-age=300"
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/listener-attributes.HTTPS-443"] == "routing.http.response.strict_transport_security.header_value=max-age=300"
    error_message = "Expected the exact HSTS value on the standalone HTTPS listener."
  }

  assert {
    condition = (
      !contains(keys(yamldecode(helm_release.registry.values[0]).registry.ingress.annotations), "alb.ingress.kubernetes.io/listener-attributes.HTTP-80") &&
      yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/ssl-redirect"] == "443"
    )
    error_message = "HTTP must still redirect to HTTPS without setting listener attributes."
  }
}

run "standalone_hsts_preserves_explicit_include_subdomains" {
  command = plan

  variables {
    seed_secret       = false
    domain            = "registry.example.com"
    certificate_arn   = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    hsts_header_value = "max-age=31536000; includeSubDomains"
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/listener-attributes.HTTPS-443"] == "routing.http.response.strict_transport_security.header_value=max-age=31536000; includeSubDomains"
    error_message = "The HTTPS listener must preserve the exact HSTS directives supplied by the caller."
  }
}

run "alb_group_owner_can_clear_hsts" {
  command = plan

  variables {
    seed_secret       = false
    domain            = "registry.example.com"
    certificate_arn   = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    alb_group_name    = "group"
    hsts_header_value = "max-age=0"
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.ingress.annotations["alb.ingress.kubernetes.io/listener-attributes.HTTPS-443"] == "routing.http.response.strict_transport_security.header_value=max-age=0"
    error_message = "The group owner must be able to send max-age=0 to clear HSTS."
  }
}

run "hsts_on_joined_alb_fails_validation" {
  command = plan

  variables {
    seed_secret       = false
    domain            = "jarvis.example.com"
    alb_group_name    = "group"
    alb_join_existing = true
    hsts_header_value = "max-age=300"
  }

  expect_failures = [var.hsts_header_value]
}

run "hsts_without_domain_fails_validation" {
  command = plan

  variables {
    seed_secret       = false
    domain            = ""
    hsts_header_value = "max-age=300"
  }

  expect_failures = [var.hsts_header_value]
}

run "hsts_without_leading_max_age_fails_validation" {
  command = plan

  variables {
    seed_secret       = false
    domain            = "registry.example.com"
    certificate_arn   = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    hsts_header_value = "includeSubDomains; max-age=300"
  }

  expect_failures = [var.hsts_header_value]
}

run "hsts_with_non_numeric_max_age_fails_validation" {
  command = plan

  variables {
    seed_secret       = false
    domain            = "registry.example.com"
    certificate_arn   = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    hsts_header_value = "max-age=abc"
  }

  expect_failures = [var.hsts_header_value]
}

run "hsts_with_comma_fails_validation" {
  command = plan

  variables {
    seed_secret       = false
    domain            = "registry.example.com"
    certificate_arn   = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    hsts_header_value = "max-age=300,other=value"
  }

  expect_failures = [var.hsts_header_value]
}

run "hsts_with_duplicate_max_age_fails_validation" {
  command = plan

  variables {
    seed_secret       = false
    domain            = "registry.example.com"
    certificate_arn   = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    hsts_header_value = "max-age=300; max-age=100"
  }

  expect_failures = [var.hsts_header_value]
}

run "hsts_with_newline_fails_validation" {
  command = plan

  variables {
    seed_secret       = false
    domain            = "registry.example.com"
    certificate_arn   = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    hsts_header_value = "max-age=123\nabc"
  }

  expect_failures = [var.hsts_header_value]
}

run "hsts_with_invalid_max_age_suffix_fails_validation" {
  command = plan

  variables {
    seed_secret       = false
    domain            = "registry.example.com"
    certificate_arn   = "arn:aws:acm:us-east-1:123456789012:certificate/11111111-1111-1111-1111-111111111111"
    hsts_header_value = "max-age=300s"
  }

  expect_failures = [var.hsts_header_value]
}

run "irsa_trust_condition_and_helm_defaults" {
  command = plan

  variables {
    seed_secret = false
    chart_path  = "../../../helm/jarvis-registry"
  }

  assert {
    condition     = jsondecode(aws_iam_role.registry.assume_role_policy).Statement[0].Condition.StringLike["oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE000000000000000000000000:sub"] == "system:serviceaccount:*:registry-service-account"
    error_message = "IRSA trust sub condition must equal system:serviceaccount:*:registry-service-account."
  }

  assert {
    condition     = jsondecode(aws_iam_role.registry.assume_role_policy).Statement[0].Condition.StringLike["oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE000000000000000000000000:aud"] == "sts.amazonaws.com"
    error_message = "IRSA trust aud condition must equal sts.amazonaws.com."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.serviceAccount.name == "registry-service-account"
    error_message = "Helm serviceAccount.name must align with IRSA trust condition."
  }

  assert {
    condition     = helm_release.registry.name == "jarvis-registry" && helm_release.registry.chart == "../../../helm/jarvis-registry" && helm_release.registry.wait == true && helm_release.registry.atomic == false && helm_release.registry.timeout == 1200
    error_message = "Expected fixed release name jarvis-registry with local chart_path, wait=true, atomic=false, timeout=1200."
  }
}

run "agentcore_and_monitoring_enabled_parity" {
  command = plan

  variables {
    seed_secret                  = false
    agentcore_federation_enabled = true
    monitoring_enabled           = true
  }

  assert {
    condition     = length(aws_iam_role.agentcore) == 1 && length(aws_iam_policy.agentcore) == 1 && length(aws_iam_role_policy_attachment.agentcore) == 1 && length(aws_iam_role_policy.registry_assume_agentcore) == 1
    error_message = "Expected all four AgentCore IAM resources when agentcore_federation_enabled is true."
  }

  assert {
    condition     = length(jsondecode(aws_iam_policy.agentcore[0].policy).Statement[0].Action) == 5 && contains(jsondecode(aws_iam_policy.agentcore[0].policy).Statement[0].Action, "bedrock-agentcore:InvokeAgentRuntime")
    error_message = "AgentCore policy must match the five least-privilege bedrock-agentcore actions."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.monitoring.externalSecrets.serviceAccount.annotations["eks.amazonaws.com/role-arn"] == "arn:aws:iam::123456789012:role/jarvis-test-role"
    error_message = "monitoring_enabled must wire monitoring externalSecrets SA role-arn annotation."
  }

  assert {
    condition     = yamldecode(helm_release.registry.values[0]).registry.monitoring.externalSecrets.serviceAccount.name == "registry-service-account"
    error_message = "monitoring externalSecrets SA must be named service_account_name so the IRSA trust condition covers it."
  }
}
