# Required secrets in AWS Secrets Manager (all services):
# 1. TRACECAT__DB_ENCRYPTION_KEY
# 2. TRACECAT__SERVICE_KEY
# 3. TRACECAT__SIGNING_SECRET
#
# Required secrets (API and MCP):
# 4. USER_AUTH_SECRET  — used by the API service (password reset, email
#    verification, OAuth state signing) and the MCP service (internal OIDC
#    client-secret derivation). Required for ALL auth types.
#    Do NOT add to required_tracecat_base_secrets; it must stay out of
#    executor and worker services to limit blast radius.
#
# Optional secrets:
# 1. OAUTH_CLIENT_ID (legacy OIDC alias)
# 2. OAUTH_CLIENT_SECRET (legacy OIDC alias)

### Required secrets
data "aws_secretsmanager_secret" "tracecat_db_encryption_key" {
  arn = var.tracecat_db_encryption_key_arn
}

data "aws_secretsmanager_secret" "tracecat_service_key" {
  arn = var.tracecat_service_key_arn
}

data "aws_secretsmanager_secret" "tracecat_signing_secret" {
  arn = var.tracecat_signing_secret_arn
}

data "aws_secretsmanager_secret" "user_auth_secret" {
  arn = var.user_auth_secret_arn
}

### Optional secrets

# Tracecat authentication

data "aws_secretsmanager_secret" "oauth_client_id" {
  count = var.oauth_client_id_arn != null ? 1 : 0
  arn   = var.oauth_client_id_arn
}

data "aws_secretsmanager_secret" "oauth_client_secret" {
  count = var.oauth_client_secret_arn != null ? 1 : 0
  arn   = var.oauth_client_secret_arn
}

data "aws_secretsmanager_secret" "oidc_client_id" {
  count = var.oidc_client_id_arn != null ? 1 : 0
  arn   = var.oidc_client_id_arn
}

data "aws_secretsmanager_secret" "oidc_client_secret" {
  count = var.oidc_client_secret_arn != null ? 1 : 0
  arn   = var.oidc_client_secret_arn
}

data "aws_secretsmanager_secret" "saml_idp_metadata_url" {
  count = var.saml_idp_metadata_url_arn != null ? 1 : 0
  arn   = var.saml_idp_metadata_url_arn
}

data "aws_secretsmanager_secret" "smtp_password" {
  count = var.smtp_password_arn != null ? 1 : 0
  arn   = var.smtp_password_arn
}

data "aws_secretsmanager_secret" "workload_identity_keyring" {
  count = var.workload_identity_keyring_arn != null ? 1 : 0
  arn   = var.workload_identity_keyring_arn
}

# Temporal UI authentication

data "aws_secretsmanager_secret" "temporal_auth_client_id" {
  count = var.temporal_auth_client_id_arn != null ? 1 : 0
  arn   = var.temporal_auth_client_id_arn
}

data "aws_secretsmanager_secret" "temporal_auth_client_secret" {
  count = var.temporal_auth_client_secret_arn != null ? 1 : 0
  arn   = var.temporal_auth_client_secret_arn
}

data "aws_secretsmanager_secret" "temporal_api_key" {
  count = var.temporal_api_key_arn != null ? 1 : 0
  arn   = var.temporal_api_key_arn
}

### Retrieve secret values

# Tracecat secrets

data "aws_secretsmanager_secret_version" "tracecat_db_encryption_key" {
  secret_id = data.aws_secretsmanager_secret.tracecat_db_encryption_key.id
}

data "aws_secretsmanager_secret_version" "tracecat_service_key" {
  secret_id = data.aws_secretsmanager_secret.tracecat_service_key.id
}

data "aws_secretsmanager_secret_version" "tracecat_signing_secret" {
  secret_id = data.aws_secretsmanager_secret.tracecat_signing_secret.id
}

data "aws_secretsmanager_secret_version" "oauth_client_id" {
  count     = var.oauth_client_id_arn != null ? 1 : 0
  secret_id = data.aws_secretsmanager_secret.oauth_client_id[0].id
}

data "aws_secretsmanager_secret_version" "oauth_client_secret" {
  count     = var.oauth_client_secret_arn != null ? 1 : 0
  secret_id = data.aws_secretsmanager_secret.oauth_client_secret[0].id
}

data "aws_secretsmanager_secret_version" "oidc_client_id" {
  count     = var.oidc_client_id_arn != null ? 1 : 0
  secret_id = data.aws_secretsmanager_secret.oidc_client_id[0].id
}

data "aws_secretsmanager_secret_version" "oidc_client_secret" {
  count     = var.oidc_client_secret_arn != null ? 1 : 0
  secret_id = data.aws_secretsmanager_secret.oidc_client_secret[0].id
}

data "aws_secretsmanager_secret_version" "user_auth_secret" {
  secret_id = data.aws_secretsmanager_secret.user_auth_secret.id
}

data "aws_secretsmanager_secret_version" "saml_idp_metadata_url" {
  count     = var.saml_idp_metadata_url_arn != null ? 1 : 0
  secret_id = data.aws_secretsmanager_secret.saml_idp_metadata_url[0].id
}


# Temporal UI secrets

data "aws_secretsmanager_secret_version" "temporal_auth_client_id" {
  count     = var.temporal_auth_client_id_arn != null ? 1 : 0
  secret_id = data.aws_secretsmanager_secret.temporal_auth_client_id[0].id
}

data "aws_secretsmanager_secret_version" "temporal_auth_client_secret" {
  count     = var.temporal_auth_client_secret_arn != null ? 1 : 0
  secret_id = data.aws_secretsmanager_secret.temporal_auth_client_secret[0].id
}

data "aws_secretsmanager_secret_version" "temporal_api_key" {
  count     = var.temporal_api_key_arn != null ? 1 : 0
  secret_id = data.aws_secretsmanager_secret.temporal_api_key[0].id
}

### Database secrets

data "aws_secretsmanager_secret" "tracecat_db_password" {
  arn        = aws_db_instance.core_database.master_user_secret[0].secret_arn
  depends_on = [aws_db_instance.core_database]
}

data "aws_secretsmanager_secret" "temporal_db_password" {
  count      = var.disable_temporal_autosetup ? 0 : 1
  arn        = aws_db_instance.temporal_database[0].master_user_secret[0].secret_arn
  depends_on = [aws_db_instance.temporal_database]
}

data "aws_secretsmanager_secret_version" "tracecat_db_password" {
  secret_id = data.aws_secretsmanager_secret.tracecat_db_password.id
}

data "aws_secretsmanager_secret_version" "temporal_db_password" {
  count     = var.disable_temporal_autosetup ? 0 : 1
  secret_id = data.aws_secretsmanager_secret.temporal_db_password[0].id
}

# Sentry DSN is stored in a Terraform-managed secret and injected via ECS
# `secrets`, never as a plain environment variable: var.sentry_dsn is
# sensitive, so putting it in the env lists marks every affected
# container_definitions as (sensitive value) in plans. Every gate on the DSN
# goes through this non-sensitive flag; a plain `var.sentry_dsn != null`
# conditional would re-poison the secrets list.
locals {
  sentry_dsn_enabled = nonsensitive(var.sentry_dsn != null)
}

# Store the Sentry DSN in Secrets Manager so ECS tasks can inject it.
resource "aws_secretsmanager_secret" "sentry_dsn" {
  count       = local.sentry_dsn_enabled ? 1 : 0
  name_prefix = "${var.name_prefix}-sentry-dsn-"
  description = "Tracecat Sentry DSN"
}

resource "aws_secretsmanager_secret_version" "sentry_dsn" {
  count         = local.sentry_dsn_enabled ? 1 : 0
  secret_id     = aws_secretsmanager_secret.sentry_dsn[0].id
  secret_string = var.sentry_dsn
}

locals {
  required_tracecat_base_secrets = [
    {
      name      = "TRACECAT__SERVICE_KEY"
      valueFrom = data.aws_secretsmanager_secret_version.tracecat_service_key.arn
    },
    {
      name      = "TRACECAT__SIGNING_SECRET"
      valueFrom = data.aws_secretsmanager_secret_version.tracecat_signing_secret.arn
    },
    {
      name      = "TRACECAT__DB_ENCRYPTION_KEY"
      valueFrom = data.aws_secretsmanager_secret_version.tracecat_db_encryption_key.arn
    },
    {
      name      = "REDIS_URL"
      valueFrom = aws_secretsmanager_secret_version.redis_url.arn
    },
  ]

  temporal_api_key_secret = var.temporal_api_key_arn != null ? [
    {
      name      = "TEMPORAL__API_KEY"
      valueFrom = data.aws_secretsmanager_secret_version.temporal_api_key[0].arn
    }
  ] : []

  # Pin the secret version so a DSN change updates container_definitions,
  # creating new task-definition revisions that roll the services.
  sentry_dsn_secret = local.sentry_dsn_enabled ? [
    {
      name      = "SENTRY_DSN"
      valueFrom = "${aws_secretsmanager_secret_version.sentry_dsn[0].arn}:::${aws_secretsmanager_secret_version.sentry_dsn[0].version_id}"
    }
  ] : []

  tracecat_base_secrets = local.required_tracecat_base_secrets

  tracecat_temporal_secrets = concat(
    local.tracecat_base_secrets,
    local.temporal_api_key_secret,
  )

  oauth_client_id_secret = var.oauth_client_id_arn != null ? [
    {
      name      = "OAUTH_CLIENT_ID"
      valueFrom = data.aws_secretsmanager_secret_version.oauth_client_id[0].arn
    }
  ] : []

  oauth_client_secret_secret = var.oauth_client_secret_arn != null ? [
    {
      name      = "OAUTH_CLIENT_SECRET"
      valueFrom = data.aws_secretsmanager_secret_version.oauth_client_secret[0].arn
    }
  ] : []

  oidc_client_id_secret = var.oidc_client_id_arn != null ? [
    {
      name      = "OIDC_CLIENT_ID"
      valueFrom = data.aws_secretsmanager_secret_version.oidc_client_id[0].arn
    }
  ] : []

  oidc_client_secret_secret = var.oidc_client_secret_arn != null ? [
    {
      name      = "OIDC_CLIENT_SECRET"
      valueFrom = data.aws_secretsmanager_secret_version.oidc_client_secret[0].arn
    }
  ] : []

  # USER_AUTH_SECRET is needed by the API service (password reset, email
  # verification, OAuth state signing) and the MCP service (internal OIDC
  # client-secret derivation). Required for ALL auth types.
  # It must NOT be in required_tracecat_base_secrets to avoid leaking to
  # executor and worker services.
  user_auth_secret_secret = [
    {
      name      = "USER_AUTH_SECRET"
      valueFrom = data.aws_secretsmanager_secret_version.user_auth_secret.arn
    }
  ]

  saml_idp_metadata_url_secret = var.saml_idp_metadata_url_arn != null ? [
    {
      name      = "SAML_IDP_METADATA_URL"
      valueFrom = data.aws_secretsmanager_secret_version.saml_idp_metadata_url[0].arn
    }
  ] : []

  # Secret ARN only; reading the version would copy the password into state.
  smtp_password_secret = var.smtp_password_arn != null ? [
    {
      name      = "TRACECAT__SMTP_PASSWORD"
      valueFrom = data.aws_secretsmanager_secret.smtp_password[0].arn
    }
  ] : []

  # API-only wrapping keyring for workload identity signing keys (ARN only).
  workload_identity_keyring_secret = var.workload_identity_keyring_arn != null ? [
    {
      name      = "TRACECAT__WORKLOAD_IDENTITY_KEYRING"
      valueFrom = data.aws_secretsmanager_secret.workload_identity_keyring[0].arn
    }
  ] : []

  temporal_auth_client_id_secret = var.temporal_auth_client_id_arn != null ? [
    {
      name      = "TEMPORAL_AUTH_CLIENT_ID"
      valueFrom = data.aws_secretsmanager_secret_version.temporal_auth_client_id[0].arn
    }
  ] : []

  temporal_auth_client_secret_secret = var.temporal_auth_client_secret_arn != null ? [
    {
      name      = "TEMPORAL_AUTH_CLIENT_SECRET"
      valueFrom = data.aws_secretsmanager_secret_version.temporal_auth_client_secret[0].arn
    }
  ] : []

  tracecat_api_secrets = concat(
    local.tracecat_temporal_secrets,
    local.sentry_dsn_secret,
    local.oauth_client_id_secret,
    local.oauth_client_secret_secret,
    local.oidc_client_id_secret,
    local.oidc_client_secret_secret,
    local.user_auth_secret_secret,
    local.saml_idp_metadata_url_secret,
    local.smtp_password_secret,
    local.workload_identity_keyring_secret
  )

  tracecat_ui_secrets = var.ui_legacy_service_key_enabled ? [
    {
      name      = "TRACECAT__SERVICE_KEY"
      valueFrom = data.aws_secretsmanager_secret_version.tracecat_service_key.arn
    }
  ] : []

  temporal_secrets = var.disable_temporal_autosetup ? [] : [
    {
      name      = "POSTGRES_PWD"
      valueFrom = "${data.aws_secretsmanager_secret_version.temporal_db_password[0].arn}:password::"
    }
  ]

  temporal_ui_secrets = concat(
    local.temporal_auth_client_id_secret,
    local.temporal_auth_client_secret_secret,
  )

  worker_secrets       = concat(local.tracecat_temporal_secrets, local.sentry_dsn_secret)
  agent_worker_secrets = concat(local.tracecat_temporal_secrets, local.sentry_dsn_secret)
  executor_secrets     = concat(local.tracecat_temporal_secrets, local.sentry_dsn_secret)

  litellm_secrets = local.tracecat_base_secrets

  mcp_secrets = concat(
    local.tracecat_temporal_secrets,
    local.user_auth_secret_secret,
  )
}
