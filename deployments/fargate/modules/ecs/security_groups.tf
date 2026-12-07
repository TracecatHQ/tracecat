resource "aws_security_group" "alb" {

  # Name prefix: https://github.com/hashicorp/terraform/issues/3341
  name_prefix = "alb-"
  description = "Allow inbound HTTP/HTTPS access to the ALB"
  vpc_id      = var.vpc_id

  lifecycle {
    create_before_destroy = true
  }

  ingress {
    protocol    = "tcp"
    from_port   = 443
    to_port     = 443
    cidr_blocks = var.allowed_inbound_cidr_blocks
  }

  ingress {
    protocol    = "tcp"
    from_port   = 80
    to_port     = 80
    cidr_blocks = var.allowed_inbound_cidr_blocks
  }

  egress {
    protocol    = "-1"
    from_port   = 0
    to_port     = 0
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "caddy" {
  name_prefix = "caddy-"
  description = "Allow inbound access from the ALB to port 80 (Caddy)"
  vpc_id      = var.vpc_id

  lifecycle {
    create_before_destroy = true
  }

  ingress {
    description     = "Allow inbound access from ALB to port 80 (Caddy)"
    protocol        = "tcp"
    from_port       = 80
    to_port         = 80
    security_groups = [aws_security_group.alb.id]
  }

  ingress {
    description = "Allow Caddy to forward traffic to API service"
    protocol    = "tcp"
    from_port   = 8000
    to_port     = 8000
    self        = true
  }

  ingress {
    description = "Allow Caddy to forward traffic to UI service"
    protocol    = "tcp"
    from_port   = 3000
    to_port     = 3000
    self        = true
  }

  ingress {
    description = "Allow Caddy to forward traffic to Temporal UI service"
    protocol    = "tcp"
    from_port   = 8080
    to_port     = 8080
    self        = true
  }

  ingress {
    description = "Allow Caddy to forward traffic to MCP service"
    protocol    = "tcp"
    from_port   = 8099
    to_port     = 8099
    self        = true
  }

  egress {
    protocol    = "-1"
    from_port   = 0
    to_port     = 0
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "core" {
  name_prefix = "core-"
  description = "Security group for core Tracecat services"
  vpc_id      = var.vpc_id

  lifecycle {
    create_before_destroy = true
  }

  ingress {
    description = "Allow internal traffic to the Tracecat API service on port 8000"
    from_port   = 8000
    to_port     = 8000
    protocol    = "tcp"
    self        = true
  }

  ingress {
    description = "Allow internal traffic to the Tracecat UI service on port 3000"
    from_port   = 3000
    to_port     = 3000
    protocol    = "tcp"
    self        = true
  }

  ingress {
    description = "Allow internal traffic to the Temporal server on port 7233"
    from_port   = 7233
    to_port     = 7233
    protocol    = "tcp"
    self        = true
  }

  ingress {
    description = "Allow internal traffic to the LiteLLM gateway on port 4000"
    from_port   = 4000
    to_port     = 4000
    protocol    = "tcp"
    self        = true
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

}

resource "aws_security_group" "core_db" {
  name_prefix = "core-db-"
  description = "Security group for Tracecat API to RDS communication"
  vpc_id      = var.vpc_id

  lifecycle {
    create_before_destroy = true
  }

  ingress {
    description     = "Allow inbound traffic to PostgreSQL database on port 5432"
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.core.id]
  }

  egress {
    from_port       = 0
    to_port         = 0
    protocol        = "-1"
    security_groups = [aws_security_group.core.id]
  }

}

resource "aws_security_group" "temporal" {
  name_prefix = "temporal-"
  description = "Security group for Temporal server"
  vpc_id      = var.vpc_id

  lifecycle {
    create_before_destroy = true
  }

  ingress {
    description = "Allow inbound traffic to Temporal server on port 7233"
    from_port   = 7233
    to_port     = 7233
    protocol    = "tcp"
    self        = true
  }

  ingress {
    description = "Allow inbound traffic for port forwarding to Temporal UI"
    from_port   = 8080
    to_port     = 8080
    protocol    = "tcp"
    self        = true
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "temporal_db" {
  name_prefix = "temporal-db-"
  description = "Security group for Temporal server to RDS communication"
  vpc_id      = var.vpc_id

  lifecycle {
    create_before_destroy = true
  }

  ingress {
    description     = "Allow inbound traffic to PostgreSQL database on port 5432"
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.temporal.id]
  }

  egress {
    from_port       = 0
    to_port         = 0
    protocol        = "-1"
    security_groups = [aws_security_group.temporal.id]
  }

}

resource "aws_security_group" "redis" {
  name_prefix = "redis-"
  description = "Security group for Redis cluster"
  vpc_id      = var.vpc_id

  lifecycle {
    create_before_destroy = true
  }

  ingress {
    description     = "Allow API and Executor services to connect to Redis"
    protocol        = "tcp"
    from_port       = 6379
    to_port         = 6379
    security_groups = [aws_security_group.core.id]
  }
}

# S3 VPC Endpoint (Gateway type for cost efficiency)
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = var.vpc_id
  service_name      = "com.amazonaws.${var.aws_region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = var.private_route_table_ids

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = "*"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
          "s3:DeleteObject",
          "s3:ListBucket",
          "s3:GetBucketLocation",
          "s3:PutObjectTagging",
          "s3:GetObjectTagging",
          "s3:HeadObject",
          "s3:HeadBucket"
        ]
        Resource = [
          aws_s3_bucket.attachments.arn,
          "${aws_s3_bucket.attachments.arn}/*",
          aws_s3_bucket.registry.arn,
          "${aws_s3_bucket.registry.arn}/*",
          aws_s3_bucket.skills.arn,
          "${aws_s3_bucket.skills.arn}/*",
          aws_s3_bucket.workflow.arn,
          "${aws_s3_bucket.workflow.arn}/*",
          aws_s3_bucket.agent.arn,
          "${aws_s3_bucket.agent.arn}/*",
        ]
      },
      {
        Effect    = "Allow"
        Principal = "*"
        Action = [
          "s3:GetLifecycleConfiguration",
          "s3:PutLifecycleConfiguration",
          "s3:DeleteLifecycleConfiguration"
        ]
        Resource = [
          aws_s3_bucket.workflow.arn
        ]
      },
      {
        # ECR serves image layers from this AWS-owned bucket; without it,
        # tasks in private subnets cannot pull images from ECR.
        Effect    = "Allow"
        Principal = "*"
        Action    = ["s3:GetObject"]
        Resource  = ["arn:${data.aws_partition.current.partition}:s3:::prod-${var.aws_region}-starport-layer-bucket/*"]
      }
    ]
  })
}

resource "aws_vpc_endpoint" "secretsmanager" {
  vpc_id              = var.vpc_id
  service_name        = "com.amazonaws.${var.aws_region}.secretsmanager"
  vpc_endpoint_type   = "Interface"
  subnet_ids          = var.private_subnet_ids
  security_group_ids  = [aws_security_group.secretsmanager_vpc_endpoint.id]
  private_dns_enabled = true
}

resource "aws_security_group" "secretsmanager_vpc_endpoint" {
  name_prefix = "secretsmanager-vpc-endpoint-"
  description = "Security group for Secrets Manager VPC endpoint"
  vpc_id      = var.vpc_id

  lifecycle {
    create_before_destroy = true
  }

  ingress {
    from_port = 443
    to_port   = 443
    protocol  = "tcp"
    security_groups = concat(
      [
        aws_security_group.core.id,
        aws_security_group.temporal.id
      ],
      aws_security_group.mist_image_mirror[*].id,
    )
  }

  egress {
    from_port = 0
    to_port   = 0
    protocol  = "-1"
    security_groups = [
      aws_security_group.core.id,
      aws_security_group.temporal.id
    ]
  }
}
