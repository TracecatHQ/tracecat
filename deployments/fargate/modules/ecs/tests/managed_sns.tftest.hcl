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
override_resource {
  target = aws_iam_policy.s3_blob_access
  values = { arn = "arn:aws:iam::123456789012:policy/TracecatS3BlobAccessPolicy" }
}
override_resource {
  target = aws_iam_policy.redis_iam_access
  values = { arn = "arn:aws:iam::123456789012:policy/TracecatRedisIAMAccessPolicy" }
}

run "managed_sns_disabled_adds_no_resources_or_env" {
  command = apply

  plan_options {
    target = [
      aws_iam_policy.managed_sns_access,
      aws_iam_role.api_managed_sns_task,
      aws_iam_role_policy.api_managed_sns_task_db_access,
      aws_iam_role_policy_attachment.api_managed_sns_task_baseline,
      aws_iam_role_policy_attachment.api_managed_sns_task_managed_sns,
      aws_ecs_task_definition.api_task_definition,
      aws_ecs_task_definition.background_worker_task_definition,
      aws_ecs_task_definition.mcp_task_definition,
    ]
  }

  variables {
    enable_mcp = true
  }

  assert {
    condition = (
      length(aws_iam_policy.managed_sns_access) == 0 &&
      length(aws_iam_role.api_managed_sns_task) == 0 &&
      length(aws_iam_role_policy.api_managed_sns_task_db_access) == 0 &&
      length(aws_iam_role_policy_attachment.api_managed_sns_task_baseline) == 0 &&
      length(aws_iam_role_policy_attachment.api_managed_sns_task_managed_sns) == 0
    )
    error_message = "Managed SNS IAM resources must not be created when managed_sns_enabled is false."
  }

  assert {
    condition = (
      !anytrue([for e in local.api_env : startswith(e.name, "TRACECAT__MANAGED_SNS_")]) &&
      !anytrue([for e in local.background_worker_env : startswith(e.name, "TRACECAT__MANAGED_SNS_")]) &&
      !anytrue([for e in local.mcp_env : startswith(e.name, "TRACECAT__MANAGED_SNS_")]) &&
      !anytrue([for e in jsondecode(aws_ecs_task_definition.api_task_definition.container_definitions)[0].environment : startswith(e.name, "TRACECAT__MANAGED_SNS_")]) &&
      !anytrue([for e in jsondecode(aws_ecs_task_definition.background_worker_task_definition.container_definitions)[0].environment : startswith(e.name, "TRACECAT__MANAGED_SNS_")]) &&
      !anytrue([for e in jsondecode(aws_ecs_task_definition.mcp_task_definition[0].container_definitions)[0].environment : startswith(e.name, "TRACECAT__MANAGED_SNS_")])
    )
    error_message = "Managed SNS env vars must be absent from api, background-worker, and mcp task definitions when managed_sns_enabled is false."
  }

  assert {
    condition = (
      aws_ecs_task_definition.api_task_definition.task_role_arn == aws_iam_role.api_worker_task.arn &&
      aws_ecs_task_definition.background_worker_task_definition.task_role_arn == aws_iam_role.api_worker_task.arn
    )
    error_message = "api and background-worker must keep api_worker_task when managed_sns_enabled is false."
  }
}

run "managed_sns_enabled_iam_policy_and_subscribe_conditions" {
  command = plan

  plan_options {
    target = [
      aws_iam_policy.managed_sns_access,
      aws_iam_role.api_managed_sns_task,
      aws_iam_role_policy_attachment.api_managed_sns_task_managed_sns,
    ]
  }

  variables {
    managed_sns_enabled         = true
    managed_sns_allowed_regions = ["us-east-1", "EU-WEST-1", "us-east-1"]
    managed_sns_topic_prefix    = "custom-ingest-"
  }

  assert {
    condition = (
      length(aws_iam_policy.managed_sns_access) == 1 &&
      length(aws_iam_role.api_managed_sns_task) == 1 &&
      length(aws_iam_role_policy_attachment.api_managed_sns_task_managed_sns) == 1
    )
    error_message = "Managed SNS IAM policy, dedicated role, and attachment must exist when enabled."
  }

  assert {
    condition = alltrue([
      for stmt in jsondecode(aws_iam_policy.managed_sns_access[0].policy).Statement :
      stmt.Effect == "Allow" &&
      stmt.Resource == ["arn:aws:sns:*:123456789012:custom-ingest-*"]
    ])
    error_message = "Every managed SNS IAM statement must target only the account and configured topic prefix."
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
    error_message = "Managed SNS IAM policy must grant only the nine required SNS actions."
  }

  assert {
    condition = anytrue([
      for stmt in jsondecode(aws_iam_policy.managed_sns_access[0].policy).Statement :
      stmt.Action == ["sns:Subscribe"] &&
      try(stmt.Condition.StringEquals["sns:Protocol"], "") == "https" &&
      try(stmt.Condition.StringLike["sns:Endpoint"], "") == "https://app.example.com/api/ingest/sns/*"
    ])
    error_message = "sns:Subscribe must restrict sns:Protocol to https and sns:Endpoint to the ingest URL."
  }
}

run "managed_sns_role_isolation_and_baseline_parity" {
  command = apply

  plan_options {
    target = [
      aws_iam_role_policy.api_worker_task_db_access,
      aws_iam_role_policy_attachment.api_worker_task_s3,
      aws_iam_role_policy_attachment.api_worker_task_redis,
      aws_iam_role_policy_attachment.api_worker_task_temporal_payload_encryption_keyring,
      aws_iam_role_policy.api_managed_sns_task_db_access,
      aws_iam_role_policy_attachment.api_managed_sns_task_baseline,
      aws_iam_role_policy_attachment.api_managed_sns_task_managed_sns,
      aws_ecs_task_definition.api_task_definition,
      aws_ecs_task_definition.background_worker_task_definition,
      aws_ecs_task_definition.worker_task_definition,
      aws_ecs_task_definition.agent_worker_task_definition,
      aws_ecs_task_definition.mcp_task_definition,
      aws_ecs_task_definition.executor_task_definition,
    ]
  }

  variables {
    enable_mcp                              = true
    managed_sns_enabled                     = true
    managed_sns_allowed_regions             = ["us-east-1", "EU-WEST-1", "us-east-1"]
    managed_sns_topic_prefix                = "custom-ingest-"
    temporal_payload_encryption_keyring_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:example-keyring"
  }

  override_resource {
    target = aws_iam_role.api_managed_sns_task[0]
    values = { arn = "arn:aws:iam::123456789012:role/TracecatAPIManagedSNSTaskRole" }
  }
  override_resource {
    target = aws_iam_policy.temporal_payload_encryption_keyring_access[0]
    values = { arn = "arn:aws:iam::123456789012:policy/TracecatTemporalPayloadEncryptionKeyringPolicy" }
  }
  override_resource {
    target = aws_iam_policy.managed_sns_access[0]
    values = { arn = "arn:aws:iam::123456789012:policy/TracecatManagedSNSAccessPolicy" }
  }

  assert {
    condition = (
      aws_iam_role_policy.api_managed_sns_task_db_access[0].policy == aws_iam_role_policy.api_worker_task_db_access.policy &&
      toset([for a in aws_iam_role_policy_attachment.api_managed_sns_task_baseline : a.policy_arn]) == toset(concat(
        [
          aws_iam_role_policy_attachment.api_worker_task_s3.policy_arn,
          aws_iam_role_policy_attachment.api_worker_task_redis.policy_arn,
        ],
        aws_iam_role_policy_attachment.api_worker_task_temporal_payload_encryption_keyring[*].policy_arn,
      ))
    )
    error_message = "api_managed_sns_task must carry the exact same baseline DB policy and managed policy attachments as api_worker_task."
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

  assert {
    condition = (
      { for e in local.api_env : e.name => e.value }["TRACECAT__MANAGED_SNS_ENABLED"] == "true" &&
      { for e in local.api_env : e.name => e.value }["TRACECAT__MANAGED_SNS_ALLOWED_REGIONS"] == "us-east-1,eu-west-1" &&
      { for e in local.api_env : e.name => e.value }["TRACECAT__MANAGED_SNS_TOPIC_PREFIX"] == "custom-ingest-" &&
      { for e in local.background_worker_env : e.name => e.value }["TRACECAT__MANAGED_SNS_ENABLED"] == "true" &&
      { for e in local.mcp_env : e.name => e.value }["TRACECAT__MANAGED_SNS_ENABLED"] == "true" &&
      !contains([for e in local.executor_env : e.name], "TRACECAT__MANAGED_SNS_ENABLED")
    )
    error_message = "Managed SNS env vars must reach api, background-worker, and mcp when enabled, and never executor."
  }
}
