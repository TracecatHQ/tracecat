mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
    }
  }
  mock_data "aws_partition" {
    defaults = {
      partition = "aws"
    }
  }
  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }
  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::123456789012:role/mock"
    }
  }
}
mock_provider "random" {}
mock_provider "archive" {}
mock_provider "time" {}

variables {
  aws_region                     = "us-east-1"
  vpc_id                         = "vpc-0123456789abcdef0"
  public_subnet_ids              = ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"]
  public_subnet_cidrs            = ["10.0.1.0/24", "10.0.2.0/24"]
  private_subnet_ids             = ["subnet-0123456789abcdef2", "subnet-0123456789abcdef3"]
  private_route_table_ids        = ["rtb-0123456789abcdef0"]
  domain_name                    = "app.example.com"
  hosted_zone_id                 = "Z0123456789EXAMPLE"
  acm_certificate_arn            = "arn:aws:acm:us-east-1:123456789012:certificate/00000000-0000-0000-0000-000000000000"
  tracecat_db_encryption_key_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:example-db-key"
  tracecat_service_key_arn       = "arn:aws:secretsmanager:us-east-1:123456789012:secret:example-service-key"
  tracecat_signing_secret_arn    = "arn:aws:secretsmanager:us-east-1:123456789012:secret:example-signing-key"
  user_auth_secret_arn           = "arn:aws:secretsmanager:us-east-1:123456789012:secret:example-auth-key"
}

run "managed_sns_disabled_by_default" {
  command = plan

  plan_options {
    target = [
      aws_iam_policy.managed_sns_access,
      aws_iam_role.api_managed_sns_task,
      aws_iam_role_policy_attachment.api_managed_sns_task_managed_sns,
    ]
  }

  assert {
    condition     = length(aws_iam_policy.managed_sns_access) == 0
    error_message = "Managed SNS IAM policy must not be created when managed_sns_enabled is false."
  }

  assert {
    condition     = length(aws_iam_role.api_managed_sns_task) == 0
    error_message = "Dedicated managed SNS task role must not be created when managed_sns_enabled is false."
  }

  assert {
    condition     = length(aws_iam_role_policy_attachment.api_managed_sns_task_managed_sns) == 0
    error_message = "Managed SNS IAM policy must not be attached when managed_sns_enabled is false."
  }
}

run "managed_sns_enabled_attaches_scoped_iam_policy" {
  command = plan

  plan_options {
    target = [
      aws_iam_policy.managed_sns_access,
      aws_iam_role.api_managed_sns_task,
      aws_iam_role_policy_attachment.api_managed_sns_task_managed_sns,
    ]
  }

  variables {
    managed_sns_enabled                   = true
    managed_sns_allowed_regions           = ["us-east-1", "EU-WEST-1", "us-east-1"]
    managed_sns_topic_prefix              = "custom-ingest-"
    managed_sns_max_sources_per_workspace = 40
  }

  assert {
    condition     = length(aws_iam_policy.managed_sns_access) == 1
    error_message = "Managed SNS IAM policy must be created when managed_sns_enabled is true."
  }

  assert {
    condition     = length(aws_iam_role.api_managed_sns_task) == 1
    error_message = "Dedicated managed SNS task role must be created when managed_sns_enabled is true."
  }

  assert {
    condition     = length(aws_iam_role_policy_attachment.api_managed_sns_task_managed_sns) == 1
    error_message = "Managed SNS IAM policy must be attached to api_managed_sns_task when enabled."
  }

  assert {
    condition = alltrue([
      for stmt in jsondecode(aws_iam_policy.managed_sns_access[0].policy).Statement :
      stmt.Effect == "Allow" &&
      stmt.Resource == ["arn:aws:sns:*:123456789012:custom-ingest-*"]
    ])
    error_message = "Every managed SNS IAM statement must be scoped strictly to the account and configured topic prefix, with no wildcard resource."
  }

  assert {
    condition = toset(flatten([
      for stmt in jsondecode(aws_iam_policy.managed_sns_access[0].policy).Statement : stmt.Action
      ])) == toset([
      "sns:ConfirmSubscription",
      "sns:CreateTopic",
      "sns:DeleteTopic",
      "sns:GetTopicAttributes",
      "sns:ListSubscriptionsByTopic",
      "sns:SetTopicAttributes",
      "sns:Subscribe",
      "sns:TagResource",
      "sns:Unsubscribe",
    ])
    error_message = "Managed SNS IAM policy must grant only the required topic lifecycle and HTTPS subscribe actions."
  }

  assert {
    condition = anytrue([
      for stmt in jsondecode(aws_iam_policy.managed_sns_access[0].policy).Statement :
      stmt.Action == ["sns:Subscribe"] &&
      try(stmt.Condition.StringEquals["sns:Protocol"], "") == "https" &&
      try(stmt.Condition.StringLike["sns:Endpoint"], "") == "https://app.example.com/api/ingest/sns/*"
    ])
    error_message = "sns:Subscribe must restrict sns:Protocol to https and sns:Endpoint to this deployment's /ingest/sns/* URL."
  }
}

run "managed_sns_endpoint_follows_public_api_url_override" {
  command = plan

  plan_options {
    target = [aws_iam_policy.managed_sns_access]
  }

  variables {
    managed_sns_enabled = true
    extra_environment = {
      TRACECAT__PUBLIC_API_URL = "https://events.example.com/api//"
    }
  }

  assert {
    condition = anytrue([
      for stmt in jsondecode(aws_iam_policy.managed_sns_access[0].policy).Statement :
      stmt.Action == ["sns:Subscribe"] &&
      try(stmt.Condition.StringLike["sns:Endpoint"], "") == "https://events.example.com/api/ingest/sns/*"
    ])
    error_message = "sns:Endpoint condition must derive from the effective TRACECAT__PUBLIC_API_URL override without duplicate slashes."
  }
}

run "reject_wildcard_public_api_url_override" {
  command = plan

  plan_options {
    target = [aws_iam_policy.managed_sns_access]
  }

  variables {
    managed_sns_enabled = true
    extra_environment = {
      TRACECAT__PUBLIC_API_URL = "https://*.example.com/api"
    }
  }

  expect_failures = [aws_iam_policy.managed_sns_access]
}

run "reject_non_https_public_api_url_override" {
  command = plan

  plan_options {
    target = [aws_iam_policy.managed_sns_access]
  }

  variables {
    managed_sns_enabled = true
    extra_environment = {
      TRACECAT__PUBLIC_API_URL = "http://events.example.com/api"
    }
  }

  expect_failures = [aws_iam_policy.managed_sns_access]
}

run "reject_whitespace_public_api_url_override" {
  command = plan

  plan_options {
    target = [aws_iam_policy.managed_sns_access]
  }

  variables {
    managed_sns_enabled = true
    extra_environment = {
      TRACECAT__PUBLIC_API_URL = " https://events.example.com/api "
    }
  }

  expect_failures = [aws_iam_policy.managed_sns_access]
}

run "reject_blank_public_api_url_override" {
  command = plan

  plan_options {
    target = [aws_iam_policy.managed_sns_access]
  }

  variables {
    managed_sns_enabled = true
    extra_environment = {
      TRACECAT__PUBLIC_API_URL = ""
    }
  }

  expect_failures = [aws_iam_policy.managed_sns_access]
}

run "reject_query_public_api_url_override" {
  command = plan

  plan_options {
    target = [aws_iam_policy.managed_sns_access]
  }

  variables {
    managed_sns_enabled = true
    extra_environment = {
      TRACECAT__PUBLIC_API_URL = "https://events.example.com/api?foo=1"
    }
  }

  expect_failures = [aws_iam_policy.managed_sns_access]
}

run "managed_sns_default_env_values_are_safe" {
  command = apply

  plan_options {
    target = [
      aws_ecs_task_definition.api_task_definition,
      aws_ecs_task_definition.background_worker_task_definition,
    ]
  }

  override_resource {
    target = aws_db_instance.core_database
    values = {
      endpoint           = "core.example.com:5432"
      master_user_secret = [{ secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds-core", kms_key_id = "", secret_status = "active" }]
    }
  }
  override_resource {
    target = aws_s3_bucket.attachments
    values = { bucket = "attachments" }
  }
  override_resource {
    target = aws_s3_bucket.registry
    values = { bucket = "registry" }
  }
  override_resource {
    target = aws_s3_bucket.skills
    values = { bucket = "skills" }
  }
  override_resource {
    target = aws_s3_bucket.workflow
    values = { bucket = "workflow" }
  }
  override_resource {
    target = aws_s3_bucket.agent
    values = { bucket = "agent" }
  }

  assert {
    condition = (
      { for e in local.api_env : e.name => e.value }["TRACECAT__MANAGED_SNS_ENABLED"] == "false" &&
      { for e in local.api_env : e.name => e.value }["TRACECAT__MANAGED_SNS_ALLOWED_REGIONS"] == "" &&
      { for e in local.api_env : e.name => e.value }["TRACECAT__MANAGED_SNS_TOPIC_PREFIX"] == "tracecat-ingest-" &&
      { for e in local.api_env : e.name => e.value }["TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE"] == "25"
    )
    error_message = "Managed SNS environment defaults must stay safe and disabled."
  }
}

run "managed_sns_env_and_role_isolation" {
  command = apply

  plan_options {
    target = [
      aws_ecs_task_definition.api_task_definition,
      aws_ecs_task_definition.background_worker_task_definition,
      aws_ecs_task_definition.worker_task_definition,
      aws_ecs_task_definition.agent_worker_task_definition,
      aws_ecs_task_definition.mcp_task_definition,
      aws_ecs_task_definition.executor_task_definition,
    ]
  }

  variables {
    enable_mcp                            = true
    managed_sns_enabled                   = true
    managed_sns_allowed_regions           = ["us-east-1", "EU-WEST-1", "us-east-1"]
    managed_sns_topic_prefix              = "custom-ingest-"
    managed_sns_max_sources_per_workspace = 40
  }

  override_resource {
    target = aws_iam_role.api_worker_task
    values = {
      arn = "arn:aws:iam::123456789012:role/TracecatAPIWorkerTaskRole"
    }
  }
  override_resource {
    target = aws_iam_role.api_managed_sns_task[0]
    values = {
      arn = "arn:aws:iam::123456789012:role/TracecatAPIManagedSNSTaskRole"
    }
  }
  override_resource {
    target = aws_db_instance.core_database
    values = {
      endpoint           = "core.example.com:5432"
      master_user_secret = [{ secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds-core", kms_key_id = "", secret_status = "active" }]
    }
  }
  override_resource {
    target = aws_s3_bucket.attachments
    values = { bucket = "attachments" }
  }
  override_resource {
    target = aws_s3_bucket.registry
    values = { bucket = "registry" }
  }
  override_resource {
    target = aws_s3_bucket.skills
    values = { bucket = "skills" }
  }
  override_resource {
    target = aws_s3_bucket.workflow
    values = { bucket = "workflow" }
  }
  override_resource {
    target = aws_s3_bucket.agent
    values = { bucket = "agent" }
  }

  assert {
    condition = (
      { for e in local.api_env : e.name => e.value }["TRACECAT__MANAGED_SNS_ENABLED"] == "true" &&
      { for e in local.api_env : e.name => e.value }["TRACECAT__MANAGED_SNS_ALLOWED_REGIONS"] == "us-east-1,eu-west-1" &&
      { for e in local.api_env : e.name => e.value }["TRACECAT__MANAGED_SNS_TOPIC_PREFIX"] == "custom-ingest-" &&
      { for e in local.api_env : e.name => e.value }["TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE"] == "40" &&
      { for e in local.background_worker_env : e.name => e.value }["TRACECAT__MANAGED_SNS_ENABLED"] == "true" &&
      { for e in local.mcp_env : e.name => e.value }["TRACECAT__MANAGED_SNS_ENABLED"] == "true" &&
      !contains([for e in local.executor_env : e.name], "TRACECAT__MANAGED_SNS_ENABLED")
    )
    error_message = "Managed SNS env vars must reach api, background-worker, and mcp (normalized), and not executor."
  }

  assert {
    condition = (
      aws_iam_role.api_managed_sns_task[0].arn != aws_iam_role.api_worker_task.arn &&
      aws_ecs_task_definition.api_task_definition.task_role_arn == aws_iam_role.api_managed_sns_task[0].arn &&
      aws_ecs_task_definition.background_worker_task_definition.task_role_arn == aws_iam_role.api_managed_sns_task[0].arn &&
      aws_ecs_task_definition.worker_task_definition.task_role_arn == aws_iam_role.api_worker_task.arn &&
      aws_ecs_task_definition.agent_worker_task_definition.task_role_arn == aws_iam_role.api_worker_task.arn
    )
    error_message = "Only api and background-worker may assume api_managed_sns_task; worker and agent-worker must remain on api_worker_task."
  }
}

run "reject_wildcard_topic_prefix" {
  command = plan

  plan_options {
    target = [aws_iam_policy.managed_sns_access]
  }

  variables {
    managed_sns_topic_prefix = "tracecat-*"
  }

  expect_failures = [var.managed_sns_topic_prefix]
}

run "reject_short_topic_prefix" {
  command = plan

  plan_options {
    target = [aws_iam_policy.managed_sns_access]
  }

  variables {
    managed_sns_topic_prefix = "a"
  }

  expect_failures = [var.managed_sns_topic_prefix]
}

run "reject_invalid_region" {
  command = plan

  plan_options {
    target = [aws_ecs_task_definition.api_task_definition]
  }

  variables {
    managed_sns_allowed_regions = ["us-east"]
  }

  expect_failures = [var.managed_sns_allowed_regions]
}

run "reject_non_positive_workspace_cap" {
  command = plan

  plan_options {
    target = [aws_ecs_task_definition.api_task_definition]
  }

  variables {
    managed_sns_max_sources_per_workspace = 0
  }

  expect_failures = [var.managed_sns_max_sources_per_workspace]
}
