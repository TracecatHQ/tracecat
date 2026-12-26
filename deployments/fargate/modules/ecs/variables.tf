variable "iam_role_permissions_boundary" {
  description = "IAM permissions boundary managed-policy ARN selected by the platform administrator and applied to every workload role created by this stack. Null preserves installs without a boundary."
  type        = string
  default     = null

  validation {
    condition     = var.iam_role_permissions_boundary == null ? true : can(regex("^arn:[a-z0-9-]+:iam::(aws|[0-9]{12}):policy/.+$", var.iam_role_permissions_boundary))
    error_message = "iam_role_permissions_boundary must be an IAM managed-policy ARN or null."
  }
}

## AWS provider variables

variable "aws_region" {
  type        = string
  description = "AWS region (secrets and hosted zone must be in the same region)"
}

variable "name_prefix" {
  type        = string
  description = "Prefix for same-account/regional AWS resource names."
  default     = "tracecat"

  validation {
    condition     = length(var.name_prefix) <= 23 && can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", var.name_prefix))
    error_message = "name_prefix must be 23 characters or fewer, contain only lowercase letters, numbers, and hyphens, and start and end with a letter or number."
  }
}

variable "iam_name_prefix" {
  type        = string
  description = "Prefix for IAM role and policy names."
  default     = "Tracecat"
}

variable "core_db_identifier" {
  type        = string
  description = "RDS DB instance identifier for the core Tracecat database."
  default     = "core-database"
}

variable "temporal_db_identifier" {
  type        = string
  description = "RDS DB instance identifier for the Temporal database."
  default     = "temporal-database"
}

variable "temporal_db_parameter_group_name" {
  type        = string
  description = "RDS parameter group name for Temporal database compatibility settings."
  default     = "temporal-db-compatibility"
}

variable "redis_default_user_id" {
  type        = string
  description = "ElastiCache Redis default ACL user ID."
  default     = "default-user-tracecat"
}

### Networking

variable "is_internal" {
  type        = bool
  description = "Whether the ALB is internal or public"
  default     = false
}

variable "vpc_id" {
  type        = string
  description = "The ID of the VPC"
}

variable "public_subnet_ids" {
  type        = list(string)
  description = "The IDs of the public subnets"
}

variable "public_subnet_cidrs" {
  type        = list(string)
  description = "The CIDR blocks of the public subnets"
}

variable "private_subnet_ids" {
  type        = list(string)
  description = "The IDs of the private subnets"
}

variable "private_route_table_ids" {
  type        = list(string)
  description = "The IDs of the private route tables"
}

variable "allowed_inbound_cidr_blocks" {
  description = "List of CIDR blocks allowed to access the ALB"
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

### DNS

variable "domain_name" {
  type        = string
  description = "The domain name to use for Tracecat"
}

variable "hosted_zone_id" {
  type        = string
  description = "The hosted zone ID associated with the Tracecat domain"
}

variable "acm_certificate_arn" {
  type        = string
  description = "The ARN of the ACM certificate to use for Tracecat"
}

variable "alb_ssl_policy" {
  type        = string
  description = "The ALB SSL security policy for HTTPS listeners"
  default     = "ELBSecurityPolicy-TLS13-1-2-Res-2021-06"
}

### Security

variable "auth_types" {
  type    = string
  default = "saml"
}

variable "auth_allowed_domains" {
  type        = string
  description = "Comma separated list of allowed domains for authentication (e.g. `acme.com,acme.ai`)"
  default     = null
}

variable "auth_min_password_length" {
  type        = number
  description = "Minimum password length for local authentication"
  default     = 12
}

variable "auth_superadmin_email" {
  type        = string
  description = "Email address of the superadmin user for Tracecat authentication"
  default     = null
}

### Images and Versions

variable "tracecat_image" {
  type    = string
  default = "ghcr.io/tracecathq/tracecat"
}

variable "tracecat_ui_image" {
  type    = string
  default = "ghcr.io/tracecathq/tracecat-ui"
}

variable "tracecat_image_tag" {
  type    = string
  default = "1.6.0"
}

variable "tracecat_migrations_image" {
  type        = string
  description = "Docker image repository for the Tracecat migrations init container. Defaults to tracecat_image."
  default     = null
}

variable "tracecat_migrations_image_tag" {
  type        = string
  description = "Docker image tag for the Tracecat migrations init container. Defaults to tracecat_image_tag."
  default     = null
}

variable "mist" {
  type = object({
    version                        = string
    source_registry                = string
    source_credentials_secret_arn  = string
    source_credentials_kms_key_arn = optional(string)
  })
  description = "Run mist from Tracecat's private ECR registry. The module mirrors the tracecat/mist-api and tracecat/mist-ui images into this account and runs them on every Tracecat service instead of tracecat_image and tracecat_ui_image. version is the image tag to copy (for example \"1.2.3\"), source_registry is the registry host Tracecat provides (<account>.dkr.ecr.<region>.amazonaws.com), and source_credentials_secret_arn is a Secrets Manager secret in this deployment's region whose JSON holds the aws_access_key_id and aws_secret_access_key of the read-only key Tracecat provides. source_credentials_kms_key_arn is the customer-managed KMS key that encrypts that secret, if any; leave it unset for the default aws/secretsmanager key."
  default     = null

  validation {
    condition     = var.mist == null ? true : can(regex("^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$", var.mist.version))
    error_message = "mist.version must be a valid image tag such as 1.2.3."
  }

  validation {
    condition     = var.mist == null ? true : can(regex("^[0-9]{12}\\.dkr\\.ecr\\.[a-z0-9-]+\\.amazonaws\\.com(\\.cn)?$", var.mist.source_registry))
    error_message = "mist.source_registry must look like <account>.dkr.ecr.<region>.amazonaws.com or <account>.dkr.ecr.<region>.amazonaws.com.cn."
  }

  validation {
    condition     = var.mist == null ? true : can(regex("^arn:[a-z0-9-]+:secretsmanager:[a-z0-9-]+:[0-9]{12}:secret:.+$", var.mist.source_credentials_secret_arn))
    error_message = "mist.source_credentials_secret_arn must be a Secrets Manager secret ARN."
  }

  validation {
    condition     = try(var.mist.source_credentials_kms_key_arn, null) == null ? true : can(regex("^arn:[a-z0-9-]+:kms:[a-z0-9-]+:[0-9]{12}:key/.+$", var.mist.source_credentials_kms_key_arn))
    error_message = "mist.source_credentials_kms_key_arn must be a KMS key ARN such as arn:<partition>:kms:<region>:<account>:key/<key-id>."
  }
}

variable "temporal_server_image" {
  type    = string
  default = "temporalio/auto-setup"
}

variable "temporal_server_image_tag" {
  type    = string
  default = "1.29.1"
}

variable "temporal_ui_image" {
  type    = string
  default = "temporalio/ui"
}

variable "temporal_ui_image_tag" {
  type    = string
  default = "2.43.3"
}

variable "force_new_deployment" {
  type        = bool
  description = "Force a new deployment of Tracecat services. Used to update services with new images."
  default     = false
}

### Temporal configuration

variable "disable_temporal_ui" {
  type        = bool
  description = "Whether to disable the Temporal UI service in the deployment"
  default     = true
}

variable "disable_temporal_autosetup" {
  type        = bool
  description = "Whether to disable the Temporal auto-setup service in the deployment"
  default     = false
}

variable "temporal_cluster_url" {
  type        = string
  description = "Host and port of the Temporal server to connect to"
  default     = "temporal-service:7233"
}

variable "temporal_cluster_queue" {
  type        = string
  description = "Temporal task queue to use for client calls"
  default     = "default"
}

variable "temporal_namespace" {
  type        = string
  description = "Temporal namespace to use for client calls"
  default     = "default"
}

### Container Env Vars
# NOTE: sensitive variables are stored in secrets manager
# and specified directly in the task definition via a secret reference

variable "tracecat_app_env" {
  type        = string
  description = "The environment of the Tracecat application"
  default     = "production"
}

variable "outbound_allowed_private_cidrs" {
  type        = string
  description = "Comma-separated private CIDRs permitted for outbound MCP and custom LLM requests. Empty denies private destinations. Applies to every workspace; grant only trusted endpoints."
  default     = ""
}

variable "audit_trusted_proxy_cidrs" {
  type        = string
  description = "Comma-separated CIDRs the API treats as its own proxy hops when resolving audit client IPs. Empty uses the built-in private-range default."
  default     = ""
}

variable "log_level" {
  type        = string
  description = "Log level for the application"
  default     = "INFO"
}

variable "log_format" {
  type        = string
  description = "Process-wide Tracecat log rendering format"
  default     = "console"

  validation {
    condition     = contains(["console", "json"], lower(trimspace(var.log_format)))
    error_message = "log_format must be console or json."
  }
}

variable "temporal_log_level" {
  type    = string
  default = "warn"
}

# NOTE: Modifying feature flags requires a Tracecat Enterprise license.
variable "feature_flags" {
  type        = string
  description = "Comma separated list of Tracecat feature flags to enable. Requires Tracecat Enterprise license to modify."
  default     = ""
}

variable "ee_multi_tenant" {
  type        = bool
  description = "Enable enterprise multi-tenant mode"
  default     = false
}

variable "extra_environment" {
  type        = map(string)
  description = "Extra plaintext environment variables for every backend service. Overrides module-set values with the same name. Values are stored in plaintext in the ECS task definitions and Terraform state; do not pass secrets here."
  default     = {}
}

variable "slack_ingress_mode" {
  type        = string
  description = "Slack event delivery mode for the API (Enterprise). Leave as the default unless the enterprise docs say otherwise."
  default     = "http"
}

variable "result_externalization_enabled" {
  type        = bool
  description = "Enable externalization of large workflow payloads to blob storage"
  default     = true
}

variable "platform_admin_ip_allowlist_bypass" {
  type        = bool
  description = "Break-glass: skip the platform admin IP allowlist so platform admins can recover after a lockout. Organization IP allowlists are unaffected."
  default     = false
}

variable "platform_admin_mfa_bypass" {
  type        = bool
  description = "Break-glass override that skips security key (MFA) sign-in and step-up checks for platform admins. Remove after recovery."
  default     = false
}

variable "unsafe_disable_secret_error_withholding" {
  type        = bool
  description = "UNSAFE: surface original action and expression error details even when secrets are in scope, instead of the generic 'Details withheld' message. Not recommended; may expose secret-derived values in error messages."
  default     = false
}

variable "collection_manifests_enabled" {
  type        = bool
  description = "Enable collection manifest externalization"
  default     = true
}

variable "result_externalization_threshold_bytes" {
  type        = number
  description = "Threshold in bytes above which workflow payloads are externalized"
  default     = 128000
}

variable "workflow_artifact_retention_days" {
  type        = number
  description = "Retention period in days for workflow artifacts in blob storage (0 disables expiration)"
  default     = 30
}

### Database Connection Pool

variable "db_max_overflow" {
  type        = string
  description = "The maximum number of connections to allow in the DB pool"
  default     = "30"
}

variable "db_pool_size" {
  type        = string
  description = "The size of the database connection pool"
  default     = "10"
}

variable "db_pool_timeout" {
  type        = string
  description = "The timeout in seconds for acquiring a DB connection from the pool"
  default     = "30"
}

variable "db_pool_recycle" {
  type        = string
  description = "The time in seconds after which pool connections are recycled"
  default     = "300"
}

variable "db_auth_max_overflow" {
  type        = string
  description = "The maximum number of connections to allow in the auth DB pool"
  default     = "5"
}

variable "db_auth_pool_size" {
  type        = string
  description = "The size of the auth database connection pool"
  default     = "5"
}

variable "db_max_overflow_executor" {
  type        = string
  description = "The maximum number of connections to allow in the DB pool"
  default     = "60"
}

variable "db_pool_size_executor" {
  type        = string
  description = "The size of the database connection pool"
  default     = "30"
}

### Context Compression Configuration

variable "context_compression_enabled" {
  type        = bool
  description = "Enable compression of large action results in workflow contexts"
  default     = true
}

variable "context_compression_threshold_kb" {
  type        = number
  description = "Threshold in KB above which action results are compressed"
  default     = 16
}

variable "temporal_payload_encryption_enabled" {
  type        = bool
  description = "Enable application-layer encryption for Temporal payloads"
  default     = false
}

variable "temporal_payload_encryption_cache_ttl_seconds" {
  type        = number
  description = "In-memory cache TTL in seconds for resolved Temporal encryption keys"
  default     = 3600
}

variable "temporal_payload_encryption_cache_max_items" {
  type        = number
  description = "Maximum number of cached Temporal encryption keys"
  default     = 128
}

### Secret ARNs

variable "tracecat_db_encryption_key_arn" {
  type        = string
  description = "The ARN of the secret containing the Tracecat database encryption key"
}

variable "tracecat_service_key_arn" {
  type        = string
  description = "The ARN of the secret containing the Tracecat service key"
}

variable "ui_legacy_service_key_enabled" {
  type        = bool
  description = "Attach TRACECAT__SERVICE_KEY and its Secrets Manager IAM policy to the UI task. Defaults to true while tracecat_image_tag defaults to 1.5.2; set to false once running a Tracecat release where the UI no longer needs the service key."
  default     = true
}

variable "tracecat_signing_secret_arn" {
  type        = string
  description = "The ARN of the secret containing the Tracecat signing secret"
}

variable "temporal_payload_encryption_keyring_arn" {
  type        = string
  description = "The ARN of the secret containing the Temporal payload encryption keyring"
  default     = null
}

variable "oauth_client_id_arn" {
  type        = string
  description = "The ARN of the secret containing the OAuth client ID (optional)"
  default     = null
}

variable "oauth_client_secret_arn" {
  type        = string
  description = "The ARN of the secret containing the OAuth client secret (optional)"
  default     = null
}

variable "oidc_issuer" {
  type        = string
  description = "OIDC issuer URL (optional)"
  default     = null
}

variable "oidc_scopes" {
  type        = string
  description = "OIDC scopes string (space-delimited)"
  default     = "openid profile email"
}

variable "oidc_client_id_arn" {
  type        = string
  description = "The ARN of the secret containing the OIDC client ID (optional)"
  default     = null
}

variable "oidc_client_secret_arn" {
  type        = string
  description = "The ARN of the secret containing the OIDC client secret (optional)"
  default     = null
}

variable "user_auth_secret_arn" {
  type        = string
  description = "The ARN of the secret containing USER_AUTH_SECRET"
}

variable "saml_idp_metadata_url_arn" {
  type        = string
  description = "The ARN of the secret containing the SAML IDP metadata URL (optional)"
  default     = null
}

variable "saml_allow_unsolicited" {
  type        = bool
  description = "Allow unsolicited SAML responses"
  default     = false
}

# Email (SMTP relay)

variable "smtp_password_arn" {
  type        = string
  description = "The ARN of the optional secret containing the SMTP password"
  default     = null
}

# LLM workload identity federation (API service only)

variable "workload_identity_keyring_arn" {
  type        = string
  description = "The ARN of the optional API-only secret containing the JSON keyring for workload identity signing keys"
  default     = null
}

variable "smtp_host" {
  type        = string
  description = "The SMTP relay host for invitation emails"
  default     = ""
}

variable "smtp_port" {
  type        = number
  description = "The SMTP relay port for invitation emails"
  default     = 587
}

variable "smtp_user" {
  type        = string
  description = "The SMTP username for invitation emails"
  default     = ""
}

variable "email_from" {
  type        = string
  description = "The sender address for invitation emails, e.g. Tracecat <no-reply@example.com>"
  default     = ""
}

# Temporal UI

variable "temporal_auth_provider_url" {
  type        = string
  description = "The URL of the Temporal auth provider"
  default     = null
}

variable "temporal_auth_client_id_arn" {
  type        = string
  description = "The ARN of the secret containing the Temporal auth client ID (optional)"
  default     = null
}

variable "temporal_auth_client_secret_arn" {
  type        = string
  description = "The ARN of the secret containing the Temporal auth client secret (optional)"
  default     = null
}

# Temporal client

variable "temporal_api_key_arn" {
  type        = string
  description = "The ARN of the secret containing the Temporal API key (optional)"
  default     = null
}

### Compute / Memory

variable "ui_cpu" {
  type    = string
  default = "1024"
}

variable "ui_memory" {
  type    = string
  default = "2048"
}

variable "api_cpu" {
  type    = string
  default = "1024"
}

variable "api_memory" {
  type    = string
  default = "2048"
}

variable "api_desired_count" {
  type        = number
  description = "Desired number of API instances to run"
  default     = 2
}

variable "worker_cpu" {
  type    = string
  default = "2048"
}

variable "worker_memory" {
  type    = string
  default = "4096"
}

variable "worker_desired_count" {
  type        = number
  description = "Desired number of worker instances to run"
  default     = 2
}

variable "worker_threadpool_max_workers" {
  type        = number
  description = "Activity thread-pool size per DSL worker task (TEMPORAL__THREADPOOL_MAX_WORKERS). Bounds concurrent CPU-bound sync activities competing for the GIL."
  default     = 100

  validation {
    condition     = var.worker_threadpool_max_workers > 0 && floor(var.worker_threadpool_max_workers) == var.worker_threadpool_max_workers
    error_message = "worker_threadpool_max_workers must be a positive integer."
  }
}

variable "worker_max_concurrent_activities" {
  type        = number
  description = "Max concurrent activities per DSL worker task (TEMPORAL__MAX_CONCURRENT_ACTIVITIES)."
  default     = 100

  validation {
    condition     = var.worker_max_concurrent_activities > 0 && floor(var.worker_max_concurrent_activities) == var.worker_max_concurrent_activities
    error_message = "worker_max_concurrent_activities must be a positive integer."
  }
}

variable "worker_max_concurrent_workflow_tasks" {
  type        = number
  description = "Max concurrent workflow tasks per DSL worker task (TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS)."
  default     = 100

  validation {
    condition     = var.worker_max_concurrent_workflow_tasks >= 2 && floor(var.worker_max_concurrent_workflow_tasks) == var.worker_max_concurrent_workflow_tasks
    error_message = "worker_max_concurrent_workflow_tasks must be an integer greater than or equal to 2."
  }
}

variable "agent_worker_cpu" {
  type    = string
  default = "2048"
}

variable "agent_worker_memory" {
  type    = string
  default = "4096"
}

variable "agent_worker_desired_count" {
  type        = number
  description = "Desired number of agent-worker instances to run"
  default     = 2
}

variable "agent_worker_max_concurrent_activities" {
  type        = number
  description = "Max concurrent activities per agent-worker task (TRACECAT__AGENT_MAX_CONCURRENT_ACTIVITIES)."
  default     = 100

  validation {
    condition     = var.agent_worker_max_concurrent_activities > 0 && floor(var.agent_worker_max_concurrent_activities) == var.agent_worker_max_concurrent_activities
    error_message = "agent_worker_max_concurrent_activities must be a positive integer."
  }
}

variable "agent_queue" {
  type        = string
  description = "Task queue for agent-worker workflows"
  default     = "shared-agent-queue"
}

variable "executor_cpu" {
  type    = string
  default = "4096"
}

variable "executor_memory" {
  type    = string
  default = "8192"
}

variable "executor_desired_count" {
  type        = number
  description = "Desired number of executor instances to run"
  default     = 2
}

variable "executor_client_timeout" {
  type    = string
  default = "900"
}

variable "agent_sandbox_timeout" {
  type        = string
  description = "Ceiling for agent execution timeouts in seconds"
  default     = "10800"
}

variable "executor_queue" {
  type        = string
  description = "Task queue for executor workers"
  default     = "shared-action-queue"
}

variable "executor_deny_same_account_assume_role" {
  type        = bool
  description = "Deny the executor task role sts:AssumeRole on roles in this deployment's own AWS account, so workflows and external secret stores can assume only roles in other accounts. Set false only for single-account self-hosted installs whose AWS integration roles live in this account; false lets every workspace user assume any role in this account whose trust policy names the account root or the executor task role and doesn't require a different ExternalId (see the Executor AWS role assumption section of deployments/fargate/README.md)."
  default     = true
}

variable "executor_registry_cache_max_entries" {
  type        = number
  description = "Maximum number of entries in the executor-local registry artifact cache (TRACECAT__EXECUTOR_REGISTRY_CACHE_MAX_ENTRIES). Set to 0 to disable entry-count eviction."
  default     = 64

  validation {
    condition     = var.executor_registry_cache_max_entries >= 0 && floor(var.executor_registry_cache_max_entries) == var.executor_registry_cache_max_entries
    error_message = "executor_registry_cache_max_entries must be a non-negative integer."
  }
}

variable "executor_registry_cache_max_bytes" {
  type        = number
  description = "Maximum executor-local registry artifact cache size in bytes (TRACECAT__EXECUTOR_REGISTRY_CACHE_MAX_BYTES). Set to 0 to disable size-based limits."
  default     = 10737418240

  validation {
    condition     = var.executor_registry_cache_max_bytes >= 0 && floor(var.executor_registry_cache_max_bytes) == var.executor_registry_cache_max_bytes
    error_message = "executor_registry_cache_max_bytes must be a non-negative integer."
  }
}

variable "executor_max_concurrent_activities" {
  type        = number
  description = "Max concurrent activities per executor task (TRACECAT__EXECUTOR_MAX_CONCURRENT_ACTIVITIES)."
  default     = 16

  validation {
    condition     = var.executor_max_concurrent_activities > 0 && floor(var.executor_max_concurrent_activities) == var.executor_max_concurrent_activities
    error_message = "executor_max_concurrent_activities must be a positive integer."
  }
}

variable "executor_threadpool_max_workers" {
  type        = number
  description = "Activity thread-pool size per executor task (TRACECAT__EXECUTOR_THREADPOOL_MAX_WORKERS). Bounds concurrent CPU-bound sync activities competing for the GIL."
  default     = 16

  validation {
    condition     = var.executor_threadpool_max_workers > 0 && floor(var.executor_threadpool_max_workers) == var.executor_threadpool_max_workers
    error_message = "executor_threadpool_max_workers must be a positive integer."
  }
}

variable "executor_for_each_max_concurrency" {
  type        = number
  description = "Max concurrent iterations within a single action's for_each loop (TRACECAT__EXECUTOR_FOR_EACH_MAX_CONCURRENCY)."
  default     = 4

  validation {
    condition     = var.executor_for_each_max_concurrency > 0 && floor(var.executor_for_each_max_concurrency) == var.executor_for_each_max_concurrency
    error_message = "executor_for_each_max_concurrency must be a positive integer."
  }
}

variable "agent_executor_cpu" {
  type    = string
  default = "4096"
}

variable "agent_executor_memory" {
  type    = string
  default = "16384"
}

variable "agent_executor_desired_count" {
  type        = number
  description = "Desired number of agent-executor instances to run"
  default     = 1
}

variable "agent_executor_queue" {
  type        = string
  description = "Task queue for agent-executor workers"
  default     = "shared-agent-executor-queue"
}

variable "agent_executor_max_concurrent_activities" {
  type        = number
  description = "Maximum concurrent activities per agent-executor task"
  default     = 3
}

variable "llm_proxy_read_timeout" {
  type        = string
  description = "LLM proxy read timeout in seconds (default: 600)"
  default     = "600"
}

variable "llm_gateway_credential_cache_ttl_seconds" {
  type        = string
  description = "TTL for process-local LLM gateway credential cache entries in seconds"
  default     = "60"
}

variable "llm_gateway_healthcheck_interval_seconds" {
  type        = string
  description = "LLM gateway readiness check interval in seconds"
  default     = "30"
}

variable "llm_gateway_healthcheck_timeout_seconds" {
  type        = string
  description = "LLM gateway readiness check timeout in seconds"
  default     = "2"
}

variable "llm_gateway_healthcheck_connect_timeout_seconds" {
  type        = string
  description = "LLM gateway readiness connect timeout in seconds"
  default     = null
}

variable "llm_gateway_healthcheck_read_timeout_seconds" {
  type        = string
  description = "LLM gateway readiness read timeout in seconds"
  default     = null
}

variable "llm_gateway_healthcheck_write_timeout_seconds" {
  type        = string
  description = "LLM gateway readiness write timeout in seconds"
  default     = null
}

variable "llm_gateway_healthcheck_pool_timeout_seconds" {
  type        = string
  description = "LLM gateway readiness pool timeout in seconds"
  default     = null
}

variable "llm_gateway_healthcheck_failure_threshold" {
  type        = string
  description = "Consecutive LLM gateway readiness failures before failing the worker"
  default     = "3"
}

variable "llm_gateway_status_log_interval_seconds" {
  type        = string
  description = "Interval between LLM gateway status heartbeat logs in seconds"
  default     = "30"
}

variable "temporal_cpu" {
  type    = string
  default = "8192"
}

variable "temporal_memory" {
  type    = string
  default = "16384"
}

variable "temporal_db_tls_enabled" {
  type        = bool
  description = "Enable TLS for Temporal's PostgreSQL connections and auto-setup schema bootstrap."
  default     = true
}

variable "temporal_db_tls_enable_host_verification" {
  type        = bool
  description = "Enable TLS host verification for Temporal's PostgreSQL connections. Keep false unless you mount the RDS CA bundle into the Temporal task."
  default     = false
}

variable "temporal_db_force_ssl" {
  type        = bool
  description = "Whether to enforce SSL-only PostgreSQL connections for the Temporal RDS instance. Defaults to false for the bundled Fargate Temporal auto-setup deployment."
  default     = false
}

variable "temporal_num_history_shards" {
  type        = string
  description = "Number of history shards for Temporal"
  default     = "512"
}

variable "temporal_default_namespace_retention" {
  type        = string
  description = "Workflow history retention for the Temporal namespace created by auto-setup. Applied at namespace creation only."
  default     = "24h"
}

variable "caddy_cpu" {
  type    = string
  default = "256"
}

variable "caddy_memory" {
  type    = string
  default = "512"
}

### MCP Service

variable "litellm_cpu" {
  type    = string
  default = "4096"
}

variable "litellm_memory" {
  type    = string
  default = "8192"
}

variable "litellm_desired_count" {
  type        = number
  description = "Desired number of LiteLLM service instances to run"
  default     = 2
}

variable "litellm_num_workers" {
  type        = string
  description = "Number of uvicorn workers for the LiteLLM service"
  default     = "8"
}

variable "enable_mcp" {
  type        = bool
  description = "Whether to enable the MCP server service in the deployment"
  default     = false
}

variable "mcp_cpu" {
  type    = string
  default = "1024"
}

variable "mcp_memory" {
  type    = string
  default = "2048"
}

variable "mcp_desired_count" {
  type        = number
  description = "Desired number of MCP service instances to run"
  default     = 1
}

variable "mcp_rate_limit_rps" {
  type        = string
  description = "Sustained requests per second per user for MCP rate limiting"
  default     = "2.0"
}

variable "mcp_rate_limit_burst" {
  type        = string
  description = "Burst capacity for per-user MCP rate limiting"
  default     = "10"
}

variable "mcp_tool_timeout_seconds" {
  type        = string
  description = "Maximum execution time in seconds for a single MCP tool call"
  default     = "120"
}

variable "mcp_max_input_size_bytes" {
  type        = string
  description = "Maximum size in bytes for any single string argument to an MCP tool call"
  default     = "524288"
}

variable "mcp_startup_max_attempts" {
  type        = string
  description = "Maximum MCP server startup attempts before failing"
  default     = "3"
}

variable "mcp_startup_retry_delay_seconds" {
  type        = string
  description = "Seconds to wait between MCP startup retries"
  default     = "2"
}

variable "tracecat_db_instance_class" {
  type        = string
  description = "Instance class for the Tracecat application RDS instance."
  default     = "db.t4g.medium"
}

variable "temporal_db_instance_class" {
  type        = string
  description = "Instance class for the Temporal RDS instance."
  default     = "db.t4g.2xlarge"
}

variable "tracecat_db_allocated_storage" {
  type        = number
  description = "Allocated storage in GiB for the Tracecat application RDS instance."
  default     = 20
}

variable "temporal_db_allocated_storage" {
  type        = number
  description = "Allocated storage in GiB for the Temporal RDS instance."
  default     = 50
}

variable "db_engine_version" {
  type        = string
  description = "Exact Postgres engine version for the core RDS instance (e.g. 16.12). Override per workspace if a different minor is required."
  default     = "16.12"
}

### RDS Settings

variable "restore_from_snapshot" {
  type        = bool
  description = "Restore RDS instances from a snapshot"
  default     = false
}

variable "rds_multi_az" {
  type        = bool
  description = "Enable Multi-AZ for RDS instances"
  default     = false
}

variable "rds_skip_final_snapshot" {
  type        = bool
  description = "Skip final snapshot when deleting RDS instances"
  default     = false
}

variable "rds_deletion_protection" {
  type        = bool
  description = "Enable deletion protection for RDS instances"
  default     = true
}

variable "rds_apply_immediately" {
  type        = bool
  description = "Apply changes immediately to RDS instances"
  default     = true
}

variable "rds_backup_retention_period" {
  type        = number
  description = "The number of days to retain backups for RDS instances"
  default     = 7
}

variable "rds_performance_insights_enabled" {
  type        = bool
  description = "Enable Performance Insights for RDS instances"
  default     = false
}

variable "rds_database_insights_mode" {
  type        = string
  description = "The database insights mode for RDS instances (standard, advanced)"
  default     = "standard"
}

variable "rds_auto_minor_version_upgrade" {
  type        = bool
  description = "Enable auto minor version upgrades for RDS instances"
  default     = false
}

variable "core_db_snapshot_name" {
  type        = string
  description = "(Optional) Exact snapshot identifier to use when restoring the core database"
  default     = null
}

variable "temporal_db_snapshot_name" {
  type        = string
  description = "(Optional) Exact snapshot identifier to use when restoring the temporal database"
  default     = null
}

variable "sentry_dsn" {
  description = "The Sentry DSN to use for error reporting"
  type        = string
  default     = null
  sensitive   = true
}

# Redis Configuration

variable "redis_node_type" {
  type        = string
  description = "ElastiCache Redis node type"
  default     = "cache.t4g.small"
}

variable "background_queue" {
  type    = string
  default = "shared-background-queue"
}

variable "background_worker_cpu" {
  type    = number
  default = 1024
}

variable "background_worker_memory" {
  type    = number
  default = 2048
}

variable "background_worker_desired_count" {
  type    = number
  default = 1
}

variable "background_worker_max_concurrent_activities" {
  type    = number
  default = 10

  validation {
    condition     = var.background_worker_max_concurrent_activities > 0 && floor(var.background_worker_max_concurrent_activities) == var.background_worker_max_concurrent_activities
    error_message = "background_worker_max_concurrent_activities must be a positive integer."
  }
}

variable "enable_alb_logging" {
  description = "Enable ALB access and TLS connection logs in the configured S3 bucket. Supplying a bucket alone does not enable logging."
  type        = bool
  default     = false
  nullable    = false
}

variable "alb_log_bucket_name" {
  description = "Same-region S3 bucket for ALB access and TLS connection logs. Configure its delivery policy before enabling logging."
  type        = string
  default     = null

  validation {
    condition = var.alb_log_bucket_name == null ? true : alltrue([
      can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.alb_log_bucket_name)),
      !can(regex("\\.\\.", var.alb_log_bucket_name)),
      !can(cidrnetmask("${var.alb_log_bucket_name}/32")),
      !anytrue([
        for prefix in ["xn--", "sthree-", "amzn-s3-demo-"] : startswith(var.alb_log_bucket_name, prefix)
      ]),
      !anytrue([
        for suffix in ["-s3alias", "--ol-s3", ".mrap", "--x-s3", "--table-s3"] : endswith(var.alb_log_bucket_name, suffix)
      ]),
    ])
    error_message = "alb_log_bucket_name must follow S3 bucket naming rules, including reserved prefixes and suffixes."
  }
}

### Managed SNS event sources

variable "managed_sns_enabled" {
  description = "Enable platform-owned SNS topics for managed object storage event sources (TRACECAT__MANAGED_SNS_ENABLED). Attaches a scoped SNS IAM policy to a dedicated task role used only by api and background-worker."
  type        = bool
  default     = false
  nullable    = false
}

variable "managed_sns_allowed_regions" {
  description = "AWS regions where Tracecat may provision managed SNS topics (TRACECAT__MANAGED_SNS_ALLOWED_REGIONS). Empty allows no regions."
  type        = list(string)
  default     = []
  nullable    = false

  validation {
    condition = alltrue([
      for region in var.managed_sns_allowed_regions : can(regex("^[a-z]{2}(?:-[a-z]+)+-[0-9]$", lower(trimspace(region))))
    ])
    error_message = "Every entry in managed_sns_allowed_regions must be an AWS region code such as us-east-1."
  }
}

variable "managed_sns_topic_prefix" {
  description = "Name prefix for platform-owned SNS topics (TRACECAT__MANAGED_SNS_TOPIC_PREFIX) and the IAM topic ARN pattern. Use a unique, non-overlapping prefix for each stack sharing an AWS account."
  type        = string
  default     = "tracecat-ingest-"
  nullable    = false

  validation {
    condition     = length(var.managed_sns_topic_prefix) >= 6 && length(var.managed_sns_topic_prefix) <= 64 && can(regex("^[A-Za-z0-9][A-Za-z0-9_-]*$", var.managed_sns_topic_prefix))
    error_message = "managed_sns_topic_prefix must be 6 to 64 ASCII letters, digits, hyphens, or underscores starting with a letter or digit."
  }
}
