# Tracecat AWS ECS Fargate stack

Terraform stack for Tracecat on AWS ECS Fargate (`>=1.0.0`).

## Services

- `api`
- `worker`
- `background-worker` (durable platform tasks, including Git sync)
- `executor`
- `agent-executor`
- `ui`
- `caddy`
- `temporal` (optional auto-setup)
- `temporal-ui` (optional)

## Infrastructure

- Public ALB + Route53 + ACM
- ECS cluster with Service Connect
- RDS (core + optional temporal DB)
- ElastiCache Redis
- S3 buckets: attachments, registry, workflow artifacts, agent filesystem snapshots
- VPC endpoints: S3 + Secrets Manager

## Security

> [!NOTE]
> Fargate does not support the permissions model required by `nsjail`, so `core.script.run_python` and executor code paths run without `nsjail` isolation.
> Tracecat uses `unsafe_pid_executor` fallback in this mode. It attempts PID namespace isolation with `unshare --pid`, but this is typically unavailable on Fargate.
> As a result, script execution uses subprocess isolation without nsjail-level mount/network/cgroup controls.
> If you need highest isolation for untrusted code execution, deploy Tracecat on Kubernetes with the Helm chart, where `nsjail` is enabled by default.

- `TRACECAT__EXECUTOR_BACKEND=direct` (executor + agent-executor)

### Executor AWS role assumption

Workflows reach AWS through the `AWS_ROLE_ARN` key in a protected `aws` or `amazon_s3` secret, and external secret stores register a role ARN; the executor assumes those roles with its task role, `<iam_name_prefix>ExecutorTaskRole`, passing an `ExternalId` (the workspace's for protected secrets, the store's own for external stores). That role may assume a role in any account, so `executor_deny_same_account_assume_role` (default `true`) adds an explicit Deny for roles in this deployment's own account. Without it, any workspace user could assume any role in this account whose trust policy names the account root or the executor task role and doesn't require a different `ExternalId`.

Set `executor_deny_same_account_assume_role = false` only for a single-account self-hosted install whose AWS integration roles live in this account. That reopens the hole: every workspace user can then assume any role in this account whose trust policy names the account root or the executor task role and doesn't require a different `ExternalId`, so keep other roles in that account from trusting either. The setting doesn't change cross-account assumption; the target role's trust policy, including its `ExternalId` condition, still decides it.

### Managed SNS topics (operator setup)

When `managed_sns_enabled = true`, this module wires the settings and scoped IAM policy for platform-owned SNS topics so the background worker provisions, reconciles, and tears down `aws_sns_managed` event sources created through the API (UI and MCP support follow in the next release). When `managed_sns_enabled = false` (default), Terraform adds no managed SNS resources or environment variables. Before disabling `managed_sns_enabled` or changing `managed_sns_topic_prefix`, drain all managed sources and confirm no `deleting` rows remain (see `docs/self-hosting/aws-fargate.mdx`).

- `managed_sns_enabled` (default `false`): creates `<iam_name_prefix>APIManagedSNSTaskRole` for `api` and `background-worker` only and attaches `<iam_name_prefix>ManagedSNSAccessPolicy` (`modules/ecs/iam.tf`), leaving `worker` and `agent-worker` on `<iam_name_prefix>APIWorkerTaskRole` without SNS permissions. Turning this on changes the task role name for `api` and `background-worker`; update anything outside this module (such as custom bucket policies or out-of-band IAM policies) that names `<iam_name_prefix>APIWorkerTaskRole`.
- `managed_sns_allowed_regions` (default `[]`): AWS region codes passed as `TRACECAT__MANAGED_SNS_ALLOWED_REGIONS` when enabled (empty allows no regions).
- `managed_sns_topic_prefix` (default `"tracecat-ingest-"`): 6 to 64 character topic name prefix used for `TRACECAT__MANAGED_SNS_TOPIC_PREFIX` and the prefix-scoped IAM ARN `arn:<partition>:sns:*:<account>:<prefix>*`. Give each stack in the same AWS account a unique, non-overlapping prefix.

Bring-your-own SNS event sources (`aws_sns`) need none of these settings, and customer-owned topics must not use the managed prefix. See `docs/snippets/environment-variables.mdx` (Managed SNS topics) for the full IAM action list and runtime settings (including `TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE`, overridable via `extra_environment`).

## Default sizing

- `api_cpu=2048`
- `api_memory=4096`
- `worker_desired_count=2`
- `executor_desired_count=2`
- `agent_executor_desired_count=1`
- `agent_executor_cpu=4096`
- `agent_executor_memory=16384`
- `tracecat_db_instance_class=db.t4g.medium`
- `tracecat_db_allocated_storage=20`
- `temporal_db_instance_class=db.t4g.2xlarge`
- `temporal_db_allocated_storage=50`
- `temporal_cpu=8192`
- `temporal_memory=16384`
- `redis_node_type=cache.t4g.small`

For the bundled Fargate `temporalio/auto-setup` deployment, `temporal_db_force_ssl` now defaults to `false`. This disables `rds.force_ssl` only on the Temporal RDS instance, requires a DB reboot when changed, and permits non-TLS connections for the bundled Temporal service.

If you are connecting Tracecat to Temporal Cloud or another external Temporal cluster, this setting is typically irrelevant because you should also set `disable_temporal_autosetup=true` and not create the bundled Temporal RDS instance. If you do manage your own Temporal PostgreSQL outside the bundled Fargate auto-setup path and your deployment supports TLS correctly, set `temporal_db_force_ssl=true`.

## Quick start

```bash
cd deployments/fargate
terraform init

export AWS_DEFAULT_REGION=us-east-1
./scripts/create-aws-secrets.sh

export TF_VAR_aws_region=us-east-1
export TF_VAR_domain_name=tracecat.example.com
export TF_VAR_hosted_zone_id=Z1234567890
export TF_VAR_tracecat_db_encryption_key_arn=arn:aws:secretsmanager:...
export TF_VAR_tracecat_service_key_arn=arn:aws:secretsmanager:...
export TF_VAR_tracecat_signing_secret_arn=arn:aws:secretsmanager:...
export TF_VAR_tracecat_image_tag=1.5.2

terraform apply
```

For Terraform Cloud direct OIDC runs, the target account and role come from `TFC_AWS_RUN_ROLE_ARN`. This stack now uses the ambient AWS credentials from the execution environment and no longer accepts `aws_account_id` / `aws_role_name` inputs for a second provider-side assume-role hop.

## Self-contained migrations

Application migrations enable and validate pgvector and `pg_trgm` in the
application RDS database. The default init container uses the existing managed
master credentials for `core_database`; no new role or privilege grant is needed.
The PostgreSQL 16.10 default supports both extensions; no engine-version change
is required. If an RDS allowlist excludes `vector` or `pg_trgm`, an authorized
administrator must first allow them in `rds.allowed_extensions`. For restricted
migration roles, an administrator must preinstall the extensions before rerunning
migrations. See the
[application database prerequisite and upgrade guide](../postgres/README.md).
Use the `core_database` connection, not the Temporal RDS connection; Temporal
does not need either extension.

- API task startup includes an internal migrations init container.
- API container starts only if migrations succeed (`dependsOn: SUCCESS`).
- Terraform waits for healthy API tasks (`wait_for_steady_state = true`) before updating dependent services. A migration failure prevents the API rollout from becoming healthy; the wait fails instead of starting the new worker revision.
- `worker`, `background-worker`, `executor`, and `agent-executor` are ordered after API in Terraform, so service updates do not proceed past API if migrations fail.

By default, the migrations init container uses the same backend image repository
and tag as the application. Set these optional variables to decouple it:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `tracecat_migrations_image` | `tracecat_image` | Optional migrations image repository override |
| `tracecat_migrations_image_tag` | `tracecat_image_tag` | Optional migrations image tag override |

For app-only rollbacks, keep the migrations image on a version that understands
the current Alembic database revision while rolling back the app images.

## Images from ECR

Tasks can pull `tracecat_image` and `tracecat_ui_image` from an ECR repository
in the deployment's account. The S3 VPC endpoint allows ECR's layer bucket
(`prod-<region>-starport-layer-bucket`). Each task's execution role still needs
ECR pull permissions for the repository.

## Running mist from Tracecat's private registry

ECS in your account, including AWS GovCloud, cannot pull from Tracecat's private
ECR registry, which lives in another account and partition. The module can copy
the mist images into your account instead. Tracecat provides the registry host
and a read-only access key.

### Store the access key

Store the key as a Secrets Manager secret in the deployment's region. The module
reads the secret by ARN; it does not create it.

With the AWS CLI, write the key to a file as
`{"aws_access_key_id":"...","aws_secret_access_key":"..."}`, store it, then
delete the file. Reading it from a file keeps the key out of shell history and
process arguments:

```bash
aws secretsmanager create-secret \
  --name tracecat/mist-source-credentials \
  --secret-string file://mist-source-credentials.json \
  && rm mist-source-credentials.json
```

In the console, choose "Other type of secret" and add two key/value pairs named
exactly `aws_access_key_id` and `aws_secret_access_key`.

The default `aws/secretsmanager` KMS key needs nothing else. If the secret uses
a customer-managed KMS key, set `source_credentials_kms_key_arn` and the module
grants `<iam_name_prefix>MistImageMirrorRole` `kms:Decrypt` on that key. The
key policy must let IAM policies grant access, as the default "Enable IAM User
Permissions" statement does, or name that role itself.

### Configure mist

```hcl
mist = {
  version                       = "1.2.3"
  source_registry               = "<account>.dkr.ecr.<region>.amazonaws.com"
  source_credentials_secret_arn = "arn:<partition>:secretsmanager:<region>:<account>:secret:tracecat/mist-source-credentials-AbCdEf"
  # Only for a customer-managed KMS key.
  # source_credentials_kms_key_arn = "arn:<partition>:kms:<region>:<account>:key/<key-id>"
}
```

- `version`: the mist image tag to copy. It also sets the image tag of every
  Tracecat service, so `tracecat_image_tag`, and the migrations tag that falls
  back to it, are ignored while `mist` is set. Leave `tracecat_migrations_image`
  unset: an older Tracecat image there lets migrations succeed against an older
  schema, and the mist API then fails at runtime.
- `source_registry`: the registry host Tracecat provides.
- `source_credentials_secret_arn`: the ARN of the secret above.
- `source_credentials_kms_key_arn`: optional, the customer-managed KMS key that
  encrypts the secret.

Before the first apply with `mist`, snapshot the core database. That apply
migrates the database to the Alembic revision of the Tracecat build inside the
mist image, and the snapshot is the only way back to an older Tracecat release.
Use your `core_db_identifier` if you changed it:

```bash
aws rds create-db-snapshot \
  --db-instance-identifier core-database \
  --db-snapshot-identifier core-database-before-mist
aws rds wait db-snapshot-available \
  --db-snapshot-identifier core-database-before-mist
```

On apply, the module creates two immutable ECR repositories,
`<name_prefix>/mist-api` and `<name_prefix>/mist-ui`, a Lambda function that
copies `mist.version` from `tracecat/mist-api` and `tracecat/mist-ui` into them
by digest, and execution-role pull permissions. Every Tracecat service then runs
the copied images instead of `tracecat_image` and `tracecat_ui_image`, and ECS
rolls out only after the copy succeeds.

### Upgrades and rollbacks

To upgrade, change `mist.version` and run `terraform apply`. Tags already
copied are kept, so a rollback copies nothing. Rolling back `mist.version` also
rolls back the migrations image, so first pin `tracecat_migrations_image_tag` to
a mirrored version that understands the current Alembic revision.

To return to the standard Tracecat images without restoring the snapshot,
remove `mist`, set `tracecat_image_tag` to the Tracecat release whose Alembic
head matches the Tracecat build in your mist release (Tracecat provides it), and
unset `tracecat_migrations_image_tag` or set it to that same release. An older
Tracecat release needs the snapshot. Removing `mist` deletes the mirrored
repositories and every image in them.

If a mirrored tag is deleted or the repositories are recreated, copy it again:

```bash
terraform apply -replace='module.ecs.aws_lambda_invocation.mist_image_mirror[0]'
```

### Network and packaging

The Lambda package is built at plan time by `archive_file` into the module
directory, so run `terraform plan` and `terraform apply` from the same working
directory.

The Lambda function runs in the private subnets and needs outbound HTTPS through
the NAT gateways to the source registry's ECR API and S3 layer URLs. If you
restrict egress, allow those endpoints in the registry's region. Without that
route the copy times out; fix it and apply again, and the copy skips layers it
already copied.

### Troubleshooting

The copy runs during `terraform apply`. Its errors appear in the apply output
and in the `/aws/lambda/<name_prefix>-mist-image-mirror` log group.

- `must be a JSON object`: the secret's keys have other names. See
  [Store the access key](#store-the-access-key).
- `AccessDeniedException` from `GetSecretValue`: the ARN is wrong or the secret
  is in another region. If the message mentions KMS, set
  `source_credentials_kms_key_arn` and check the key policy.
- `UnrecognizedClientException` or `InvalidSignatureException` from the source
  ECR: the access key is wrong or was rotated. Update the secret with the key
  Tracecat provides.
- `mist source image ... not found`: `mist.version` is not published. Check the
  version with Tracecat.

## Extra environment variables

`extra_environment` (map of strings, default `{}`) adds environment variables to
every backend service: api, worker, agent-worker, executor, agent-executor,
background-worker, litellm and mcp. It is not passed to the migrations init
container or the UI. It is merged last, so a key that the module already sets,
including service-specific ones, is overridden. Use it only for settings the
module has no input for, for example `TRACECAT__AGENT_RUNTIME_ENABLED = "false"`.
Values are plaintext in the task definitions and Terraform state, so don't put
secrets here.

## Useful outputs

- `public_app_url`
- `public_api_url`
- `ecs_cluster_name`
- `s3_attachments_bucket_name`
- `s3_registry_bucket_name`
- `s3_workflow_bucket_name`
- `s3_agent_bucket_name`
- `nat_gateway_eips` (outbound allowlisting IPs; public identifiers, not secrets)


## Durable background tasks

The `background-worker` service runs `tracecat.background.worker` on a dedicated,
generic Temporal queue. `background_queue` defaults to `shared-background-queue`
and is passed to both the API and worker. Temporal creates the queue on demand;
no server provisioning is required. Default sizing is one task, 1024 CPU units,
2048 MiB, and ten concurrent activities. Use `background_worker_desired_count`,
`background_worker_cpu`, `background_worker_memory`, and
`background_worker_max_concurrent_activities` to tune it independently.
Semantic-search indexing runs on this worker and holds up to six activities
across the deployment. The case trigger dispatcher also runs here and holds up
to two. If you set `background_worker_max_concurrent_activities` to eight or
less, raise it to at least ten so Git sync keeps capacity.

The background worker is required: case triggers start their workflows from it.
While `api_desired_count` is positive, `background_worker_desired_count` must be
too. Case changes made while the worker is down start their workflows once it
returns.

Deploy an app image containing the worker together with the additive
`workspace_sync_operation` migration. The worker shares the existing API task
role, database, and workflow artifact bucket, and uses the worker-specific
`worker_secrets` set. API-only authentication, OAuth, SAML, and SMTP secrets are
not passed to the worker. Preserve artifacts for at
least the 24-hour preview confirmation window. API acceptance is durable even
while the worker is unavailable; operations remain queued until it returns.
Roll back application images without removing the operation table or artifacts.


### Upgrading the Git sync lifecycle

Keep `background_worker_desired_count` at one or more. Apply the additive database
migration before starting the updated application services. Terraform waits for
the API deployment to become healthy before updating the background worker. The
API cannot become healthy until its migration container succeeds.

This configuration requires Terraform 1.2 or newer for its startup precondition.
When `background_worker_desired_count` is positive, `api_desired_count` must also
be positive so at least one API task can run migrations. Set both counts to zero
to pause the API and background sync. A standalone worker with a separately managed migration
step is not supported by this configuration.

New sync requests can remain queued briefly while the worker updates. Verify
that the updated worker is polling the configured queue before declaring the
rollout healthy.

The updated worker registers both the old phase workflow and the new lifecycle
workflow. This lets an already-running old import finish. A preview prepared by
the old application must be created again before you confirm it in the new UI.
The new API accepts an operation only after Temporal records it. Temporal then
keeps its preparation, confirmation, retry, and expiration in one workflow.
The database keeps history and write receipts, not a queue that starts workflows.

Keep the operation table and stored preview artifacts when rolling back. Let
running lifecycle workflows finish on a worker that understands them before
removing that worker version. After an import commits, the worker retries pending
schedule and background updates automatically; it does not import those resources again.

### ALB traffic logging

ALB access and TLS connection logs are disabled by default. Enable them explicitly
with `enable_alb_logging = true` and set `alb_log_bucket_name` to a bucket in the
load balancer's AWS region. Supplying a bucket alone leaves logging disabled.
The bucket must exist, use SSE-S3 encryption, and grant
`logdelivery.elasticloadbalancing.amazonaws.com` permission to write under the
source account's object prefixes before logging is enabled.

Request records use `alb/access/`; TLS connection records use `alb/connection/`.
Set `enable_alb_logging = false` to disable both streams on the next apply.
ALB logs can contain sensitive URLs and client metadata. Delivery is best effort
and is separate from CloudTrail management API auditing. Target health-check
logging is a separate diagnostic feature.

### WAF ownership (legacy)

Manage AWS WAF rules, ALB associations, event logging, and monitoring through a
separate CloudFormation stack or your own security tooling. Use the `alb_arn`
output to associate a `REGIONAL` web ACL in the ALB's AWS account and region.
With Terraform 1.7+, the bundled `waf-handoff.tf`
forgets legacy WAF state entries while preserving the live protection.
Keep that migration file in the shared module for users upgrading from older releases.
See the [Fargate WAF cleanup guide](https://github.com/TracecatHQ/tracecat/pull/4145)
for migration, manual setup, and troubleshooting.

## Workload IAM permissions boundary

Set `iam_role_permissions_boundary` to the managed-policy ARN maintained by your
platform administrator to apply one ceiling to every task and execution role,
including optional services. For example:

```hcl
iam_role_permissions_boundary = "arn:aws:iam::123456789012:policy/WorkloadBoundary"
```

The default is `null` for installations without a boundary. Setting the input
updates existing roles in place and preserves their names and ARNs. Review the
full plan and reject any deletion or replacement before applying. Manage the boundary policy separately from this workload stack.
Add service permissions to workload identity policies within that ceiling; keep
the boundary ARN stable when extending its approved scopes.
