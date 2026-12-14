terraform {
  required_version = ">= 1.7.0"
}

locals {
  tracecat_db_instance_class    = coalesce(var.tracecat_db_instance_class, var.db_instance_class, "db.t4g.medium")
  temporal_db_instance_class    = coalesce(var.temporal_db_instance_class, var.db_instance_class, "db.t4g.2xlarge")
  tracecat_db_allocated_storage = coalesce(var.tracecat_db_allocated_storage, var.db_allocated_storage, 20)
  temporal_db_allocated_storage = coalesce(var.temporal_db_allocated_storage, var.db_allocated_storage, 50)
}

module "network" {
  source = "./modules/network"

  aws_region           = var.aws_region
  name_prefix          = var.name_prefix
  vpc_cidr             = var.vpc_cidr
  public_subnet_cidrs  = var.public_subnet_cidrs
  private_subnet_cidrs = var.private_subnet_cidrs
  domain_name          = var.domain_name
  hosted_zone_id       = var.hosted_zone_id
}

module "ecs" {
  source = "./modules/ecs"

  iam_role_permissions_boundary = var.iam_role_permissions_boundary
  enable_alb_logging            = var.enable_alb_logging
  alb_log_bucket_name           = var.alb_log_bucket_name

  # AWS provider
  aws_region                       = var.aws_region
  name_prefix                      = var.name_prefix
  iam_name_prefix                  = var.iam_name_prefix
  core_db_identifier               = var.core_db_identifier
  temporal_db_identifier           = var.temporal_db_identifier
  temporal_db_parameter_group_name = var.temporal_db_parameter_group_name
  redis_default_user_id            = var.redis_default_user_id

  # Network configuration from network module
  vpc_id                  = module.network.vpc_id
  public_subnet_ids       = module.network.public_subnet_ids
  public_subnet_cidrs     = var.public_subnet_cidrs
  private_subnet_ids      = module.network.private_subnet_ids
  private_route_table_ids = module.network.private_route_table_ids

  # Get certificate from ACM module
  acm_certificate_arn = module.network.acm_certificate_arn

  # DNS
  domain_name    = var.domain_name
  hosted_zone_id = var.hosted_zone_id

  # Tracecat version
  tracecat_image                = var.tracecat_image
  tracecat_ui_image             = var.tracecat_ui_image
  tracecat_image_tag            = var.tracecat_image_tag
  tracecat_migrations_image     = var.tracecat_migrations_image
  tracecat_migrations_image_tag = var.tracecat_migrations_image_tag
  temporal_server_image         = var.temporal_server_image
  temporal_server_image_tag     = var.temporal_server_image_tag
  temporal_ui_image             = var.temporal_ui_image
  temporal_ui_image_tag         = var.temporal_ui_image_tag
  force_new_deployment          = var.force_new_deployment

  # mist images mirrored from Tracecat's private ECR registry
  mist = var.mist

  # Temporal configuration
  disable_temporal_ui        = var.disable_temporal_ui
  disable_temporal_autosetup = var.disable_temporal_autosetup
  temporal_cluster_url       = var.temporal_cluster_url
  temporal_cluster_queue     = var.temporal_cluster_queue
  temporal_namespace         = var.temporal_namespace

  # Container environment variables
  tracecat_app_env                              = var.tracecat_app_env
  outbound_allowed_private_cidrs                = var.outbound_allowed_private_cidrs
  audit_trusted_proxy_cidrs                     = var.audit_trusted_proxy_cidrs
  log_level                                     = var.log_level
  log_format                                    = var.log_format
  temporal_log_level                            = var.temporal_log_level
  feature_flags                                 = var.feature_flags
  ee_multi_tenant                               = var.ee_multi_tenant
  extra_environment                             = var.extra_environment
  slack_ingress_mode                            = var.slack_ingress_mode
  context_compression_enabled                   = var.context_compression_enabled
  context_compression_threshold_kb              = var.context_compression_threshold_kb
  temporal_payload_encryption_enabled           = var.temporal_payload_encryption_enabled
  temporal_payload_encryption_cache_ttl_seconds = var.temporal_payload_encryption_cache_ttl_seconds
  temporal_payload_encryption_cache_max_items   = var.temporal_payload_encryption_cache_max_items
  result_externalization_enabled                = var.result_externalization_enabled
  collection_manifests_enabled                  = var.collection_manifests_enabled
  result_externalization_threshold_bytes        = var.result_externalization_threshold_bytes
  platform_admin_ip_allowlist_bypass            = var.platform_admin_ip_allowlist_bypass
  platform_admin_mfa_bypass                     = var.platform_admin_mfa_bypass
  unsafe_disable_secret_error_withholding       = var.unsafe_disable_secret_error_withholding
  workflow_artifact_retention_days              = var.workflow_artifact_retention_days

  # Database connection pool
  db_max_overflow          = var.db_max_overflow
  db_pool_size             = var.db_pool_size
  db_pool_timeout          = var.db_pool_timeout
  db_pool_recycle          = var.db_pool_recycle
  db_auth_max_overflow     = var.db_auth_max_overflow
  db_auth_pool_size        = var.db_auth_pool_size
  db_max_overflow_executor = var.db_max_overflow_executor
  db_pool_size_executor    = var.db_pool_size_executor

  # RDS settings
  restore_from_snapshot            = var.restore_from_snapshot
  rds_backup_retention_period      = var.rds_backup_retention_period
  rds_performance_insights_enabled = var.rds_performance_insights_enabled
  rds_database_insights_mode       = var.rds_database_insights_mode
  core_db_snapshot_name            = var.core_db_snapshot_name
  temporal_db_snapshot_name        = var.temporal_db_snapshot_name

  # Secrets from AWS Secrets Manager
  tracecat_db_encryption_key_arn          = var.tracecat_db_encryption_key_arn
  tracecat_service_key_arn                = var.tracecat_service_key_arn
  ui_legacy_service_key_enabled           = var.ui_legacy_service_key_enabled
  tracecat_signing_secret_arn             = var.tracecat_signing_secret_arn
  temporal_payload_encryption_keyring_arn = var.temporal_payload_encryption_keyring_arn

  # Authentication
  auth_types               = var.auth_types
  auth_allowed_domains     = var.auth_allowed_domains
  auth_min_password_length = var.auth_min_password_length
  auth_superadmin_email    = var.auth_superadmin_email

  # OAuth
  oauth_client_id_arn     = var.oauth_client_id_arn
  oauth_client_secret_arn = var.oauth_client_secret_arn
  oidc_issuer             = var.oidc_issuer
  oidc_scopes             = var.oidc_scopes
  oidc_client_id_arn      = var.oidc_client_id_arn
  oidc_client_secret_arn  = var.oidc_client_secret_arn
  user_auth_secret_arn    = var.user_auth_secret_arn

  # SAML SSO
  saml_idp_metadata_url_arn = var.saml_idp_metadata_url_arn
  saml_allow_unsolicited    = var.saml_allow_unsolicited

  # Email (SMTP relay)
  smtp_password_arn = var.smtp_password_arn
  smtp_host         = var.smtp_host
  smtp_port         = var.smtp_port
  smtp_user         = var.smtp_user
  email_from        = var.email_from

  # LLM workload identity federation (API service only)
  workload_identity_keyring_arn = var.workload_identity_keyring_arn

  # Temporal UI authentication
  temporal_auth_provider_url      = var.temporal_auth_provider_url
  temporal_auth_client_id_arn     = var.temporal_auth_client_id_arn
  temporal_auth_client_secret_arn = var.temporal_auth_client_secret_arn

  # Temporal client authentication
  temporal_api_key_arn = var.temporal_api_key_arn

  # Compute / memory
  api_cpu                                     = var.api_cpu
  api_memory                                  = var.api_memory
  api_desired_count                           = var.api_desired_count
  background_queue                            = var.background_queue
  background_worker_cpu                       = var.background_worker_cpu
  background_worker_memory                    = var.background_worker_memory
  background_worker_desired_count             = var.background_worker_desired_count
  background_worker_max_concurrent_activities = var.background_worker_max_concurrent_activities
  worker_cpu                                  = var.worker_cpu
  worker_memory                               = var.worker_memory
  worker_desired_count                        = var.worker_desired_count
  worker_threadpool_max_workers               = var.worker_threadpool_max_workers
  worker_max_concurrent_activities            = var.worker_max_concurrent_activities
  worker_max_concurrent_workflow_tasks        = var.worker_max_concurrent_workflow_tasks
  agent_worker_cpu                            = var.agent_worker_cpu
  agent_worker_memory                         = var.agent_worker_memory
  agent_worker_desired_count                  = var.agent_worker_desired_count
  agent_worker_max_concurrent_activities      = var.agent_worker_max_concurrent_activities
  agent_queue                                 = var.agent_queue
  executor_cpu                                = var.executor_cpu
  executor_memory                             = var.executor_memory
  executor_desired_count                      = var.executor_desired_count
  executor_client_timeout                     = var.executor_client_timeout
  agent_sandbox_timeout                       = var.agent_sandbox_timeout
  executor_queue                              = var.executor_queue
  executor_deny_same_account_assume_role      = var.executor_deny_same_account_assume_role
  executor_registry_cache_max_entries         = var.executor_registry_cache_max_entries
  executor_registry_cache_max_bytes           = var.executor_registry_cache_max_bytes
  executor_max_concurrent_activities          = var.executor_max_concurrent_activities
  executor_threadpool_max_workers             = var.executor_threadpool_max_workers
  executor_for_each_max_concurrency           = var.executor_for_each_max_concurrency
  agent_executor_cpu                          = var.agent_executor_cpu
  agent_executor_memory                       = var.agent_executor_memory
  agent_executor_desired_count                = var.agent_executor_desired_count
  agent_executor_queue                        = var.agent_executor_queue
  agent_executor_max_concurrent_activities    = var.agent_executor_max_concurrent_activities
  llm_proxy_read_timeout                      = var.llm_proxy_read_timeout

  llm_gateway_credential_cache_ttl_seconds        = var.llm_gateway_credential_cache_ttl_seconds
  llm_gateway_healthcheck_interval_seconds        = var.llm_gateway_healthcheck_interval_seconds
  llm_gateway_healthcheck_timeout_seconds         = var.llm_gateway_healthcheck_timeout_seconds
  llm_gateway_healthcheck_connect_timeout_seconds = var.llm_gateway_healthcheck_connect_timeout_seconds
  llm_gateway_healthcheck_read_timeout_seconds    = var.llm_gateway_healthcheck_read_timeout_seconds
  llm_gateway_healthcheck_write_timeout_seconds   = var.llm_gateway_healthcheck_write_timeout_seconds
  llm_gateway_healthcheck_pool_timeout_seconds    = var.llm_gateway_healthcheck_pool_timeout_seconds
  llm_gateway_healthcheck_failure_threshold       = var.llm_gateway_healthcheck_failure_threshold
  llm_gateway_status_log_interval_seconds         = var.llm_gateway_status_log_interval_seconds

  ui_cpu                                   = var.ui_cpu
  ui_memory                                = var.ui_memory
  temporal_cpu                             = var.temporal_cpu
  temporal_memory                          = var.temporal_memory
  temporal_num_history_shards              = var.temporal_num_history_shards
  temporal_default_namespace_retention     = var.temporal_default_namespace_retention
  temporal_db_tls_enabled                  = var.temporal_db_tls_enabled
  temporal_db_tls_enable_host_verification = var.temporal_db_tls_enable_host_verification
  temporal_db_force_ssl                    = var.temporal_db_force_ssl
  caddy_cpu                                = var.caddy_cpu
  caddy_memory                             = var.caddy_memory
  tracecat_db_instance_class               = local.tracecat_db_instance_class
  temporal_db_instance_class               = local.temporal_db_instance_class
  tracecat_db_allocated_storage            = local.tracecat_db_allocated_storage
  temporal_db_allocated_storage            = local.temporal_db_allocated_storage
  db_engine_version                        = var.db_engine_version
  redis_node_type                          = var.redis_node_type

  # LiteLLM Service
  litellm_cpu           = var.litellm_cpu
  litellm_memory        = var.litellm_memory
  litellm_desired_count = var.litellm_desired_count
  litellm_num_workers   = var.litellm_num_workers

  # MCP Service
  enable_mcp                      = var.enable_mcp
  mcp_cpu                         = var.mcp_cpu
  mcp_memory                      = var.mcp_memory
  mcp_desired_count               = var.mcp_desired_count
  mcp_rate_limit_rps              = var.mcp_rate_limit_rps
  mcp_rate_limit_burst            = var.mcp_rate_limit_burst
  mcp_tool_timeout_seconds        = var.mcp_tool_timeout_seconds
  mcp_max_input_size_bytes        = var.mcp_max_input_size_bytes
  mcp_startup_max_attempts        = var.mcp_startup_max_attempts
  mcp_startup_retry_delay_seconds = var.mcp_startup_retry_delay_seconds

  # Managed SNS event sources
  managed_sns_enabled         = var.managed_sns_enabled
  managed_sns_allowed_regions = var.managed_sns_allowed_regions
  managed_sns_topic_prefix    = var.managed_sns_topic_prefix

  # Sentry configuration
  sentry_dsn = var.sentry_dsn
}
