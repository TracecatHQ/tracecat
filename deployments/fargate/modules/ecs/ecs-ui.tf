# ECS Task Definition for UI Service
resource "aws_ecs_task_definition" "ui_task_definition" {
  family                   = "${var.iam_name_prefix}UiTaskDefinition"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = var.ui_cpu
  memory                   = var.ui_memory
  execution_role_arn       = aws_iam_role.ui_execution.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([
    merge(
      {
        name  = "TracecatUiContainer"
        image = "${local.tracecat_ui_image}:${local.tracecat_image_tag}"
        portMappings = [
          {
            containerPort = 3000
            hostPort      = 3000
            name          = "ui"
            appProtocol   = "http"
          }
        ]
        logConfiguration = {
          logDriver = "awslogs"
          options = {
            awslogs-group         = aws_cloudwatch_log_group.tracecat_log_group.name
            awslogs-region        = var.aws_region
            awslogs-stream-prefix = "ui"
          }
        }
        environment = local.ui_env
      },
      local.ui_requires_legacy_service_key ? {
        secrets = local.tracecat_ui_secrets
      } : {}
    )
  ])
}

resource "aws_ecs_service" "tracecat_ui" {
  name                 = "tracecat-ui"
  cluster              = aws_ecs_cluster.tracecat_cluster.id
  task_definition      = aws_ecs_task_definition.ui_task_definition.arn
  launch_type          = "FARGATE"
  desired_count        = 1
  force_new_deployment = var.force_new_deployment

  network_configuration {
    subnets = var.private_subnet_ids
    security_groups = [
      aws_security_group.core.id,
      aws_security_group.caddy.id
    ]
  }

  service_connect_configuration {
    enabled   = true
    namespace = local.local_dns_namespace
    service {
      port_name      = "ui"
      discovery_name = "ui-service"
      timeout {
        per_request_timeout_seconds = 300
        idle_timeout_seconds        = 300
      }
      client_alias {
        port     = 3000
        dns_name = "ui-service"
      }
    }

    log_configuration {
      log_driver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.tracecat_log_group.name
        awslogs-region        = var.aws_region
        awslogs-stream-prefix = "service-connect-ui"
      }
    }
  }

  depends_on = [
    aws_ecs_service.tracecat_api
  ]
}
