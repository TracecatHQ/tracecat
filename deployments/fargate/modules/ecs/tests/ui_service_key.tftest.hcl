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

run "legacy_default_tag_retains_ui_service_key" {
  command = apply

  plan_options {
    target = [
      aws_ecs_task_definition.ui_task_definition,
      aws_iam_policy.ui_secrets_access,
      aws_iam_role_policy_attachment.ui_execution_secrets,
    ]
  }

  assert {
    condition     = local.ui_requires_legacy_service_key
    error_message = "Default 1.5.2 images still require TRACECAT__SERVICE_KEY on the UI."
  }

  assert {
    condition = (
      length(aws_iam_policy.ui_secrets_access) == 1 &&
      length(aws_iam_role_policy_attachment.ui_execution_secrets) == 1 &&
      [for s in jsondecode(aws_ecs_task_definition.ui_task_definition.container_definitions)[0].secrets : s.name] == ["TRACECAT__SERVICE_KEY"]
    )
    error_message = "Legacy 1.5.2 UI task must keep TRACECAT__SERVICE_KEY and its Secrets Manager IAM policy."
  }
}

run "newer_release_tag_omits_ui_service_key" {
  command = apply

  variables {
    tracecat_image_tag = "1.6.0"
  }

  plan_options {
    target = [
      aws_ecs_task_definition.ui_task_definition,
      aws_iam_policy.ui_secrets_access,
      aws_iam_role_policy_attachment.ui_execution_secrets,
    ]
  }

  assert {
    condition     = !local.ui_requires_legacy_service_key
    error_message = "Release 1.6.0 must not require the legacy UI service key."
  }

  assert {
    condition = (
      length(aws_iam_policy.ui_secrets_access) == 0 &&
      length(aws_iam_role_policy_attachment.ui_execution_secrets) == 0 &&
      !contains(keys(jsondecode(aws_ecs_task_definition.ui_task_definition.container_definitions)[0]), "secrets")
    )
    error_message = "Release 1.6.0 UI task must omit secrets and the Secrets Manager IAM policy."
  }
}

run "non_semver_tag_omits_ui_service_key" {
  command = plan

  variables {
    tracecat_image_tag = "latest"
  }

  plan_options {
    target = [
      aws_iam_policy.ui_secrets_access,
      aws_iam_role_policy_attachment.ui_execution_secrets,
    ]
  }

  assert {
    condition = (
      !local.ui_requires_legacy_service_key &&
      length(aws_iam_policy.ui_secrets_access) == 0 &&
      length(aws_iam_role_policy_attachment.ui_execution_secrets) == 0
    )
    error_message = "Non-semver tags such as latest must omit the legacy UI service key."
  }
}
