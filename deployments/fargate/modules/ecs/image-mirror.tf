# Copies an app image and a UI image from a private ECR registry into this account's ECR.
locals {
  image_mirror_enabled = var.image_mirror != null
  # Image role => repository path in the source registry.
  image_mirror_source_repositories = local.image_mirror_enabled ? {
    app = var.image_mirror.source_images.app
    ui  = var.image_mirror.source_images.ui
  } : {}
  image_mirror_repository_arns = [for repository in aws_ecr_repository.image_mirror : repository.arn]
  image_mirror_function_name   = "${var.name_prefix}-image-mirror"
  # Reading the tag from the result orders task definitions after the copy.
  image_mirror_tag = one([
    for invocation in aws_lambda_invocation.image_mirror : jsondecode(invocation.result).tag
  ])
}

resource "aws_ecr_repository" "image_mirror" {
  for_each = local.image_mirror_source_repositories
  # Keeps the source repository name so operators recognise the copy.
  name                 = "${var.name_prefix}/${basename(each.value)}"
  image_tag_mutability = "IMMUTABLE"
  # Disabling the feature must be able to delete repositories that hold images.
  force_delete = true

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }
}

resource "aws_iam_role" "image_mirror" {
  count                = local.image_mirror_enabled ? 1 : 0
  permissions_boundary = var.iam_role_permissions_boundary
  name                 = "${var.iam_name_prefix}ImageMirrorRole"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "lambda.amazonaws.com" }
        Action    = "sts:AssumeRole"
      }
    ]
  })
}

resource "aws_iam_role_policy" "image_mirror" {
  count = local.image_mirror_enabled ? 1 : 0
  name  = "${var.iam_name_prefix}ImageMirrorPolicy"
  role  = aws_iam_role.image_mirror[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:BatchGetImage",
          "ecr:CompleteLayerUpload",
          "ecr:GetDownloadUrlForLayer",
          "ecr:InitiateLayerUpload",
          "ecr:PutImage",
          "ecr:UploadLayerPart",
        ]
        Resource = local.image_mirror_repository_arns
      },
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = [var.image_mirror.source_credentials_secret_arn]
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "image_mirror_vpc_access" {
  count      = local.image_mirror_enabled ? 1 : 0
  role       = aws_iam_role.image_mirror[0].name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

resource "aws_cloudwatch_log_group" "image_mirror" {
  count             = local.image_mirror_enabled ? 1 : 0
  name              = "/aws/lambda/${local.image_mirror_function_name}"
  retention_in_days = 30
}

# Reaches the source registry's ECR API and S3 layer URLs through the NAT gateways.
resource "aws_security_group" "image_mirror" {
  count       = local.image_mirror_enabled ? 1 : 0
  name_prefix = "image-mirror-"
  description = "Egress for the image mirror Lambda"
  vpc_id      = var.vpc_id

  lifecycle {
    create_before_destroy = true
  }

  egress {
    description = "HTTPS to ECR, S3, and Secrets Manager"
    protocol    = "tcp"
    from_port   = 443
    to_port     = 443
    cidr_blocks = ["0.0.0.0/0"]
  }
}

data "archive_file" "image_mirror" {
  count       = local.image_mirror_enabled ? 1 : 0
  type        = "zip"
  source_file = "${path.module}/image_mirror/handler.py"
  output_path = "${path.module}/image_mirror.zip"
}

resource "aws_lambda_function" "image_mirror" {
  count            = local.image_mirror_enabled ? 1 : 0
  function_name    = local.image_mirror_function_name
  description      = "Copies images from a private ECR registry into this account's ECR"
  role             = aws_iam_role.image_mirror[0].arn
  runtime          = "python3.12"
  handler          = "handler.handler"
  filename         = data.archive_file.image_mirror[0].output_path
  source_code_hash = data.archive_file.image_mirror[0].output_base64sha256
  # Lambda's maximum; a cold copy of both multi-arch images can take minutes.
  timeout = 900
  # CPU and network throughput scale with memory; peak use is a few 10 MiB parts.
  memory_size = 1024

  vpc_config {
    subnet_ids         = var.private_subnet_ids
    security_group_ids = [aws_security_group.image_mirror[0].id]
  }

  depends_on = [
    aws_iam_role_policy_attachment.image_mirror_vpc_access,
    aws_cloudwatch_log_group.image_mirror,
  ]
}

# A new input (version bump) replaces this resource, which re-invokes the copy.
resource "aws_lambda_invocation" "image_mirror" {
  count         = local.image_mirror_enabled ? 1 : 0
  function_name = aws_lambda_function.image_mirror[0].function_name
  input = jsonencode({
    version                       = var.image_mirror.version
    source_registry               = var.image_mirror.source_registry
    source_credentials_secret_arn = var.image_mirror.source_credentials_secret_arn
    images = [
      for role, source in local.image_mirror_source_repositories : {
        source      = source
        destination = aws_ecr_repository.image_mirror[role].name
      }
    ]
  })

  # Execution roles can pull before any task definition references the copy.
  depends_on = [
    aws_iam_role_policy.image_mirror,
    aws_iam_role_policy_attachment.mirrored_image_pull,
  ]
}

# Lets every execution role that runs a Tracecat image pull the mirrored repositories.
resource "aws_iam_policy" "mirrored_image_pull" {
  count       = local.image_mirror_enabled ? 1 : 0
  name        = "${var.iam_name_prefix}MirroredImagePullPolicy"
  description = "Pull the mirrored images from ECR"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:BatchGetImage",
          "ecr:GetDownloadUrlForLayer",
        ]
        Resource = local.image_mirror_repository_arns
      },
      {
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken"]
        Resource = "*"
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "mirrored_image_pull" {
  for_each = local.image_mirror_enabled ? merge(
    {
      api     = aws_iam_role.api_execution.name
      worker  = aws_iam_role.worker_execution.name
      ui      = aws_iam_role.ui_execution.name
      litellm = aws_iam_role.litellm_execution.name
    },
    var.enable_mcp ? { mcp = aws_iam_role.mcp_execution[0].name } : {},
  ) : {}
  role       = each.value
  policy_arn = aws_iam_policy.mirrored_image_pull[0].arn
}
