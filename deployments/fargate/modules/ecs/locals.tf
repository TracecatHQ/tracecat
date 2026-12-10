# Tracecat and Temporal environment variables
locals {

  # Tracecat version
  # Mirrored mist images replace the configured images when enabled.
  tracecat_image                = local.mist_image_mirror_enabled ? aws_ecr_repository.mist_image_mirror["app"].repository_url : var.tracecat_image
  tracecat_ui_image             = local.mist_image_mirror_enabled ? aws_ecr_repository.mist_image_mirror["ui"].repository_url : var.tracecat_ui_image
  tracecat_image_tag            = local.mist_image_mirror_enabled ? local.mist_image_mirror_tag : var.tracecat_image_tag
  tracecat_migrations_image     = coalesce(var.tracecat_migrations_image, local.tracecat_image)
  tracecat_migrations_image_tag = coalesce(var.tracecat_migrations_image_tag, local.tracecat_image_tag)

  # Tracecat <= 1.5.2 still requires TRACECAT__SERVICE_KEY on the UI for SAML ACS.
  # Keep the secret and IAM grant attached only when deploying those older tags
  # so default/pinned 1.5.2 stacks keep SAML working while >= 1.5.3 drops it.
  ui_image_semver = (
    !local.mist_image_mirror_enabled
    ? try(regex("^v?(?P<major>[0-9]+)\\.(?P<minor>[0-9]+)\\.(?P<patch>[0-9]+)", var.tracecat_image_tag), null)
    : null
  )
  ui_requires_legacy_service_key = (
    local.ui_image_semver != null && (
      tonumber(local.ui_image_semver.major) < 1 ||
      (tonumber(local.ui_image_semver.major) == 1 && tonumber(local.ui_image_semver.minor) < 5) ||
      (tonumber(local.ui_image_semver.major) == 1 && tonumber(local.ui_image_semver.minor) == 5 && tonumber(local.ui_image_semver.patch) <= 2)
    )
  )

  # Tracecat common URLs
  public_app_url   = "https://${var.domain_name}"
  public_api_url   = "https://${var.domain_name}/api"
  internal_api_url = "http://api-service:8000" # Service connect DNS name

  temporal_cluster_url   = var.temporal_cluster_url
  temporal_cluster_queue = var.temporal_cluster_queue
  temporal_namespace     = var.temporal_namespace
  allow_origins          = "https://${var.domain_name},http://ui-service:3000"
  internal_litellm_url   = "http://litellm-service:4000"

  tracecat_litellm_env = {
    TRACECAT__LITELLM_BASE_URL = local.internal_litellm_url
  }

  # Tracecat Postgres env vars
  tracecat_db_configs = {
    TRACECAT__DB_USER              = "postgres"
    TRACECAT__DB_PORT              = "5432"
    TRACECAT__DB_NAME              = "postgres" # Hardcoded in RDS resource configs
    TRACECAT__DB_PASS__ARN         = data.aws_secretsmanager_secret_version.tracecat_db_password.arn
    TRACECAT__DB_MAX_OVERFLOW      = var.db_max_overflow
    TRACECAT__DB_POOL_SIZE         = var.db_pool_size
    TRACECAT__DB_POOL_TIMEOUT      = var.db_pool_timeout
    TRACECAT__DB_POOL_RECYCLE      = var.db_pool_recycle
    TRACECAT__DB_AUTH_MAX_OVERFLOW = var.db_auth_max_overflow
    TRACECAT__DB_AUTH_POOL_SIZE    = var.db_auth_pool_size
  }

  tracecat_db_configs_executor = {
    TRACECAT__DB_MAX_OVERFLOW = var.db_max_overflow_executor
    TRACECAT__DB_POOL_SIZE    = var.db_pool_size_executor
  }

  tracecat_common_env = {
    TRACECAT__BACKGROUND_QUEUE                        = var.background_queue
    LOG_LEVEL                                         = var.log_level
    TEMPORAL__CLUSTER_NAMESPACE                       = local.temporal_namespace
    TEMPORAL__CLUSTER_URL                             = local.temporal_cluster_url
    TRACECAT__APP_ENV                                 = var.tracecat_app_env
    TRACECAT__LOG_FORMAT                              = var.log_format
    TRACECAT__AWS_ASSUME_ROLE_ACCOUNT_ID              = data.aws_caller_identity.current.account_id
    TRACECAT__AWS_ASSUME_ROLE_PRINCIPAL_ARN           = aws_iam_role.executor_task.arn
    TRACECAT__FEATURE_FLAGS                           = var.feature_flags # Requires Tracecat Enterprise license to modify.
    TRACECAT__EE_MULTI_TENANT                         = var.ee_multi_tenant
    TRACECAT__CONTEXT_COMPRESSION_ENABLED             = var.context_compression_enabled
    TRACECAT__CONTEXT_COMPRESSION_THRESHOLD_KB        = var.context_compression_threshold_kb
    TRACECAT__RESULT_EXTERNALIZATION_ENABLED          = var.result_externalization_enabled
    TRACECAT__COLLECTION_MANIFESTS_ENABLED            = var.collection_manifests_enabled
    TRACECAT__RESULT_EXTERNALIZATION_THRESHOLD_BYTES  = var.result_externalization_threshold_bytes
    TRACECAT__UNSAFE_DISABLE_SECRET_ERROR_WITHHOLDING = var.unsafe_disable_secret_error_withholding
    TRACECAT__DB_SSLMODE                              = "require"
    # Agent timeout ceiling: every process that parses workflow DSL or
    # enforces the clamp must agree, so it rides the common env.
    TRACECAT__AGENT_SANDBOX_TIMEOUT = var.agent_sandbox_timeout
    # Shared outbound policy for MCP and custom LLM requests.
    TRACECAT__OUTBOUND_ALLOWED_PRIVATE_CIDRS = var.outbound_allowed_private_cidrs
    # Audit client-IP attribution: both api and mcp resolve X-Forwarded-For,
    # so it rides the common env. Empty uses the built-in private-range default.
    TRACECAT__AUDIT_TRUSTED_PROXY_CIDRS = var.audit_trusted_proxy_cidrs
  }

  tracecat_temporal_payload_encryption_env = {
    TEMPORAL__PAYLOAD_ENCRYPTION_ENABLED           = var.temporal_payload_encryption_enabled
    TEMPORAL__PAYLOAD_ENCRYPTION_KEYRING_ARN       = var.temporal_payload_encryption_keyring_arn
    TEMPORAL__PAYLOAD_ENCRYPTION_CACHE_TTL_SECONDS = var.temporal_payload_encryption_cache_ttl_seconds
    TEMPORAL__PAYLOAD_ENCRYPTION_CACHE_MAX_ITEMS   = var.temporal_payload_encryption_cache_max_items
  }

  # Presigned S3 origins the browser fetches directly (skills upload PUT,
  # inline attachment image fetch). Appended to the UI CSP connect-src.
  # botocore emits the legacy global host for us-east-1 unless
  # AWS_S3_US_EAST_1_REGIONAL_ENDPOINT=regional is set.
  presigned_browser_origins = distinct(flatten([
    for bucket in [aws_s3_bucket.skills.bucket, aws_s3_bucket.attachments.bucket] : compact([
      "https://${bucket}.s3.${var.aws_region}.amazonaws.com",
      var.aws_region == "us-east-1" ? "https://${bucket}.s3.amazonaws.com" : "",
    ])
  ]))

  tracecat_blob_storage_env = {
    TRACECAT__BLOB_STORAGE_BUCKET_ATTACHMENTS = aws_s3_bucket.attachments.bucket
    TRACECAT__BLOB_STORAGE_BUCKET_REGISTRY    = aws_s3_bucket.registry.bucket
    TRACECAT__BLOB_STORAGE_BUCKET_SKILLS      = aws_s3_bucket.skills.bucket
    TRACECAT__BLOB_STORAGE_BUCKET_WORKFLOW    = aws_s3_bucket.workflow.bucket
    TRACECAT__BLOB_STORAGE_BUCKET_AGENT       = aws_s3_bucket.agent.bucket
  }

  tracecat_managed_sns_env = {
    TRACECAT__MANAGED_SNS_ENABLED         = var.managed_sns_enabled
    TRACECAT__MANAGED_SNS_ALLOWED_REGIONS = join(",", distinct([for r in var.managed_sns_allowed_regions : lower(trimspace(r))]))
    TRACECAT__MANAGED_SNS_TOPIC_PREFIX    = var.managed_sns_topic_prefix
  }

  managed_sns_effective_public_api_url = replace(
    lookup(var.extra_environment, "TRACECAT__PUBLIC_API_URL", local.public_api_url),
    "/\\/+$/",
    "",
  )

  api_env = [
    for k, v in merge(
      local.tracecat_common_env,
      local.tracecat_litellm_env,
      local.tracecat_temporal_payload_encryption_env,
      local.tracecat_blob_storage_env,
      var.managed_sns_enabled ? local.tracecat_managed_sns_env : {},
      local.tracecat_db_configs,
      {
        TRACECAT__ALLOW_ORIGINS                    = local.allow_origins
        TRACECAT__API_ROOT_PATH                    = "/api"
        TRACECAT__API_URL                          = local.internal_api_url
        TRACECAT__PUBLIC_API_URL                   = local.public_api_url
        TRACECAT__PUBLIC_APP_URL                   = local.public_app_url
        TRACECAT__AUTH_TYPES                       = var.auth_types
        TRACECAT__AUTH_ALLOWED_DOMAINS             = var.auth_allowed_domains
        TRACECAT__AUTH_MIN_PASSWORD_LENGTH         = var.auth_min_password_length
        TRACECAT__AUTH_SUPERADMIN_EMAIL            = var.auth_superadmin_email
        TRACECAT__SMTP_HOST                        = var.smtp_host
        TRACECAT__SMTP_PORT                        = tostring(var.smtp_port)
        TRACECAT__SMTP_USER                        = var.smtp_user
        TRACECAT__EMAIL_FROM                       = var.email_from
        TRACECAT__DB_ENDPOINT                      = local.core_db_hostname
        TRACECAT__SERVICE_NAME                     = "api"
        OIDC_ISSUER                                = var.oidc_issuer
        OIDC_SCOPES                                = var.oidc_scopes
        TEMPORAL__CLUSTER_QUEUE                    = local.temporal_cluster_queue
        SAML_ALLOW_UNSOLICITED                     = var.saml_allow_unsolicited
        TRACECAT__WORKFLOW_ARTIFACT_RETENTION_DAYS = var.workflow_artifact_retention_days
        TRACECAT__SLACK_INGRESS_MODE               = var.slack_ingress_mode

        # Break-glass recovery for a platform admin IP allowlist lockout.
        TRACECAT__PLATFORM_ADMIN_IP_ALLOWLIST_BYPASS = var.platform_admin_ip_allowlist_bypass
        TRACECAT__PLATFORM_ADMIN_MFA_BYPASS          = var.platform_admin_mfa_bypass
      },
      var.extra_environment
    ) :
    { name = k, value = tostring(v) } if v != null
  ]

  worker_env = [
    for k, v in merge(
      local.tracecat_common_env,
      local.tracecat_temporal_payload_encryption_env,
      local.tracecat_blob_storage_env,
      local.tracecat_db_configs,
      {
        TRACECAT__API_ROOT_PATH           = "/api"
        TRACECAT__API_URL                 = local.internal_api_url
        TRACECAT__DB_ENDPOINT             = local.core_db_hostname
        TRACECAT__SERVICE_NAME            = "worker"
        TRACECAT__PUBLIC_API_URL          = local.public_api_url
        TRACECAT__PUBLIC_APP_URL          = local.public_app_url
        TRACECAT__EXECUTOR_CLIENT_TIMEOUT = var.executor_client_timeout
        TEMPORAL__CLUSTER_QUEUE           = local.temporal_cluster_queue
        # Worker concurrency tuning (see tracecat/dsl/worker.py)
        TEMPORAL__THREADPOOL_MAX_WORKERS        = var.worker_threadpool_max_workers
        TEMPORAL__MAX_CONCURRENT_ACTIVITIES     = var.worker_max_concurrent_activities
        TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS = var.worker_max_concurrent_workflow_tasks
      },
      var.extra_environment
    ) :
    { name = k, value = tostring(v) } if v != null
  ]

  background_worker_env = [
    for k, v in merge(
      { for item in local.worker_env : item.name => item.value },
      var.managed_sns_enabled ? local.tracecat_managed_sns_env : {},
      {
        TRACECAT__SERVICE_NAME                         = "background-worker"
        TRACECAT__BACKGROUND_MAX_CONCURRENT_ACTIVITIES = var.background_worker_max_concurrent_activities
      },
      var.extra_environment
    ) :
    { name = k, value = tostring(v) }
  ]

  agent_worker_env = [
    for k, v in merge(
      local.tracecat_common_env,
      local.tracecat_litellm_env,
      local.tracecat_temporal_payload_encryption_env,
      local.tracecat_blob_storage_env,
      local.tracecat_db_configs,
      {
        TRACECAT__API_ROOT_PATH                   = "/api"
        TRACECAT__API_URL                         = local.internal_api_url
        TRACECAT__PUBLIC_API_URL                  = local.public_api_url
        TRACECAT__PUBLIC_APP_URL                  = local.public_app_url
        TRACECAT__DB_ENDPOINT                     = local.core_db_hostname
        TRACECAT__SERVICE_NAME                    = "agent-worker"
        TRACECAT__EXECUTOR_CLIENT_TIMEOUT         = var.executor_client_timeout
        TRACECAT__AGENT_QUEUE                     = var.agent_queue
        TRACECAT__AGENT_EXECUTOR_QUEUE            = var.agent_executor_queue
        TRACECAT__EXECUTOR_QUEUE                  = var.executor_queue
        TRACECAT__AGENT_MAX_CONCURRENT_ACTIVITIES = var.agent_worker_max_concurrent_activities
        TEMPORAL__CLUSTER_QUEUE                   = local.temporal_cluster_queue
      },
      var.extra_environment
    ) :
    { name = k, value = tostring(v) } if v != null
  ]

  executor_env = [
    for k, v in merge(
      local.tracecat_common_env,
      local.tracecat_temporal_payload_encryption_env,
      local.tracecat_blob_storage_env,
      local.tracecat_db_configs,
      local.tracecat_db_configs_executor,
      {
        TRACECAT__API_URL                             = local.internal_api_url
        TRACECAT__DB_ENDPOINT                         = local.core_db_hostname
        TRACECAT__SERVICE_NAME                        = "executor"
        TRACECAT__EXECUTOR_BACKEND                    = "direct"
        TRACECAT__EXECUTOR_QUEUE                      = var.executor_queue
        TRACECAT__EXECUTOR_REGISTRY_CACHE_MAX_ENTRIES = var.executor_registry_cache_max_entries
        TRACECAT__EXECUTOR_REGISTRY_CACHE_MAX_BYTES   = var.executor_registry_cache_max_bytes
        # Executor concurrency tuning (see tracecat/executor/worker.py and tracecat/executor/service.py)
        TRACECAT__EXECUTOR_MAX_CONCURRENT_ACTIVITIES = var.executor_max_concurrent_activities
        TRACECAT__EXECUTOR_THREADPOOL_MAX_WORKERS    = var.executor_threadpool_max_workers
        TRACECAT__EXECUTOR_FOR_EACH_MAX_CONCURRENCY  = var.executor_for_each_max_concurrency
        TRACECAT__UNSAFE_DISABLE_SM_MASKING          = "false"
        TRACECAT__SANDBOX_NSJAIL_PATH                = "/usr/local/bin/nsjail"
        TRACECAT__SANDBOX_ROOTFS_PATH                = "/var/lib/tracecat/sandbox-rootfs"
        TRACECAT__SANDBOX_CACHE_DIR                  = "/var/lib/tracecat/sandbox-cache"
      },
      var.extra_environment
    ) :
    { name = k, value = tostring(v) } if v != null
  ]

  agent_executor_env = [
    for k, v in merge(
      local.tracecat_common_env,
      local.tracecat_litellm_env,
      local.tracecat_temporal_payload_encryption_env,
      local.tracecat_blob_storage_env,
      local.tracecat_db_configs,
      local.tracecat_db_configs_executor,
      {
        TRACECAT__API_URL                                  = local.internal_api_url
        TRACECAT__DB_ENDPOINT                              = local.core_db_hostname
        TRACECAT__SERVICE_NAME                             = "agent-executor"
        TRACECAT__EXECUTOR_BACKEND                         = "direct"
        TRACECAT__AGENT_QUEUE                              = var.agent_queue
        TRACECAT__AGENT_EXECUTOR_QUEUE                     = var.agent_executor_queue
        TRACECAT__EXECUTOR_QUEUE                           = var.executor_queue
        TRACECAT__EXECUTOR_REGISTRY_CACHE_MAX_ENTRIES      = var.executor_registry_cache_max_entries
        TRACECAT__EXECUTOR_REGISTRY_CACHE_MAX_BYTES        = var.executor_registry_cache_max_bytes
        TRACECAT__AGENT_EXECUTOR_MAX_CONCURRENT_ACTIVITIES = var.agent_executor_max_concurrent_activities
        TRACECAT__EXECUTOR_CLIENT_TIMEOUT                  = var.executor_client_timeout
        TRACECAT__LLM_PROXY_READ_TIMEOUT                   = var.llm_proxy_read_timeout
        TRACECAT__LLM_GATEWAY_CREDENTIAL_CACHE_TTL_SECONDS = var.llm_gateway_credential_cache_ttl_seconds
        TRACECAT__LLM_GATEWAY_HEALTHCHECK_INTERVAL_SECONDS = var.llm_gateway_healthcheck_interval_seconds
        TRACECAT__LLM_GATEWAY_HEALTHCHECK_TIMEOUT_SECONDS  = var.llm_gateway_healthcheck_timeout_seconds
        TRACECAT__LLM_GATEWAY_CONNECT_TIMEOUT_SECONDS      = var.llm_gateway_healthcheck_connect_timeout_seconds
        TRACECAT__LLM_GATEWAY_READ_TIMEOUT_SECONDS         = var.llm_gateway_healthcheck_read_timeout_seconds
        TRACECAT__LLM_GATEWAY_WRITE_TIMEOUT_SECONDS        = var.llm_gateway_healthcheck_write_timeout_seconds
        TRACECAT__LLM_GATEWAY_POOL_TIMEOUT_SECONDS         = var.llm_gateway_healthcheck_pool_timeout_seconds
        TRACECAT__LLM_GATEWAY_FAILURE_THRESHOLD            = var.llm_gateway_healthcheck_failure_threshold
        TRACECAT__LLM_GATEWAY_STATUS_LOG_INTERVAL_SECONDS  = var.llm_gateway_status_log_interval_seconds
        TRACECAT__LITELLM_BASE_URL                         = "http://litellm-service:4000"
        TRACECAT__UNSAFE_DISABLE_SM_MASKING                = "false"
        TRACECAT__SANDBOX_NSJAIL_PATH                      = "/usr/local/bin/nsjail"
        TRACECAT__SANDBOX_ROOTFS_PATH                      = "/var/lib/tracecat/sandbox-rootfs"
        TRACECAT__SANDBOX_CACHE_DIR                        = "/var/lib/tracecat/sandbox-cache"
      },
      var.extra_environment
    ) :
    { name = k, value = tostring(v) } if v != null
  ]

  # LiteLLM shutdown mirrors the k8s chart (grace = preStop + drain + 30 s), but
  # Fargate caps a container's stopTimeout at 120 s and has no preStop hook, so
  # the drain is 90 s here instead of k8s's 30 min.
  litellm_stop_timeout_seconds  = 120
  litellm_drain_timeout_seconds = local.litellm_stop_timeout_seconds - 30

  litellm_env = [
    for k, v in merge(
      local.tracecat_common_env,
      local.tracecat_litellm_env,
      local.tracecat_db_configs,
      {
        TRACECAT__DB_ENDPOINT         = local.core_db_hostname
        TRACECAT__SERVICE_NAME        = "litellm"
        TRACECAT__LITELLM_PORT        = "4000"
        TRACECAT__LITELLM_NUM_WORKERS = var.litellm_num_workers
        # Drain budget D: gateway drain logs flag requests still open after it.
        GRACEFUL_SHUTDOWN_TIMEOUT = local.litellm_drain_timeout_seconds
      },
      var.extra_environment
    ) :
    { name = k, value = tostring(v) } if v != null
  ]

  mcp_env = [
    for k, v in merge(
      local.tracecat_common_env,
      local.tracecat_temporal_payload_encryption_env,
      local.tracecat_blob_storage_env,
      var.managed_sns_enabled ? local.tracecat_managed_sns_env : {},
      local.tracecat_db_configs,
      {
        TRACECAT__DB_ENDPOINT                     = local.core_db_hostname
        TRACECAT__SERVICE_NAME                    = "mcp"
        TRACECAT__API_URL                         = local.internal_api_url
        TRACECAT__PUBLIC_APP_URL                  = local.public_app_url
        TRACECAT__PUBLIC_API_URL                  = local.public_api_url
        TRACECAT_MCP__HOST                        = "0.0.0.0"
        TRACECAT_MCP__PORT                        = "8099"
        TRACECAT_MCP__RATE_LIMIT_RPS              = var.mcp_rate_limit_rps
        TRACECAT_MCP__RATE_LIMIT_BURST            = var.mcp_rate_limit_burst
        TRACECAT_MCP__TOOL_TIMEOUT_SECONDS        = var.mcp_tool_timeout_seconds
        TRACECAT_MCP__MAX_INPUT_SIZE_BYTES        = var.mcp_max_input_size_bytes
        TRACECAT_MCP__STARTUP_MAX_ATTEMPTS        = var.mcp_startup_max_attempts
        TRACECAT_MCP__STARTUP_RETRY_DELAY_SECONDS = var.mcp_startup_retry_delay_seconds
        TEMPORAL__CLUSTER_QUEUE                   = local.temporal_cluster_queue
      },
      var.extra_environment
    ) :
    { name = k, value = tostring(v) } if v != null
  ]

  migrations_env = [
    for k, v in merge(
      {
        LOG_LEVEL               = var.log_level
        TRACECAT__APP_ENV       = var.tracecat_app_env
        TRACECAT__DB_SSLMODE    = "require"
        TRACECAT__DB_ENDPOINT   = local.core_db_hostname
        TRACECAT__FEATURE_FLAGS = var.feature_flags
        TRACECAT__LOG_FORMAT    = var.log_format
        TRACECAT__SERVICE_NAME  = "migrations"
      },
      local.tracecat_db_configs
    ) :
    { name = k, value = tostring(v) } if v != null
  ]

  ui_env = [
    for k, v in {
      NEXT_PUBLIC_API_URL               = local.public_api_url
      NEXT_PUBLIC_APP_ENV               = var.tracecat_app_env
      NEXT_PUBLIC_APP_URL               = local.public_app_url
      NEXT_PUBLIC_AUTH_TYPES            = var.auth_types
      NEXT_SERVER_API_URL               = local.internal_api_url
      NODE_ENV                          = "production"
      TRACECAT__CSP_CONNECT_SRC_ORIGINS = join(" ", local.presigned_browser_origins)
    } :
    { name = k, value = tostring(v) } if v != null
  ]

  temporal_env = [
    # RDS for PostgreSQL 15+ defaults rds.force_ssl=1, so both Temporal server
    # config generation and temporal-sql-tool bootstrap must opt into TLS.
    for k, v in {
      DB                                = "postgres12"
      DBNAME                            = "temporal"
      DB_PORT                           = "5432"
      POSTGRES_USER                     = "postgres"
      VISIBILITY_DBNAME                 = "temporal_visibility"
      LOG_LEVEL                         = var.temporal_log_level
      TEMPORAL_BROADCAST_ADDRESS        = "0.0.0.0"
      BIND_ON_IP                        = "0.0.0.0"
      NUM_HISTORY_SHARDS                = var.temporal_num_history_shards
      DEFAULT_NAMESPACE_RETENTION       = var.temporal_default_namespace_retention
      SQL_TLS                           = var.temporal_db_tls_enabled
      SQL_TLS_ENABLED                   = var.temporal_db_tls_enabled
      SQL_TLS_DISABLE_HOST_VERIFICATION = !var.temporal_db_tls_enable_host_verification
      SQL_HOST_VERIFICATION             = var.temporal_db_tls_enable_host_verification
      SQL_HOST_NAME                     = local.temp_db_hostname
      SQL_TLS_SERVER_NAME               = local.temp_db_hostname
    } :
    { name = k, value = tostring(v) } if v != null
  ]
}
