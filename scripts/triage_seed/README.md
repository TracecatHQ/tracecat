# Triage seed (dev only)

Seed cases and eval sets for agentic case triage. Two datasets, picked with
`--dataset`:

- `nano-bench` (default): 36 synthetic scenarios ported from
  [nano-bench](https://github.com/nano-rs/nano-bench) (Apache-2.0, see
  `NOTICE`), checked in under `data/`.
- `socbench`: NetFlow eval units from
  [SOCBench](https://github.com/DeepTempo/socbench), downloaded at seed time.
  See [SOCBench dataset](#socbench-dataset).

- `lookalike`: 27 hand-written scenarios for measuring false alarms, checked in
  under `data_lookalike/`. See [Look-alike dataset](#look-alike-dataset).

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
uv run python -m scripts.triage_seed --workspace <workspace-id> --dataset socbench [--limit N] [--seed S]
```

1. Uploads the Parquet files to the dev MinIO bucket `tracecat-triage-seed`
   under `nano-bench/` or `socbench/` and makes that prefix anonymously
   readable.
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
| `--dataset` | `nano-bench` |
| `--limit` | nano-bench: all 36, in file order. socbench: 40, sampled |
| `--seed` | `0`; socbench sampling seed |
| `--attack-limit` | unset; socbench only. Attack units in the sample, spread over the attack types, the rest benign. Each unit gets a `tuning` or `held_out` split in the answer key. The eval run used `--limit 120 --attack-limit 30 --seed 0` |
| `--socbench-path` / `TRACECAT__SEED_SOCBENCH_PATH` | unset; a local `benchmark-v0.parquet` instead of the download |
| `TRACECAT__SEED_CACHE_DIR` | `~/.cache/tracecat-triage-seed`; the download and the built socbench seed |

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

## SOCBench dataset

`data/benchmark-v0.parquet` (757,641 NetFlow rows, 12 MB) is not committed. The
seed downloads it from socbench commit
`0718042a5ae1d653bbf749c0532e05ad67431e2c` and refuses a file whose SHA-256 is
not `6ce1b3f0d8aacdd08b083eeddd618db13554bad50c5d30cea356a4ac6dc33b0f`. For an
air-gapped machine, copy that file over and pass `--socbench-path`; the same
checksum applies.

The SOCBench repository is Apache-2.0 (see `NOTICE`). Its rows come from
third-party network captures (source names such as `malware_1_1` and
`normal-xdsl-linux`). The terms of those underlying captures were not
verified. Check them before using this data for anything beyond local
development, and do not redistribute the derived files.

### Eval units

One case per eval unit. The boundaries mirror
`socbench.index.assign_eval_units` at that commit, with its defaults:

- `host_egress`: a source IP that reaches 10 distinct destination IPs in any
  5-minute bucket (`floor(ts_start / 300)`) is an egress host. Every
  (source IP, bucket) of such a host is one unit, including its quiet buckets.
- `pair_timeline`: every other source IP gets one unit per
  (source IP, destination IP) pair, over the whole capture.
- A unit with more than 1,000 flows is split into consecutive chunks of 1,000,
  ordered by `ts_start`.

Labels never decide a boundary. This yields 17,371 units from the corpus
(15,942 `pair_timeline`, 1,429 `host_egress`): 16,023 benign, 910 port scan,
286 C&C, 150 `Attack` and 2 DDoS.

Differences from upstream:

- Ground truth is `malicious` when any flow in the unit has `Label=1`, otherwise
  `benign`. Upstream also has a `mixed` label below 80% malicious flows; here
  the fraction is only recorded in the manifest.
- The attack type is the `Attack` value with the most malicious flows in the
  unit. `DDoS` and `ddos` are merged.
- Unit IDs and the flow tie-break order are our own, so IDs do not match
  upstream's.
- Sampling is balanced over `benign` and the four attack types, not over
  upstream's unit type by label strata. Strata take turns, so a short stratum
  (`DDoS` has 2 units) hands its share to the others. Inside a stratum, unit
  types and source captures take turns. A smaller `--limit` is a prefix of a
  larger one for the same `--seed`.

### What the agent sees

- Title: `Network flow review: <src> to <dst>` or
  `Network egress review: <src> to <N> destinations`.
- Payload: host, peer, time window, flow, byte and packet counts and distinct
  destination counts in `payload.unmapped.netflow`; table URLs and an example
  query in `payload.unmapped.telemetry`.

| Table | Content |
| --- | --- |
| `flows` | Exactly the unit's flows |
| `context` | Other flows to or from the unit's source IP inside the unit's time window, thinned evenly to 2,000 rows |

Columns: `flow_id`, `timestamp`, `ts_start`, `src_ip`, `dst_ip`, `protocol`,
`src_port`, `dst_port`, `bytes_in`, `bytes_out`, `pkts_in`, `pkts_out`,
`tcp_flags`, `flow_duration_ms`, `sampling_rate`.

`Label`, `Attack` and `source` are not in the payload or the Parquet: the
export selects an allow-list of columns. Timestamps are shifted so every unit
starts at 2027-01-04T00:00:00Z, and `flow_id` restarts at 1 per unit, because
capture dates and row positions identify the capture.

The answer key is `ground_truth.json` in the cache directory
(`<cache>/socbench/<commit>/v1-seed<S>-n<N>/`), next to the built Parquet. It
records the label, attack type, per-attack flow counts, source captures, real
capture times and how many context flows are labelled malicious.

### Leakage that remains

- IP addresses are unchanged. Nearly every source address appears in a single
  capture (164 of 15,857 appear in more than one), and the captures are
  public, so an agent that recognises an address can infer the label.
- Unit size correlates with the label: 15,221 of the 16,023 benign units are a
  single flow, while scan units usually hold hundreds.
- A unit can be `benign` while its `context` table holds flows labelled
  malicious, because the label covers only the unit's own flows. The manifest's
  `context_malicious_flow_count` marks these cases.

## Look-alike dataset

`--dataset lookalike` seeds 20 benign cases that resemble attacks and 7 attacks
hidden in the same kinds of activity, all in one synthetic environment:
authorised scanners, backup and replication, administrator maintenance, CI
secrets, agent telemetry, penetration tests, patch orchestration, MFA resets
and bulk exports. Tables and columns match nano-bench.

- Every case carries unrelated background events on the same host or subnet,
  some mildly suspicious (failed admin logins, blocked web probes, a denied
  outbound SMB connection).
- A change ticket does not decide the label: 12 of the 20 benign cases have
  none, and 2 of the 7 malicious cases happen inside an approved window.
- `data_lookalike/ground_truth.json` adds `category`, `has_change_ticket` and a
  `rationale` naming the evidence that decides each case.
- `data_lookalike/cards.json` holds 11 workspace "known benign" hypothesis
  cards for this environment. They are created only with `--with-cards`, which
  needs the hypothesis card API (`POST /hypothesis-cards`).
- The scenarios are generated by `lookalike.py` from `lookalike_cases.py`:
  `uv run python -m scripts.triage_seed.lookalike` rewrites the same files.

## Evaluate

After triage has finished:

```bash
uv run python -m scripts.triage_seed.evaluate --workspace <workspace-id> [--limit N]
uv run python -m scripts.triage_seed.evaluate --workspace <workspace-id> --dataset socbench \
    [--limit N] [--seed S] [--malicious-threshold-bps 2500 5000 7500]
```

Pass the same `--dataset`, `--limit` and `--seed` as the seed. It reads
`case.verdict` from the case list and `p_malicious_bps` and `confidence_bps`
from `GET /cases/{id}/triage`, then prints:

1. Accuracy, precision, recall and a per-scenario table, from the stored
   verdicts, with:
   - the false-positive rate: cases called `true_positive` over the cases
     that are not malicious;
   - the always-escalate baseline: the accuracy of calling every case
     `true_positive`, which triage has to beat;
   - the Brier score: the mean squared error of the probability against the
     0/1 answer over triaged malicious and benign cases (lower is better;
     always answering 50% scores 0.25);
   - the share of benign cases triage left `unknown`;
   - the escalated view: escalation recall (malicious cases called
     `true_positive` over malicious cases), escalation precision and the
     benign cases escalated.
2. A calibration table: triaged cases grouped by the model's probability,
   with the fraction that is actually malicious next to the mean probability
   of the bucket.
3. One line per `--malicious-threshold-bps` value (default `2500 5000 7500`),
   with verdicts re-derived from the stored probabilities: malicious at or
   above the threshold, benign below. This compares cut-offs without
   re-running triage; it does not change the probabilities.

- Ground truth `true_positive` expects `true_positive`; `benign` expects
  `benign`; anything else (`inconclusive`) is correct only for `suspicious` or
  `unknown`, which triage no longer answers, so such scenarios score as wrong.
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

## Past case search

Seeding turns off the workspace's `search_past_cases` triage setting before it
creates cases. Eval cases are triaged side by side and share entities, so an
agent that could search past cases would read another case's verdict. Turn the
setting back on in the triage settings to use the workspace for anything else.
