# ECS Task Definition for API Service
resource "aws_ecs_task_definition" "api_task_definition" {
  family                   = "${var.iam_name_prefix}ApiTaskDefinition"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = var.api_cpu
  memory                   = var.api_memory
  execution_role_arn       = aws_iam_role.api_execution.arn
  task_role_arn            = var.managed_sns_enabled ? aws_iam_role.api_managed_sns_task[0].arn : aws_iam_role.api_worker_task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([
    {
      name      = "TracecatApiMigrationsContainer"
      image     = "${local.tracecat_migrations_image}:${local.tracecat_migrations_image_tag}"
      essential = false
      command   = ["python3", "-m", "alembic", "upgrade", "head"]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.tracecat_log_group.name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = "api-migrations"
        }
      }
      environment = local.migrations_env
    },
    {
      name      = "TracecatApiContainer"
      image     = "${local.tracecat_image}:${local.tracecat_image_tag}"
      essential = true
      dependsOn = [
        {
          containerName = "TracecatApiMigrationsContainer"
          condition     = "SUCCESS"
        }
      ]
      portMappings = [
        {
          containerPort = 8000
          hostPort      = 8000
          name          = "api"
          appProtocol   = "http"
        }
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.tracecat_log_group.name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = "api"
        }
      }
      environment = local.api_env
      secrets     = local.tracecat_api_secrets
      healthCheck = {
        command     = ["CMD", "curl", "-f", "http://localhost:8000/health"]
        interval    = 30
        timeout     = 5
        retries     = 3
        startPeriod = 60
      }
    }
  ])
}

resource "aws_ecs_service" "tracecat_api" {
  name                 = "tracecat-api"
  cluster              = aws_ecs_cluster.tracecat_cluster.id
  task_definition      = aws_ecs_task_definition.api_task_definition.arn
  desired_count        = var.api_desired_count
  force_new_deployment = var.force_new_deployment
  # Dependent services must wait for migration success and healthy API tasks.
  wait_for_steady_state = true

  network_configuration {
    subnets = var.private_subnet_ids
    security_groups = [
      aws_security_group.core.id,
      aws_security_group.caddy.id,
      aws_security_group.core_db.id,
      aws_security_group.redis.id
    ]
  }

  service_connect_configuration {
    enabled   = true
    namespace = local.local_dns_namespace
    service {
      port_name      = "api"
      discovery_name = "api-service"
      timeout {
        # Chat SSE streams stay open for a full agent turn.
        per_request_timeout_seconds = max(3600, tonumber(var.agent_sandbox_timeout) + 60)
        idle_timeout_seconds        = 3600
      }
      client_alias {
        port     = 8000
        dns_name = "api-service"
      }
    }

    log_configuration {
      log_driver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.tracecat_log_group.name
        awslogs-region        = var.aws_region
        awslogs-stream-prefix = "service-connect-api"
      }
    }
  }

  capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
    base              = 1
  }

  capacity_provider_strategy {
    capacity_provider = "FARGATE_SPOT"
    weight            = 2
    base              = 0
  }

  depends_on = [
    aws_ecs_service.temporal_service
  ]

}
