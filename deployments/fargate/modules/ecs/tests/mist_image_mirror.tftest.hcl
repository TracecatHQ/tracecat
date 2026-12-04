# GovCloud partition proves every constructed ARN follows data.aws_partition.
mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }
  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws-us-gov:iam::123456789012:role/mock"
    }
  }
  mock_resource "aws_iam_policy" {
    defaults = {
      arn = "arn:aws-us-gov:iam::123456789012:policy/mock"
    }
  }
  mock_data "aws_partition" {
    defaults = {
      partition = "aws-us-gov"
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
  aws_region                     = "us-gov-west-1"
  vpc_id                         = "vpc-0123456789abcdef0"
  public_subnet_ids              = ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"]
  public_subnet_cidrs            = ["10.0.1.0/24", "10.0.2.0/24"]
  private_subnet_ids             = ["subnet-0123456789abcdef2", "subnet-0123456789abcdef3"]
  private_route_table_ids        = ["rtb-0123456789abcdef0"]
  domain_name                    = "app.example.com"
  hosted_zone_id                 = "Z0123456789EXAMPLE"
  acm_certificate_arn            = "arn:aws-us-gov:acm:us-gov-west-1:123456789012:certificate/00000000-0000-0000-0000-000000000000"
  tracecat_db_encryption_key_arn = "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:example-db-key"
  tracecat_service_key_arn       = "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:example-service-key"
  tracecat_signing_secret_arn    = "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:example-signing-key"
  user_auth_secret_arn           = "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:example-auth-key"
}

run "disabled_adds_no_mist_image_mirror_resources" {
  command = plan

  plan_options {
    target = [
      aws_ecs_task_definition.api_task_definition,
      aws_ecs_task_definition.ui_task_definition,
      aws_vpc_endpoint.secretsmanager,
    ]
  }

  assert {
    condition = (
      length(aws_ecr_repository.mist_image_mirror) == 0 &&
      length(aws_lambda_function.mist_image_mirror) == 0 &&
      length(aws_lambda_invocation.mist_image_mirror) == 0 &&
      length(aws_iam_role.mist_image_mirror) == 0 &&
      length(aws_security_group.mist_image_mirror) == 0 &&
      length(aws_iam_policy.mist_mirrored_image_pull) == 0 &&
      length(aws_iam_role_policy_attachment.mist_mirrored_image_pull) == 0
    )
    error_message = "The mist image mirror must create nothing while disabled."
  }

  assert {
    condition = (
      local.tracecat_image == "ghcr.io/tracecathq/tracecat" &&
      local.tracecat_ui_image == "ghcr.io/tracecathq/tracecat-ui" &&
      local.tracecat_image_tag == var.tracecat_image_tag &&
      local.tracecat_migrations_image == "ghcr.io/tracecathq/tracecat"
    )
    error_message = "Images must stay on tracecat_image and tracecat_ui_image while disabled."
  }
}

run "enabled_mirrors_and_uses_mirrored_mist_images" {
  # Apply with mocks: the DB secret data source is read only at apply.
  command = apply

  variables {
    # Differs from the source "tracecat/" prefix so swapped names fail.
    name_prefix = "acme"
    mist = {
      version                       = "0.4.5"
      source_registry               = "000000000000.dkr.ecr.us-west-2.amazonaws.com"
      source_credentials_secret_arn = "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:mist-source-credentials"
    }
    enable_mcp = true
  }

  plan_options {
    target = [
      aws_ecs_task_definition.api_task_definition,
      aws_ecs_task_definition.ui_task_definition,
      aws_ecs_task_definition.executor_task_definition,
      aws_security_group.secretsmanager_vpc_endpoint,
    ]
  }

  override_resource {
    target = aws_lambda_invocation.mist_image_mirror
    # Differs from mist.version so task definitions must read the result.
    values = { result = "{\"tag\":\"0.4.5-mirrored\"}" }
  }
  override_resource {
    target = aws_db_instance.core_database
    values = {
      endpoint           = "core.example.com:5432"
      master_user_secret = [{ secret_arn = "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:rds-core", kms_key_id = "", secret_status = "active" }]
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
      aws_ecr_repository.mist_image_mirror["app"].name == "acme/mist-api" &&
      aws_ecr_repository.mist_image_mirror["ui"].name == "acme/mist-ui"
    )
    error_message = "Destination repositories must be <name_prefix>/mist-api and <name_prefix>/mist-ui."
  }

  assert {
    condition     = aws_lambda_function.mist_image_mirror[0].vpc_config[0].subnet_ids == toset(var.private_subnet_ids)
    error_message = "The mist image mirror Lambda must run in the private subnets."
  }

  assert {
    condition = (
      jsondecode(aws_lambda_invocation.mist_image_mirror[0].input).version == "0.4.5" &&
      jsondecode(aws_lambda_invocation.mist_image_mirror[0].input).source_registry == var.mist.source_registry &&
      jsondecode(aws_lambda_invocation.mist_image_mirror[0].input).images == [
        { source = "tracecat/mist-api", destination = "acme/mist-api" },
        { source = "tracecat/mist-ui", destination = "acme/mist-ui" },
      ]
    )
    error_message = "The invocation input must carry the version, registry, and source-to-destination repository pairs."
  }

  assert {
    condition = (
      jsondecode(aws_ecs_task_definition.executor_task_definition.container_definitions)[0].image == "${aws_ecr_repository.mist_image_mirror["app"].repository_url}:0.4.5-mirrored" &&
      jsondecode(aws_ecs_task_definition.ui_task_definition.container_definitions)[0].image == "${aws_ecr_repository.mist_image_mirror["ui"].repository_url}:0.4.5-mirrored" &&
      [for c in jsondecode(aws_ecs_task_definition.api_task_definition.container_definitions) : c.image] == [
        "${aws_ecr_repository.mist_image_mirror["app"].repository_url}:0.4.5-mirrored",
        "${aws_ecr_repository.mist_image_mirror["app"].repository_url}:0.4.5-mirrored",
      ]
    )
    error_message = "Task definitions, including migrations, must run the mirrored mist images at the tag the invocation returned."
  }

  assert {
    condition = (
      aws_iam_role_policy_attachment.mist_image_mirror_vpc_access[0].policy_arn == "arn:aws-us-gov:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole" &&
      [
        for statement in jsondecode(aws_iam_role_policy.mist_image_mirror[0].policy).Statement :
        statement.Resource if contains(statement.Action, "secretsmanager:GetSecretValue")
      ] == [[var.mist.source_credentials_secret_arn]]
    )
    error_message = "Managed policy ARNs must use the deployment partition and secret access must be scoped to one secret."
  }

  assert {
    condition = length([
      for statement in jsondecode(aws_iam_role_policy.mist_image_mirror[0].policy).Statement :
      statement if contains(statement.Action, "kms:Decrypt")
    ]) == 0
    error_message = "The mist image mirror role must get no kms:Decrypt grant without source_credentials_kms_key_arn."
  }

  assert {
    condition     = keys(aws_iam_role_policy_attachment.mist_mirrored_image_pull) == ["api", "litellm", "mcp", "ui", "worker"]
    error_message = "Every execution role that runs a Tracecat image must be able to pull the mirrored mist repositories."
  }

  assert {
    condition = contains(
      flatten([for rule in aws_security_group.secretsmanager_vpc_endpoint.ingress : rule.security_groups]),
      aws_security_group.mist_image_mirror[0].id,
    )
    error_message = "The mist image mirror Lambda must reach the Secrets Manager VPC endpoint."
  }
}

run "kms_key_grants_decrypt_on_that_key" {
  # Apply with mocks: the policy embeds repository ARNs known only after apply.
  command = apply

  variables {
    mist = {
      version                        = "0.4.5"
      source_registry                = "000000000000.dkr.ecr.us-west-2.amazonaws.com"
      source_credentials_secret_arn  = "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:mist-source-credentials"
      source_credentials_kms_key_arn = "arn:aws-us-gov:kms:us-gov-west-1:123456789012:key/00000000-0000-0000-0000-000000000000"
    }
  }

  plan_options {
    target = [aws_iam_role_policy.mist_image_mirror]
  }

  assert {
    condition = [
      for statement in jsondecode(aws_iam_role_policy.mist_image_mirror[0].policy).Statement :
      statement.Resource if contains(statement.Action, "kms:Decrypt")
    ] == [[var.mist.source_credentials_kms_key_arn]]
    error_message = "source_credentials_kms_key_arn must add one kms:Decrypt statement scoped to that key."
  }
}

run "rejects_invalid_source_credentials_kms_key_arn" {
  command = plan

  variables {
    mist = {
      version                        = "1.2.3"
      source_registry                = "000000000000.dkr.ecr.us-west-2.amazonaws.com"
      source_credentials_secret_arn  = "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:mist-source-credentials"
      source_credentials_kms_key_arn = "arn:aws-us-gov:kms:us-gov-west-1:123456789012:alias/aws/secretsmanager"
    }
  }

  expect_failures = [var.mist]
}

run "rejects_invalid_version" {
  command = plan

  variables {
    mist = {
      version                       = "1.2.3:latest"
      source_registry               = "000000000000.dkr.ecr.us-west-2.amazonaws.com"
      source_credentials_secret_arn = "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:mist-source-credentials"
    }
  }

  expect_failures = [var.mist]
}

run "rejects_invalid_source_registry" {
  command = plan

  variables {
    mist = {
      version                       = "1.2.3"
      source_registry               = "ghcr.io/tracecathq"
      source_credentials_secret_arn = "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:mist-source-credentials"
    }
  }

  expect_failures = [var.mist]
}

run "rejects_invalid_source_credentials_secret_arn" {
  command = plan

  variables {
    mist = {
      version                       = "1.2.3"
      source_registry               = "000000000000.dkr.ecr.us-west-2.amazonaws.com"
      source_credentials_secret_arn = "mist-source-credentials"
    }
  }

  expect_failures = [var.mist]
}
