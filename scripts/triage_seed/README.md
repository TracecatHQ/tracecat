# Triage seed (dev only)

Seed cases and an eval set for agentic case triage, ported from
[nano-bench](https://github.com/nano-rs/nano-bench) (Apache-2.0, see `NOTICE`).
Nothing here is imported by product code. Both commands refuse to run when
`TRACECAT__APP_ENV=production`.

## Contents

- `data/scenarios.json`: the 36 `case_shadow` scenarios as the agent sees them
  (title, triggering alert, severity). Keys are opaque hashes because upstream
  scenario IDs hint at the answer.
- `data/telemetry/<key>/<table>.parquet`: OCSF 1.10.0 telemetry per scenario.
- `data/ground_truth.json`: the answer key. It is read only by the eval helper
  on your machine. It is never uploaded and never put in a case.

## Seed

```bash
just cluster up -d --with agents
set -a; source .env; set +a
uv run python -m scripts.triage_seed --workspace <workspace-id> [--limit N]
```

1. Uploads the Parquet files to the dev MinIO bucket `tracecat-triage-seed`
   under `nano-bench/` and makes that prefix anonymously readable.
2. Creates one case per scenario through `POST /cases`, so the normal
   case-created trigger starts triage. Title and payload only; no verdict.

Re-running is safe: uploads overwrite, and a scenario whose key already exists
in a case payload (`finding_info.uid`) is skipped.

| Setting | Default |
| --- | --- |
| `--api-url` / `TRACECAT__PUBLIC_API_URL` | `http://localhost/api` |
| `TRACECAT__DEV_USER_EMAIL`, `TRACECAT__DEV_USER_PASSWORD` | the `just cluster` dev user |
| `TRACECAT__SEED_API_KEY` | unset; a service account key used instead of the login |
| `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD` | required, from `.env` |
| `TRACECAT__SEED_S3_UPLOAD_ENDPOINT` | `http://localhost:9000` (MinIO from the host) |
| `TRACECAT__SEED_S3_READ_ENDPOINT` | `http://minio:9000` (MinIO from the executor) |
| `TRACECAT__SEED_S3_BUCKET` | `tracecat-triage-seed` |

## Telemetry for the triage agent

`core.duckdb.execute_sql` only gets S3 credentials from the `amazon_s3` secret
and cannot point at a custom S3 endpoint, so the files are served over plain
HTTP from MinIO and read with `read_parquet('http://...')`. No secret is needed.

Each case payload is an OCSF Detection Finding (class 2004). The table URLs for
that case are in `payload.unmapped.telemetry.tables`, with a ready-made query in
`payload.unmapped.telemetry.example_query`.

| Table | Content |
| --- | --- |
| `events` | Normalized OCSF events (`id`, `time`, `timestamp`, `class_uid`, `metadata_log_source`, `src_ip`, `dst_ip`, `device_hostname`, `actor_user_name`, `process_name`, `process_cmd_line`, `dns_hostname`, `api_operation`, `message`, `unmapped`, `raw_event_json`, ...) |
| `behavior_ledger` | Prevalence of each entity value across the events |
| `dhcp_leases` | IP to hostname leases |
| `asset_inventory` | Host owner, criticality, environment |
| `change_history` | Approved change windows |
| `identity_aliases` | Account aliases across identity systems |
| `sensor_health` | Log source gaps and drop rates |
| `edr_context` | `attribute`/`value` rows from the EDR sensor, when present |

Example:

```sql
SELECT id, timestamp, metadata_log_source, actor_user_name, process_cmd_line, message
FROM read_parquet('http://minio:9000/tracecat-triage-seed/nano-bench/<key>/events.parquet')
WHERE device_hostname = 'app-web-03'
ORDER BY timestamp
LIMIT 50
```

Cite events by their `id` column.

## Evaluate

After triage has finished:

```bash
uv run python -m scripts.triage_seed.evaluate --workspace <workspace-id> [--limit N]
```

It reads `case.verdict` from the case list and `confidence_bps` from
`GET /cases/{id}/triage`, then prints accuracy, precision, recall and a
per-scenario table.

- Ground truth `true_positive` expects `true_positive`; `benign` expects
  `benign`; anything else (`inconclusive`) is correct for `suspicious` or
  `unknown`.
- Precision and recall use `true_positive` as the positive class.
- Accuracy divides by all selected scenarios. A case that is missing, or whose
  triage is not `completed`, counts as wrong.

## Regenerating the fixtures

```bash
git clone https://github.com/nano-rs/nano-bench /tmp/nano-bench
uv run python -m scripts.triage_seed.build --source /tmp/nano-bench
```

The checked-in data was built from nano-bench commit
`ba775a4db22ae8f6c612e912bd645811fa06df3d`.
