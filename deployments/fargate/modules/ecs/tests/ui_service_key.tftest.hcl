mock_provider "aws" {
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
  mock_resource "aws_iam_policy" {
    defaults = {
      arn = "arn:aws:iam::123456789012:policy/mock"
    }
  }
  mock_data "aws_partition" {
    defaults = {
      partition = "aws"
    }
  }
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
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

run "default_retains_legacy_ui_service_key" {
  command = apply

  plan_options {
    target = [
      aws_ecs_task_definition.ui_task_definition,
      aws_iam_policy.ui_secrets_access,
      aws_iam_role_policy_attachment.ui_execution_secrets,
    ]
  }

  assert {
    condition     = var.ui_legacy_service_key_enabled
    error_message = "ui_legacy_service_key_enabled must default to true while tracecat_image_tag defaults to 1.5.2."
  }

  assert {
    condition = (
      length(aws_iam_policy.ui_secrets_access) == 1 &&
      length(aws_iam_role_policy_attachment.ui_execution_secrets) == 1 &&
      [for s in jsondecode(aws_ecs_task_definition.ui_task_definition.container_definitions)[0].secrets : s.name] == ["TRACECAT__SERVICE_KEY"] &&
      length(jsondecode(aws_iam_policy.ui_secrets_access[0].policy).Statement) == 1 &&
      jsondecode(aws_iam_policy.ui_secrets_access[0].policy).Statement[0].Effect == "Allow" &&
      jsondecode(aws_iam_policy.ui_secrets_access[0].policy).Statement[0].Action == ["secretsmanager:GetSecretValue"] &&
      jsondecode(aws_iam_policy.ui_secrets_access[0].policy).Statement[0].Resource == [var.tracecat_service_key_arn]
    )
    error_message = "Default Fargate UI task must retain TRACECAT__SERVICE_KEY and a scoped Secrets Manager IAM policy."
  }
}

run "disabled_omits_ui_service_key_and_iam_grant" {
  command = apply

  variables {
    ui_legacy_service_key_enabled = false
  }

  plan_options {
    target = [
      aws_ecs_task_definition.ui_task_definition,
      aws_iam_policy.ui_secrets_access,
      aws_iam_role_policy_attachment.ui_execution_secrets,
    ]
  }

  assert {
    condition = (
      length(aws_iam_policy.ui_secrets_access) == 0 &&
      length(aws_iam_role_policy_attachment.ui_execution_secrets) == 0 &&
      !contains(keys(jsondecode(aws_ecs_task_definition.ui_task_definition.container_definitions)[0]), "secrets")
    )
    error_message = "Disabling ui_legacy_service_key_enabled must omit UI secrets and the Secrets Manager IAM policy."
  }
}
