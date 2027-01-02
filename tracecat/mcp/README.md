# Tracecat MCP Tools

This document lists the currently registered MCP tools in
`tracecat/mcp/server.py` (the functions decorated with `@mcp.tool()`).

Top-level list/search tools return a paginated object with:
`items`, `next_cursor`, `prev_cursor`, `has_more`, and `has_previous`.
Object-style authoring/context tools remain object responses and document their
own embedded collection truncation behavior below.

## Workflow tools

- `list_workspaces(limit=20, cursor=None)`
- `create_workflow(workspace_id, title, description="", definition_yaml=None)`
- `get_workflow(workspace_id, workflow_id, include_definition_yaml=False)`
- `list_workflow_actions(workspace_id, workflow_id)`
- `get_workflow_action(workspace_id, workflow_id, ref)`
- `get_workflow_graph(workspace_id, workflow_id)`
- `update_workflow(workspace_id, workflow_id, title=None, description=None, status=None, alias=None, error_handler=None, definition_yaml=None, update_mode="patch")`
- `edit_workflow(workspace_id, workflow_id, base_revision, patch_ops, validate_only=False)`
- `list_workflows(workspace_id, status=None, limit=50, search=None, cursor=None)`
- `list_workflow_tree(workspace_id, path="/", depth=1, include_workflows=True, limit=20, cursor=None)`
- `create_workflow_folder(workspace_id, path, parents=False)`
- `rename_workflow_folder(workspace_id, path, new_name)`
- `move_workflow_folder(workspace_id, path, destination_parent_path="/")`
- `delete_workflow_folder(workspace_id, path, recursive=False)`
- `move_workflows(workspace_id, workflow_ids, destination_path="/", dry_run=False)`
- `validate_workflow(workspace_id, workflow_id)`
- `publish_workflow(workspace_id, workflow_id)`
- `run_workflow(workspace_id, workflow_id, inputs=None, use_draft=True, version=None)`
- `rerun_workflow_execution(workspace_id, execution_id, use_draft=True, version=None, fixed_action_refs=None, rerun_from_ref=None, dry_run=False)`
- `list_workflow_action_runs(workspace_id, workflow_id, ref, limit=10)`
- `lock_workflow_action(workspace_id, workflow_id, ref, execution_id)`
- `list_workflow_executions(workspace_id, workflow_id, limit=20, cursor=None)`
- `search_workflow_executions(workspace_id, workflow_id=None, statuses=None, trigger_types=None, start_time_from=None, start_time_to=None, close_time_from=None, close_time_to=None, duration_gte_seconds=None, duration_lte_seconds=None, include_drafts=False, limit=20, cursor=None)` searches runs across every workflow in the workspace, newest first (for example, what failed in the last hour). Needs `workflow:read`.
- `list_workflow_versions(workspace_id, workflow_id)` lists a workflow's published versions (`version`, `created_at`, `is_current`), newest first. Needs `workflow:read`.
- `get_workflow_version(workspace_id, workflow_id, version)` reads one published version's `definition`. Read-only: versions cannot be restored over MCP.
- `validate_expression(workspace_id, expression)` checks the syntax of a bare expression or of every `${{ ... }}` template in a string, and flags unknown `FN.` functions. It does not check that referenced actions, secrets or variables exist; `validate_workflow` does.
- `list_workflows(..., tags=[...])` keeps workflows with any of the tag names from `list_workflow_tags`.
- `list_workflow_activity(workspace_id, workflow_id, limit=20, cursor=None)`
- `get_workflow_execution(workspace_id, execution_id, action_refs=None, include_results=True, run_id=None)`
- `get_execution_action_result(workspace_id, execution_id, action_ref, stream_id=None, max_bytes=65536, offset=0, run_id=None)`
- `cancel_workflow_execution(workspace_id, execution_id)`

### Workflow definition editing

- For existing workflow changes, prefer `edit_workflow`. If the latest
  `draft_document` and `draft_revision` are already in context, reuse them and
  send the smallest RFC 6902 JSON Patch that changes the intended fields. Call
  `get_workflow` only when the latest draft is missing, stale, or a revision
  conflict says the draft changed.
- On large workflows, avoid `get_workflow` entirely: `list_workflow_actions`
  returns the `draft_revision` plus one `{index, ref, action, depends_on, ...}`
  row per action, and `get_workflow_action` returns a single action with its
  layout entry.
- Address actions by ref in patch paths: `/definition/actions/@<ref>` (any
  suffix, e.g. `/definition/actions/@build_alert/args/url`) and
  `/layout/actions/@<ref>`. Each op resolves the ref against the document as
  it stands when that op runs, so earlier removes do not shift later paths.
  `add` to a bare `/definition/actions/@<ref>` appends a new action whose
  `ref` must match; `remove` deletes that action; an unknown ref fails the
  patch and lists the known refs. Numeric paths still work, but the server
  re-sorts actions by ref on save.
- Both `validate_only` and applied `edit_workflow` responses include
  `actions: [{index, ref}]` in post-save order, the resulting
  `draft_revision`, and `applied` (false for `validate_only`).
- `get_workflow`, `get_workflow_action`, and `list_workflow_actions` declare
  the workflow DSL parts of their results (`draft_document`, `action`,
  `layout`, `entrypoint`) as free-form objects in the output schema; the
  returned data is unchanged.
- Workflow tools do not echo `workspace_id`, `workflow_id`, or a prose
  `message`. `update_workflow` returns `{id, mode}`; the folder rename, move,
  and delete tools return `{folder_id, path}`; `move_workflows` returns
  `moved_workflows` (or `movable_workflows` for `dry_run`) and `errors`.
- Call `get_workflow_graph` before adding or editing `run_if`, `depends_on`,
  or joins. It returns a Mermaid `flowchart TD` with refs, action types, loops,
  joins, and conditions (no `args`), plus a per-action `gated_by` list of
  upstream refs whose `run_if` already guards that action.
- The canvas is auto-formatted after `create_workflow` with YAML, and after
  `edit_workflow` or `update_workflow` changes that add actions or change any
  `depends_on`. Supplied layout positions are ignored for those changes.
- Use `update_workflow` without `definition_yaml` for metadata-only updates.
- Use inline YAML on `create_workflow` and `update_workflow` only when creating
  a workflow from YAML or intentionally replacing/bulk-updating the definition.
  Inline YAML is supported up to the configured MCP input limit.
- `get_workflow(include_definition_yaml=True)` returns inline `definition_yaml`
  when the serialized workflow fits the configured MCP input limit; otherwise
  it returns `definition_transport="too_large"`.
- Template validation uploads and CSV exports still use separate staged blob
  transfer tools.

### Execution results

- `get_workflow_execution` inlines each event `result` only when its JSON is
  short and otherwise returns a cut-off `result_truncated` preview. Pass
  `action_refs` to keep only those actions (the synthetic
  `__workflow_trigger__`, `__workflow_completed__`, and `__workflow_failure__`
  events are always kept) and `include_results=False` for a status-and-timing
  timeline with no result payloads.
- `get_execution_action_result` returns one action's complete result as JSON
  text in byte windows (`result`, `total_bytes`, `offset`, `truncated`,
  `next_offset`; `max_bytes` is capped at 1 MiB). Results the engine offloaded
  to blob storage are dereferenced server-side. When a ref ran in several
  streams (scatter items), pass `stream_id`; the error lists the available ids.
- Both tools read the latest run by default. A reset keeps the execution ID
  and starts a new run, so pass `run_id` to read an earlier attempt.
- `cancel_workflow_execution` requests graceful cancellation and needs the
  `workflow:terminate` scope. It returns once the request is sent; call
  `get_workflow_execution` to confirm the run closed as `CANCELED`. Cancelling
  a run that already finished does nothing.

## Workspace settings tools

- `update_workspace_attachment_types(workspace_id, allowed_extensions=None, allowed_mime_types=None)`
- `update_workspace_default_views(workspace_id, default_case_view_id=None, default_run_view_id=None, default_session_view_id=None)`

Each list replaces the workspace allowlist for case attachments, and an empty
list restores the system defaults. Call it with no lists to read the current
and effective values. Writes need the `workspace:update` scope.

## LLM provider key tools

- `list_agent_provider_keys(org_id=None, provider=None, limit=20, cursor=None)`
- `rename_agent_provider_key(key_id, name, org_id=None)`
- `create_workload_identity_agent_provider_key(provider, name, settings, org_id=None)`
- `update_workload_identity_agent_provider_key(key_id, settings, org_id=None)`
- `list_agent_provider_key_bindings(org_id=None, key_id=None, preset_id=None, workspace_id=None, limit=20, cursor=None)`
- `create_agent_provider_key_binding(workspace_id, key_id=None, provider=None, preset_id=None, org_id=None)`
- `delete_agent_provider_key_binding(binding_id, org_id=None)`

Named organization keys per provider, bound to a workspace or to one agent
preset in it; each target holds one binding per provider. MCP never accepts or
returns secret key values: create API keys and set their values through the
Tracecat API, and responses list field names only. Workload identity keys store
federation settings and no secret, so MCP creates them and replaces their
settings in place; the create response names the issuer and subject the
provider must trust. A binding created with `provider` and no `key_id` blocks
the organization's default credentials for that provider on its target, so
agents there running catalog models need a bound key; delete it to allow them
again. Models not selected from the catalog never use the default credentials. Reads need `agent:read`; writes need organization-level
`agent:update`. Deleting a preset removes its bindings. There is no delete-key
tool.

## Platform tools

- `get_platform_version(workspace_id)`

Read-only. Returns the running Tracecat deployment's `version`, `commit`, and
`built_at` (the same payload as `GET /version`). Needs access to the given
workspace, checked the same way as the other workspace tools, and no extra
scope.

## Organization limit tools

- `get_concurrency_limits(org_id=None)`

Read-only. Returns each per-organization concurrency limit (`limit` null means
unlimited) with its observed usage (`in_use` null means unknown, not zero).
Needs the `org:read` scope. There is no write tool: the platform sets limits.

## Action discovery and templates

- `list_actions(workspace_id, search=None, namespace=None, limit=50, cursor=None)`
- `get_action(workspace_id, action_name)`
- `prepare_template_file_upload(workspace_id, relative_path)`
- `validate_template_action(workspace_id, artifact_id, check_db=False)`

An organization's own action is used instead of a built-in one with the same
name, except in `core.*` and `ai.*`. `list_actions` and `get_action` mark it
with `replaces_builtin: true`.

## Webhook and case trigger tools

- `get_webhook(workspace_id, workflow_id)`
- `update_webhook(workspace_id, workflow_id, status=None, methods=None, entrypoint_ref=None, allowlisted_cidrs=None, include_headers=None)`
- `get_case_trigger(workspace_id, workflow_id)`
- `update_case_trigger(workspace_id, workflow_id, status=None, event_types=None, tag_filters=None)`

`get_case_trigger` needs `workflow:read` and `update_case_trigger` needs
`workflow:update`, the scopes of the `/workflows/{id}/case-trigger` routes.
Unlike the route, `update_case_trigger` creates tag refs that don't exist yet.
`edit_workflow` needs `workflow:update`, as `PUT /workflows/{id}/draft` does.
`update_case_trigger` changes only the arguments passed: a status-only call keeps
the event types and tag filters, and an empty list clears that setting.

## Form tools

These need the `forms` entitlement, plus scopes:
`list_forms` needs `form:read`; `get_form` needs `form:read` and one of
`form:update` or `form:submission:read`, and reports a form it hides as not
found; `update_form` needs `form:read` and `form:update`, and `form:create`
when it creates the form.

- `list_forms(workspace_id, limit=..., cursor=None)`
- `get_form(workspace_id, form_id)`
- `update_form(workspace_id, workflow_id, status=None, config=None)`

`update_form` creates the form if the workflow has none. `config` replaces the
stored config whole. Submissions are not exposed over MCP. `list_forms` returns
summaries; `get_form` adds the config, issues, URL, counts and timestamps.

## Trigger tools

The event source tools need the `object_triggers` entitlement. The trigger
tools are open to every plan; reading, creating or changing a trigger needs its
kind's entitlement (`object_triggers` for `object_storage`, `case_addons` for
`case_trigger`, `table_triggers` for `table`, none for `schedule` and `webhook`), and `list_triggers` leaves out the kinds the plan
lacks and counts them in `locked` (kind, entitlement, count). A `schedule` trigger also needs `schedule:read` to be read or listed,
a `webhook` trigger needs `workflow:read` (its `url` holds the webhook secret, as
in `get_webhook`), and a `case_trigger` trigger needs `workflow:read` too (as in
`get_case_trigger`). A `table` trigger needs `table:read`; it fires once per
inserted or updated row of its table that matches its `filter` (the table
query filter language over column names), delivering `{"operation": "insert" | "update", "row": {...}, "previous": {...} | null}`
to each target. `previous` is the pre-write row on updates, and `null` on
inserts and on an upsert that updates a row another write inserted at the same
moment. Its table is fixed after create, and
`filter_error` is set when a column the filter uses was deleted or no longer
fits, in which case it matches no rows. Forms are not triggers and `list_triggers` does not list
them; `list_forms` does. Workspace Git sync carries `table` and `object_storage`
triggers and their bindings as `triggers/*.yml`, and event sources as
`event_sources/*.yml` (never their endpoint URL or token); the MCP server has no
Git sync tools, so push and pull them from the Git sync page (its docs list the
scopes a push and a pull need), and manage them here with the trigger and event source tools. `list_triggers` also filters by `status` and by
`search` (part of the name, any case), sorts by `order_by` (`created_at`,
the default, newest first; `name`, any case; `kind`; `status`) in direction
`sort` (`asc`/`desc`; default `desc` for `created_at` and `asc` otherwise;
ties stay newest first, and a cursor only continues its
own sort), and returns `counts`: the workspace's listable triggers per kind,
ignoring every filter. Each binding returned by `list_triggers`, `get_trigger`,
`create_trigger`, `update_trigger`, `create_trigger_binding`, and
`update_trigger_binding` carries `health` (`ok` or `cannot_start`) and a
plain-language `health_reason` when the target cannot start (an unpublished or
invalid workflow definition, or a deleted workflow or agent preset). Binding an
unpublished workflow still succeeds and returns `health: "cannot_start"` with
the warning in `health_reason`. `list_event_sources` and `list_triggers` return
summaries: `get_event_source` adds `endpoint_url`, `subscription_ref`,
`provisioning_error` and timestamps, and `get_trigger` adds each binding's
`trigger_id`, `instruction` and timestamps and the trigger's own timestamps.
Results of these tools leave null fields out.
Scopes: list and get tools need `trigger:read`; `create_event_source` and
`create_trigger` need `trigger:create`; the update tools and
`create_trigger_binding` need `trigger:update`. Connecting or arming a target
also needs `workflow:execute` or `agent:execute` for that target (and
`table:read` for a `table` trigger's binding, or `case:read` for a
`case_trigger` binding, since each event reaches the target): creating a
binding, turning a binding online, or changing an agent binding's instruction.
Updating a trigger or event source (including switching it online or offline)
needs only `trigger:update`, except for kinds written through their own
resource (`schedule`, `webhook`, `case_trigger`), which also need that
resource's update scope (and `case:read` when turning online or widening a
`case_trigger` with extra targets), and `table` triggers, which need
`table:read` for any change. `endpoint_url` is absent
for callers without `trigger:update`.
An `aws_sns` source config may carry `bucket` (a bucket name or ARN, stored as
the name): the source then refuses events for any other bucket. Leave it out of
an update's config to clear it; changing it does not reset the subscription.
The pin checks only the bucket name written in each message; it is not an
ownership check. The topic policy's `aws:SourceArn` and `aws:SourceAccount`
conditions remain the ownership controls.
An `aws_sns_managed` source config holds `bucket`, `aws_account_id` and
`region`: Tracecat creates an SNS topic in that region that only that bucket in
that account can publish to, and subscribes it itself, so `endpoint_url` is
always absent. `provisioning_status` moves from `pending` to `ready` (or
`failed`), and `config.topic_arn` is then the topic the bucket's owner points
the bucket's S3 event notification at. `get_managed_sns_settings` says whether
the deployment allows the kind and in which regions. The region cannot change;
a new bucket or account ID sends the source back to `pending` while Tracecat
updates the topic policy, and the same config sent to a `failed` source
retries.

- `list_event_sources(workspace_id, limit=..., cursor=None)`
- `get_event_source(workspace_id, source_id)`
- `create_event_source(workspace_id, name, config, status="offline")`
- `update_event_source(workspace_id, source_id, name=None, config=None, status=None)`
- `get_managed_sns_settings(workspace_id)`
- `list_triggers(workspace_id, kind=None, source_id=None, workflow_id=None, agent_preset_id=None, status=None, search=None, order_by="created_at", sort=None, limit=..., cursor=None)`
- `get_trigger(workspace_id, trigger_id)`
- `create_trigger(workspace_id, name, config, status=None)`
- `update_trigger(workspace_id, trigger_id, name=None, config=None, status=None)`
- `create_trigger_binding(workspace_id, trigger_id, target, status="online")`
- `update_trigger_binding(workspace_id, trigger_id, binding_id, status=None, instruction=None)`
- `list_trigger_runs(workspace_id, trigger_id, status=None, workflow_id=None, target_type=None, limit=..., cursor=None)`
- `list_trigger_stopped_events(workspace_id, trigger_id, limit=..., cursor=None)`
- `get_trigger_run_origin(workspace_id, wf_exec_id=None, session_id=None)`

A run a trigger starts carries the trigger's ID in the `TracecatTriggerId`
search attribute: object storage triggers' workflow and agent runs, and
webhooks and case triggers that have a trigger row. A schedule's own runs need
no link: Temporal stamps every run a schedule's action starts with its built-in
`TemporalScheduledById`, so a schedule trigger lists all its runs, older ones
included (workflow runs only, `workflow:read`, unless it has an agent target).
A schedule with other targets starts every target, its own workflow included,
through a starter workflow, and those runs carry `TracecatTriggerId` instead;
the list reads both. `list_trigger_runs` reads those runs (root runs only); workflow runs also
need `workflow:read` and agent runs `agent:read`. Its filters only narrow
that: `status` (a list of run states), `workflow_id` (that workflow's runs, so
no agent runs) and `target_type` (`workflow` or `agent`). A run doesn't record
which agent target started it, so agent runs filter as one group. `list_trigger_stopped_events`
lists an `object_storage` trigger's events (or a `webhook` trigger's requests,
with wait mode off) that hit the attempt cap, with the
redacted error and never the event; it also needs `workflow:read` and `agent:read`. `get_trigger_run_origin` goes the other
way, from a run (`workflow:read`) or an agent session (`agent:read`) to its
trigger: it resolves both built-in trigger kinds and installed trigger
extension kinds (with their entitlement and read-scope checks), returning
`trigger_id`, `name`, `kind`, and `deleted`. A null `name`/`kind` does not by
itself mean the trigger was deleted (an existing row of an uninstalled kind
returns `name: null`, `kind: null`, `deleted: false`); consumers should check
`deleted: true` to confirm deletion.

An event source is an inbound feed (kind `aws_sns`: a customer SNS topic; kind
`aws_sns_managed`: an SNS topic Tracecat owns for one S3 bucket). A
trigger is a rule over a source's events (kind `object_storage`), a workflow
schedule (kind `schedule`), a workflow's webhook (kind `webhook`) or a
workflow's case trigger (kind `case_trigger`). A binding starts a workflow or an agent preset for
each matching event. Each `config` is discriminated by `kind`. There are no
delete tools: take a source, trigger or binding offline instead. The API
deletes event sources, triggers and bindings.

A `schedule` trigger is the same schedule a workflow's `schedules` holds, so a
schedule made either way shows in both. Creating one needs `schedule:create`,
`schedule:read` and `workflow:execute` and binds it to its workflow. Renaming
it or updating its config or status needs `schedule:update` (which grants
`schedule:read`) on top of `trigger:update`, and a config replaces every
schedule setting.
It always starts its own workflow, and that binding cannot change. With the
`trigger_targets` plan feature, `create_trigger_binding` adds other workflows
and agents; each online target starts once per fire, an agent with the scheduled
time and the schedule's inputs as data. A workflow edit or Git sync that leaves
such a schedule's settings unchanged keeps it, with its ID and targets. Without
the feature its other targets stop (its own workflow keeps running) and start
again when it is back; `create_trigger_binding` and `update_trigger_binding`
refuse every change except taking another target offline.

A `webhook` trigger is the webhook `get_webhook` and `update_webhook` show and
change, so a change made either way shows in both. Every workflow has one
webhook; it is listed as a trigger once it has been turned on (or made a
trigger with `create_trigger`), and stays listed when it goes offline.
Creating one makes the workflow's existing webhook a trigger with the
methods, allowlist and header setting given (settings left out keep their
saved values, and the webhook keeps its on/off status unless `status` is
passed); its URL does not change. That needs `workflow:update` and
`workflow:execute`. Renaming it or updating its config or status needs
`workflow:update` on top of `trigger:update`, and a config sets only the
settings it names. The API key stays
on the workflow's webhook.

Its config's `awaitable` is wait mode, on by default and on for every
existing webhook: the webhook starts its own workflow only, and its `/wait`
and `/draft` URLs work. Other targets are refused until it is off. Turning it
off needs the `trigger_targets` plan feature (and is refused for a managed
workflow's webhook, which keeps it on); then each request starts every
online binding, workflows and agents alike, `/wait` and `/draft` answer 409,
and the response lists each target's run (`started`, `queued` for a start
the dispatcher retries, or `dropped`). A workflow gets the same input as a
webhook run today; an agent gets the request body only, as data. Turning wait
mode back on needs the own workflow to be the only binding. The own
workflow's binding cannot be changed or removed. Wait mode is set only here,
not through `update_webhook`, and `get_webhook` shows it.

A `case_trigger` trigger is the case trigger `get_case_trigger` and
`update_case_trigger` show and change, the same way as a webhook: every
workflow has one, it is listed once it has been turned on (or made a trigger
with `create_trigger`), and it stays listed when it goes offline. A config sets
only the `event_types` and `tag_filters` it names, and the case trigger keeps
its on/off status unless `status` is passed. Online needs at least one event
type and a published workflow. Creating it, and renaming it or updating its
config or status, need `workflow:update` on top of `trigger:create` or
`trigger:update` (creating also `workflow:execute`), and the `case_addons`
feature; they refuse a managed workflow, as `update_case_trigger` does. Its
own workflow's binding cannot be changed or removed. With the
`trigger_targets` plan feature, `create_trigger_binding` adds other workflows
and agents (also needing `case:read`, since each case event reaches the
target), and each matching case event starts every online binding once
(an agent gets the event as data in its first message). Without it, only the
own workflow starts.

`create_trigger` with a `case_trigger` config that leaves out `workflow_id`
makes a case trigger with no workflow of its own: it starts only the
bindings added to it, and its events and tag allowlist are set with
`create_trigger` and `update_trigger`. It needs `workflow:read`,
`case_addons` and `trigger_targets`, not `workflow:update`. It goes online
with at least one event type and `trigger_targets`; there is no workflow to
publish.
Changes made by a workflow run or agent that a case trigger started carry the
trigger chain: triggers already in the chain do not re-fire, and chaining stops
once the chain reaches the maximum length (10).

## Workflow tag tools

- `list_workflow_tags(workspace_id, limit=20, cursor=None)`
- `create_workflow_tag(workspace_id, name, color=None)`
- `update_workflow_tag(workspace_id, tag_id, name=None, color=None)`
- `delete_workflow_tag(workspace_id, tag_id)`
- `list_tags_for_workflow(workspace_id, workflow_id, limit=20, cursor=None)`
- `add_workflow_tag(workspace_id, workflow_id, tag_id)`
- `remove_workflow_tag(workspace_id, workflow_id, tag_id)`

## Case search

- `aggregate_cases(workspace_id, group_by, aggs=None, filters=None, min_count=None, order_by=None, sort=None, limit=100)` counts and summarizes cases by group in one query (up to 3 `group_by` fields with optional time `bucket`, up to 8 `aggs`: `count`, `count_distinct`, `sum`, `mean`, `median`, `min`, `max`). `filters` is the same tree as `search_cases`. Returns `groups` and `truncated`. Needs `case:read`.
- `update_cases(workspace_id, case_ids, status=None, priority=None, severity=None, verdict=None, assignee_id=None, fields=None, dropdown_values=None)` applies one change to up to 1000 cases and returns a per-case `results` list with `succeeded` and `failed` counts. Use `update_case` for summary, description, payload and tags. Needs `case:update`.
- `list_workspace_members(workspace_id, search=None)` lists workspace members (`user_id`, `email`, names, `role_name`, `via_group`, `mfa_enabled`); `mfa_enabled` is null unless you can manage workspace members. Needs `workspace:member:read`.
- `list_workspace_assignees(workspace_id, search=None, limit=20, cursor=None)` pages through active users assignable to cases and tasks (`user_id`, `email`, `first_name`, `last_name`), including workspace members and org owners/admins without a direct workspace role. Use `user_id` as `assignee_id`. Needs `workspace:member:read`.
- `search_cases(..., search_mode="full_text", cap_broad_matches=True, include_count=False)` ranks only the 10,000 newest matches when a keyword matches more cases than that, in relevance order. Broad keywords then return in milliseconds instead of seconds at large case counts, but older matches are left out. Pass `order_by` (for example `created_at`) to page through every match, and pass the flag again with each cursor. `include_count`'s `total_estimate` stays exact, so it still reads every match.
- `search_cases(..., include_durations=True, duration_definition_ids=[...])` computes only those duration definitions for each case; omit `duration_definition_ids` to compute every definition. Durations need the case add-ons entitlement: without it, `include_durations=True` returns no durations. Durations are computed from case events on each call, so asking for fewer definitions is cheaper. Each case has one duration per definition, in definition order (oldest first); a duration's `id` and `definition_id` are both its definition's ID.

## Case verdict

- `create_case(..., verdict=None)` and `update_case(..., verdict=None)` take an OCSF Incident Finding verdict: `unknown`, `false_positive`, `true_positive`, `disregard`, `suspicious`, `benign`, or `test`. Cases have no verdict until one is set; pass `verdict="none"` to `update_case` to clear it. If `create_case` is given an `assignee_id` that cannot be assigned in the workspace, it still creates the case unassigned (`assignee_id` is null and `message` notes it couldn't be assigned); `update_case` and task writes still reject unassignable assignees.
- Remove the retired `case_type` argument from saved `create_case` calls.
- `get_case` returns a lean case: each of `fields` has `name`, `type` and `value` (`list_case_fields` has the definitions), each tag has `id`, `ref` and `name`, and `assignee` has `id`, `email`, `first_name`, `last_name`, `role` and `is_active`. `update_case(..., tags=[...])` replaces the case's tags, and checks that every tag exists before changing anything unless `create_missing_tags` is set.
- `search_cases(filters=...)` and `order_by="verdict"` filter and sort by verdict. Use `{"field": "verdict", "op": "is_null"}` for cases without a verdict.
- `search_cases(..., exclude_tags=[...], exclude_assignee_id=[...], exclude_dropdown=[...], created_time_of_day={"start": "09:00", "end": "17:00", "timezone": "America/New_York"})` excludes matching tags, assignees (including `"me"` or `"unassigned"`), or dropdown options (keeping untagged/unassigned/unset cases unless explicitly excluded), and filters cases by daily local creation time of day (supporting overnight ranges where `start > end`).

## Case triage tools

- `get_case_triage(workspace_id, case_id)` (`case:read`) returns the case's triage, or null when it was never queued: status, `triage_class` (the agent's pick), `triage_verdict` (the case verdict saved for it), `needs_review` (what the run decided; it stays true after a review), `human_decided_by` and `human_decided_at` (who first decided the case and when; null until a person has), `verdict_mapping` (the cut-offs and needs-review set used), `closed_outside_auto_close`, `p_malicious_bps`, `confidence_bps`, `summary`, `recommended_actions`, `entities`, `usage` (the run's input, cached input, cache write and output tokens), the hypotheses and `tool_calls`, every tool call of the run in order with its short id `ref` (`c1`, `c2`, ...), `tool_kind` (`registry_action`, `mcp_tool`, `internal`, or `builtin` for the agent's own shell and file tools), `cited` and `citable` (false for the case context, schema lookups, past-case searches, tools that write, and file reads). A call made inside a subagent has `subagent_type` and, once the `Agent` call that started it has finished, that call's id as `parent_ref`. Each hypothesis cites the calls that support or refute it with the stored query or input (`input.label`, `input.value`), the model's `question` and `result_summary`, and the highlighted result values. `verdict_supported` says whether a cited call to an outside system backs the verdict, `injection_signals` lists prompt-injection patterns found in the case or a tool result (either one stops auto-close), `uncited_citable_calls` counts evidence calls the answer left out, `answer_stale` is true when the latest run failed and an earlier answer is shown, `reopened` when a later run found a case malicious after triage had closed it, and `correction_turns` and `answer_rejected` describe the latest run's final answer.
- `get_case_triage_tool_call(workspace_id, case_id, tool_call_id)` (`case:read`) returns one call with its stored `arguments` and `result`. Both are capped with their structure kept, and credentials in them are masked; `arguments_truncated` and `result_truncated` say when they were cut. Table rows come back in the tool's column order (`result_columns`).
- `add_case_hypothesis(workspace_id, case_id, title, kind, statement="", mitre_tactic=None, mitre_technique=None)` (`case:update`) adds an analyst hypothesis and queues a triage run whose answer must mark it supported, refuted or inconclusive. Returns `id` and `triage_queued`. The run is queued only for a caller who also has `agent:execute`; otherwise the hypothesis is saved and the case's next run answers it.
- `get_case_triage_settings(workspace_id)` (`workspace:read`) and `update_case_triage_settings(workspace_id, params)` (`workspace:update`) read and change the triage agent preset, `retriage_on_payload_change`, `search_past_cases` (whether the triage agent may look up earlier triaged cases in the workspace as leads), `search_knowledge_enabled` (whether the triage agent may search the workspace's knowledge entries for leads), `auto_close_rules`, `prompt_template`, the verdict cut-offs `malicious_min_confidence_bps` and `benign_min_confidence_bps` (5000-10000, default 9000) and `needs_review_verdicts`. `auto_close_rules` replaces the whole list. The agent picks malicious or benign; a malicious pick at or above its cut-off is saved as `true_positive`, below it as `suspicious`; a benign pick at or above its cut-off as `benign`, below it as `unknown`; a pick without evidence as `unknown`. `needs_review_verdicts` (default `suspicious`, `unknown`) are the saved verdicts an analyst must look at: only those four verdicts, always including `unknown`, and never one an auto-close rule targets (an update that breaks this is refused, naming the rule). A needs-review case is never auto-closed. Changed settings apply to later runs; saved verdicts are not rewritten. `prompt_template` is the message a triage run opens with: text with `${{ name }}` expressions limited to those the read returns in `prompt_expressions`; null resets it to `default_prompt_template`.
- `get_case_triage_eval_metrics(workspace_id, start=None, end=None)` (`case:read`) compares the agent's malicious-or-benign picks (`triage_class`, not the saved verdict, so a cut-off never moves them) with the analysts' final verdicts: accuracy, precision, recall, escalation, override and auto-close rates, Brier score and median agent time to verdict. It also counts saved verdicts (`confirmed`, `needs_review` with its rate and how reviewed needs-review cases ended, `closed_benign`) and gives the median analyst time to verdict (from the agent's first verdict to the first time a person directly changed the verdict or closed the case), overall and split by needs review.
- Knowledge entries are what a workspace knows, for any domain (security or IT): a `fact` about its environment or a recurring `pattern`, each with a `signal` (`expected` or `concerning`), a Markdown `body`, typed `entities` (`{type, value}`), `alternatives` to rule out, and a typed `classification` (`attack`, `d3fend`, `cve`). `list_knowledge_entries(workspace_id, search=None, technique=None, tactic=None, kind=None, signal=None, level=None, source=None, status=None, limit=..., cursor=None)` and `get_knowledge_entry(workspace_id, knowledge_entry_id)` (by slug or UUID) need `knowledge:read`. `list_knowledge_entry_cases(workspace_id, knowledge_entry_id, limit=..., cursor=None)` lists the cases whose triage followed an entry, newest case first, and needs `knowledge:read` and `case:read`. `technique` reads `classification.attack`, and a parent ID such as `T1059` also matches its sub-techniques; `tactic` is derived from the techniques. Each entry reports `tactics`, `expired` (past `valid_until`), `usage_count` and `last_used_at` (triage hypotheses that followed it), and `warnings` (prompt-injection patterns found in its text). `create_knowledge_entry(workspace_id, entry)` (`knowledge:create`), `update_knowledge_entry(workspace_id, knowledge_entry_id, updates)` (`knowledge:update`) and `delete_knowledge_entry(workspace_id, knowledge_entry_id)` (`knowledge:delete`) manage custom entries (`source="custom"`); built-in entries (`source="builtin"`, slug prefix `tc_`) ship in the built-in content pack and are read-only. Entity types are named after OCSF observable types: `hostname`, `ip_address`, `subnet`, `mac_address`, `user_name`, `email_address`, `url_string`, `file_name`, `hash`, `process_name`, `command_line`, `resource_uid` (AWS ARN, Azure resource ID, GCP resource name), `account_uid` (AWS account ID, Azure subscription ID, GCP project ID), `group_name`, `http_user_agent`, `registry_key_path`, `fingerprint` (JA3, JA4 and similar), `message_uid` (email Message-ID), `other`, plus `domain`, a Tracecat extension (OCSF has no DNS domain observable). Entities are stored in canonical form and matched exactly by type: an `ip_address` also matches a `subnet` that contains it, a `hostname` or `domain` also matches a leading `*.` wildcard above it (never the apex), and a `resource_uid` also matches a stored prefix ending in `*` (`arn:aws:iam::123456789012:role/ci-*` matches `role/ci-deploy`, not `role/cix`). Canonical forms: URLs get a lowercase scheme and host, an IDNA host and no default port, with the path and query kept as written; MAC addresses become lowercase colon form; registry hives are spelled out (`HKLM` is `hkey_local_machine`) and the path casefolded; hashes are lowercase hex; `resource_uid`, `command_line`, `http_user_agent` and `message_uid` stay case-sensitive; the rest are casefolded. Over-broad entities (`0.0.0.0/0`, IPv4 shorter than /8, IPv6 shorter than /32, `*.com`, a resource prefix that does not name an account, subscription or project and something under it, such as `arn:aws:*`, values under 3 characters) are rejected. Set `status` to `archived` to stop showing an entry to agents. The triage agent reads entries as leads to verify, never as evidence.

There are no tools to delete a case hypothesis or a triage run.

## Case closure requirements

- `get_case_closure_requirements(workspace_id)` reads everything a case needs before it can be closed or resolved: built-in `properties`, custom `fields` (by name) and `dropdowns` (by ref). Requires `workspace:read`, `case:read` and the case add-ons entitlement.
- `update_case_closure_requirements(workspace_id, properties, fields, dropdowns)` replaces each list you pass; `[]` clears it and an omitted list is unchanged. The update is all-or-nothing. Pass `properties=["verdict"]` to require Verdict. Requires the same as the read, plus `workspace:update` for `properties` and `case:update` for `fields` or `dropdowns`.
- With the case add-ons entitlement, `update_case` and `update_cases` enforce the requirements when a case moves to `closed` or `resolved`. Pass `verdict="true_positive"` with the status to supply a required verdict. If a value is missing, the single-case error or bulk `results[].error` reports `closure_requirements_not_met`; `missing_properties` lists built-in properties such as `verdict`.

## Case activity

- Response runs, pre-response checks, post-response checks, and revert attempts on a case each record a dispatch and a separate outcome. Both identify the response action and execution; post-checks and reverts also identify the source execution and Temporal run, and reverts record the attempt number. The outcome records Temporal start and finish times when available; `start_unconfirmed` means Temporal never confirmed the start within the reconciliation window. These events do not change the state returned by `get_case_state_at`.

- `list_case_events(workspace_id, case_id)` needs `case:read` and returns each event's `actor`. `actor_type` is `user`, `agent` (a Tracecat agent session or an external MCP client), `service_account` or `system` for every change recorded since actors were tracked; older events read as `user` when they had a `user_id` (even if a workflow or agent made them), otherwise `unknown`, with `via` `workflow` and `wf_exec_id` when they recorded a run. `via` says how the actor made the change: `workflow` (a workflow action running as the actor: its user, the service account that started it, or `system`), `mcp`, or null for directly. Each actor also has `actor_id` (the user, the service account, or for a Tracecat agent its session; omitted for `system` and for MCP clients, which have no session), `actor_name` (the agent's preset name or, for the session's owner, its session title, or the service account name; null without `agent:read` or service account read access), `on_behalf_of_user_id` (the person an agent acted for), and, where known, `wf_id`, `wf_title` (null without `workflow:read`), `wf_exec_id` (the run the change was made via, or for agents the run that started the session), `agent_preset_id`, `agent_preset_version_id` and `tool_call_id`. `users` includes user actors and the people agents acted for. Events carry both sides of a change: `case_created` has a `snapshot` of the new case; `case_updated` (summary) has `old` and `new`; `description_changed` and `case_updated` have the `version_id` they wrote (and `restored_from_version_id` for a restore; read the version for the description text); `payload_changed` has a JSON Patch (RFC 6902) `patch`; `task_updated` lists title, description and action input `changes`; and `duration_changed` has the `old` and `new` duration record. Comment text is not in events. Deleting a tag, dropdown or custom field definition records the removed value on each case that had it. Events recorded before these fields existed may lack `snapshot` (older `case_created` events), `version_id` or `patch`, and a large `snapshot` payload or `patch` reads as a truncation stub (`{"truncated": true, "sha256": ..., "bytes": ...}`). A deleted case's events stay readable by its ID and end with a `case_deleted` event holding the case's last `snapshot`. Events are newest first, and `actor` and `overridden_by` leave out the keys that are not set.
- Changes made through this MCP server are recorded as an `agent` with no session, `via` `mcp`, on behalf of the signed-in user, because an AI client usually chose the values.
- Each event also has `overridden_by` (the first person who later changed one of the values an agent's or a workflow's event set, directly) and `is_override` (true on that person's event).
- `get_case_state_at(workspace_id, case_id, at=None)` rebuilds a case as it was at `at` (default now, by the database clock), from the snapshot taken when it was created plus each later recorded change up to then, in order: fixed fields, payload, custom `fields`, `tags` (`id` and `ref`) and `dropdowns` (by definition ID, with `ref` and `option_id`). Tags and dropdowns are matched by ID, so a rename doesn't split one in two; each carries the ref recorded when it was last set. Custom fields are matched by name and field renames are not recorded, so a field renamed since keeps its old name in the result. Comments, tasks and attachments are not part of the state. A case deleted by `at` has `deleted` true and its last state; deleted cases work by ID. It fails for a case created after `at`, and for cases created before change lines were recorded (their history can't be rebuilt). Needs `case:read`.

## Overrides

- `list_overrides(workspace_id, case_id=None, table_id=None, row_id=None, agent_preset_version_id=None, since=None, until=None, limit=20, cursor=None)`
- An override is a person's direct change (not through a workflow or an MCP client) to a case field or table row value that an agent (MCP clients included) or a workflow set. The person's change must replace the agent's or workflow's value directly, meaning it is the next change to that field or column; changing your own or another person's value is not one. Time does not matter: it counts however long after. A value an agent or a workflow created a case with counts too: the fixed fields it set (not the status, which moving a case along is progress, not the payload, not one left empty, and not a priority or severity left at `unknown`) and the custom fields it passed with a non-null value. Deleting a case is not an override.
- Items are newest first. Each has `kind` (`case` or `table_row`), `case_id` and `field_key`, or `table_id`, `row_id` and `columns`; the person's change (`old`, `new`, `created_at`, `actor`); and `overridden`, the replaced change (`old`, `value`, `created_at`, `actor`). `users` holds the people the actors name. A table row change that replaces several earlier changes at once (one per column) overrides the most recent automated one, and `columns` lists the columns whose previous change that was; if two different automated changes are replaced, only the most recent is listed.
- `agent_preset_version_id` filters by the preset version of the agent that made the replaced change; `since` and `until` filter by the time of the person's change; a time without a zone is UTC.
- `export_overrides(workspace_id, case_id=None, table_id=None, row_id=None, agent_preset_version_id=None, since=None, until=None, limit=20, cursor=None)` returns the same overrides as flat records for feedback and evaluation datasets, one page at a time: `before_value` (before the agent's change), `agent_value`, `human_value` (for table rows, only the overridden `columns`), both times, the agent's preset, preset version, session, tool call and run, an app-relative `transcript_url` to the agent session (absent for MCP clients and workflows, which have none), and `human_user_id`. For a change made via a workflow, `agent_actor_type` is whoever the workflow ran as and `agent_via` is `workflow`. `GET /overrides/export` streams the same records as NDJSON, up to 50,000 per request; an export cut short (at that cap, or when a later page fails) ends with `{"_export": {"complete": false, "next_cursor": "..."}}`, and passing `cursor=<next_cursor>` with the same filters reads the rest. A complete export has no such line.
- Case overrides need `case:read` and table row overrides `table:read`. Without one, that kind is left out, but filtering by `case_id` or `table_id` without its scope fails. `case_id` and `table_id` can't be combined, and `row_id` needs `table_id`.

## Sub-case tools

- `search_cases(..., parent_id=None, hierarchy="all")` lists a parent's sub-cases with `parent_id`, or only top-level cases with `hierarchy="top_level"`
- `create_case(..., parent_id=None)` creates the case as a sub-case of a top-level case
- `set_case_parent(workspace_id, case_ids, parent_id)` groups cases under a top-level parent case
- `clear_case_parent(workspace_id, case_ids)` returns sub-cases to the top level

Notes:

- `get_case` and `search_cases` return `parent` and `num_sub_cases` on every case. `search_cases` items carry `assignee`, `tags`, `dropdown_values`, `rows`, `durations`, and `parent` as free-form objects with every field of the backend record; an unknown `status`, `priority`, or `severity` value is rejected with the valid values.
- Sub-cases are one level deep. Closing or resolving a parent case also closes or resolves its open sub-cases unless the workspace's `close_sub_cases_with_parent` setting is off.

## Case view tools

Case views are an enterprise feature: these tools, and `search_cases(view_id=...)`, need the case add-ons entitlement.

- `list_case_views(workspace_id, limit=..., cursor=None, pinned=False, include_builtins=True)` lists the built-in views (`builtins`) separately from a page of saved views (`saved`). Each view's `query` holds only the criteria that are set
- `search_cases(workspace_id, view_id=...)` runs a saved or built-in view. The view supplies the matching criteria: a `filters` tree narrows it further, and any other matching argument (such as `status` or `tags`) is rejected. Paging and result options still apply, and `order_by`/`sort` override the view's saved order
- `create_case_view(workspace_id, name, query=None, visibility="personal", order_by=None, sort=None, columns=None, layout=None)` saves a case search as a view; `layout` is `"minimal"` (grouped by status) or `"columns"` (a flat table with column headers)
- `update_case_view(workspace_id, view_id, changes)` renames, re-queries, shares, or unshares a view you can edit
- `pin_case_view(workspace_id, view_id, position=None)` and `unpin_case_view(workspace_id, view_id)` change your own sidebar. Saved and built-in views can both be pinned, and share one pin order

### Agent sessions and saved views

- `search_agent_sessions(workspace_id, limit=..., cursor=None, search=None, status=None, entity_type=None, created_by=None, participating=False, agent_preset_id=None, created_after=None, created_before=None, updated_after=None, updated_before=None, case_id=None, order_by=None, sort=None)` searches the sessions shown on the Sessions page. `status` takes `approval_required`, `running`, `error`, and `completed`. For trigger-started `agent_preset` sessions when the caller has `trigger:read`, each item includes `trigger` (`id`, `name`, and `kind`, for both built-in and installed trigger extension kinds, are populated only when the caller can read the trigger in this workspace, and are null otherwise). Items keep `source_id`, `source_type`, and free-form `workflow`, `created_by`, `metadata`, and `channel_thread` objects

Saved session and run views are an enterprise feature and need the custom views entitlement. The built-in `approval_required` session view needs no entitlement.

- `list_agent_session_views(workspace_id, limit=..., cursor=None, pinned=False)` lists the built-in session views separately from a page of saved views; `saved` is empty without the entitlement
- `create_agent_session_view(workspace_id, name, query=None, visibility="personal", order_by=None, sort=None, columns=None)` saves a filtered Sessions list as a view
- `update_agent_session_view(workspace_id, view_id, changes)` renames, re-queries, shares, or unshares a session view you can edit
- `list_workflow_run_views(workspace_id, limit=..., cursor=None, pinned=False)` lists saved views of the Runs page; each view's `query` holds only the filters that are set
- `create_workflow_run_view(workspace_id, name, query=None, visibility="personal", order_by=None, sort=None, columns=None)` saves a filtered Runs list as a view
- `update_workflow_run_view(workspace_id, view_id, changes)` renames, re-queries, shares, or unshares a run view you can edit

There are no tools that delete session or run views.

Notes:

- Personal views are visible only to their owner. Sharing a view with the workspace requires `case:update`.
- Built-in views, such as `assigned_to_me`, cannot be changed or deleted. They appear in the sidebar only once pinned.
- A view's `query` takes the same matching fields as `search_cases`, including relative windows (`created_within`) and `"me"`.

### Agent peer groups

A peer group lets its root agent sessions list each other and send each other messages. Agents in a group get two gateway tools, `internal.peers.list_peers` and `internal.peers.send_message`, on their next turn. A message to an idle peer starts a turn; a message to a busy peer is queued behind its running turn and runs as its sender. With `interrupt` set, it is steered into the running turn instead, but only when that turn can only be the sender's; otherwise it is queued. Each group has loop budgets within a rolling hour: `max_turns` (default 30) limits how many peer messages the group delivers, and `max_hops` (default 6) refuses a message once its reply-chain hop count reaches it. A message's hop count is one more than the highest hop its sender received, so `max_turns` alone bounds an agent that keeps sending without receiving.

- `list_agent_peer_groups(workspace_id, limit=..., cursor=None)` lists the workspace's peer groups, newest first; needs `agent:read`. Peer group pages use the same `items`, `next_cursor`, `prev_cursor`, `has_more`, `has_previous` shape as other lists
- `create_agent_peer_group(workspace_id, name, description=None, max_hops=6, max_turns=30)` creates an empty group; needs `agent:create`
- `list_agent_peer_group_members(workspace_id, group_id, limit=..., cursor=None)` lists a group's sessions, oldest member first; needs `agent:read`
- `add_agent_peer_group_member(workspace_id, group_id, session_id)` adds a root session you can act on to a group you own; needs `agent:execute`. A session is in at most one group
- `remove_agent_peer_group_member(workspace_id, group_id, session_id)` removes a session; needs `agent:execute`. The group's owner can remove any member, and a session's owner can take their own session out

There is no MCP tool that deletes a peer group; use the REST API (`DELETE /agent-peer-groups/{group_id}`), which needs `agent:delete` and only the group's owner may call.

## Response action tools

Response actions are the workflows, registry actions and agents that case tasks and comment slash commands may run. A workflow or action that is not a response action is rejected by `create_case_task`, `update_case_task`, and comment commands.

- `list_response_actions(workspace_id, search=None, kind=None, defend_technique=None, defend_tactic=None, revertible=None, sort_by="name", descending=False, limit=20, cursor=None)` returns each response action in full; `defend_technique` (such as `D3-NI`) also matches the techniques below it in the D3FEND tree, and `defend_tactic` (`Model`, `Harden`, `Detect`, `Isolate`, `Deceive`, `Evict` or `Restore`) matches any technique in the tactic; each item has a `ref`, the slug other tools name it by, and a `classification` whose `defend` list holds the resolved techniques (`id`, `name`, `tactic`, `parent_id`, `url`); `revertible=True` lists the ones with a revert and `False` the rest, and each item has `revert` and `check` (each the `workflow_id` or `action_name` it calls with its `args`, or the `agent` it runs with its `prompt`, or null) and `revertible`; `kind` is `workflow`, `action` or `agent`, and an agent item has `agent` (the agent preset's slug), `agent_name` and `prompt`
- `create_response_action(workspace_id, workflow_id=None, action_name=None, args=None, icon=None, icon_color=None, title=None, description=None, classification=None, ref=None, revert=None, check=None, agent=None, prompt=None)` returns a summary (`id`, `ref`, `kind`, `title`, `description`, `revertible`) and adds a workflow, a registry action (UDF or template) or an agent; `agent` is an agent preset's slug and needs a `prompt` that reads the run's inputs through `TRIGGER` (an agent takes no `args`); the preset holds the agent's instructions, skills, tools and tool approvals; a run starts a session of the agent, returns what `ai.preset_agent` returns in a workflow (`output`, `session_id`, `duration`, `usage`), and pauses while a tool call waits for approval in the session; `title` and `description` override the workflow's or action's own; `args` are the inputs it runs with (an action's arguments, or the base of a workflow's trigger payload); `icon` (`lucide:<name>` or `logo:<icon key>`) and `icon_color` (hex, lucide icons only) set a workflow's custom icon; `classification` takes security framework IDs, one list per framework, such as `{"defend": ["D3-NI"]}` for MITRE D3FEND techniques, which must be in the bundled catalog; `ref` is a snake_case slug such as `isolate_host`, built from the workflow's alias or the title when left out; `revert` is the workflow, registry action or agent that undoes a run (`{"workflow_id": ...}` or `{"action_name": ...}` plus `args`, or `{"agent": ..., "prompt": ...}`, which read the reverted run's inputs through `TRIGGER` and what it returned through `RUN.result`; the answer of a run of an agent is `RUN.result.output`); `check` is the workflow, registry action or agent that checks a run before it starts or after it finished, with `args` or a `prompt` that read the inputs of the run through `TRIGGER` and what a finished run returned through `RUN.result`, which is empty before the run (`${{ RUN.result.snapshot_id || TRIGGER.snapshot_id }}` works for both)
- `update_response_action(workspace_id, response_action_id, args=None, icon=None, icon_color=None, title=None, description=None, classification=None, ref=None, revert=None, check=None, remove_revert=False, remove_check=False, agent=None, prompt=None)` takes the response action's ref or ID, returns the same summary, and updates the ref, title, description, an action's default arguments, a workflow's custom icon, the `agent` and `prompt` of one that runs an agent, or the classification; omitted fields keep their value; pass an empty string (or `{}` for `args`, `{"defend": []}` for D3FEND techniques) to clear one; changing `ref` fails while a case task uses the response action; `revert` and `check` each replace the current one as a whole, and `remove_revert=True` or `remove_check=True` removes it
- `revert_response_action_run(workspace_id, execution_id)` reverts a completed run of a response action by running its `revert` workflow, action or agent; the revert `args` or `prompt` read the run through `TRIGGER` (what it was started with) and `RUN.result` (what it returned), and a revert workflow without args starts with the run's inputs; a run is reverted once, a failed revert can be retried, and a revert or a check cannot itself be reverted
- `check_response_action_run(workspace_id, response_action_id, inputs=None, case_task_id=None, execution_id=None)` runs the response action's `check` workflow, action or agent; without `execution_id` it checks before a run, with the inputs a run would start with as `TRIGGER`, an empty `RUN.result`, and without starting the run; with `execution_id` it checks after that completed run, with the run's inputs as `TRIGGER` and what it returned as `RUN.result` (not allowed together with `inputs` or `case_task_id`); read what it found from the returned execution; a check is advisory and does not bind a later run
- `list_response_action_runs(workspace_id, status=None, limit=20, cursor=None)` lists the runs started from case tasks across the workspace, newest first: runs of response actions with their reverts and checks; `status` keeps the given run statuses, such as `RUNNING` or `FAILED`
- `list_defend_techniques(workspace_id, tactic=None, search=None)` lists the MITRE D3FEND techniques bundled with Tracecat (catalog `version` plus `id`, `name`, `tactic`, `parent_id` and `url`), filtered by tactic and by text matched against ID and name; it needs no network access
- `create_case_task(..., response_action_id=None)` and `update_case_task(..., response_action_id=None)` attach a response action by ref or ID, and `create_case_comment(..., response_action_id=None)` runs one; `run_case_task` runs a response action that runs a registry action or an agent as a one-step workflow run; the result of an agent's run, read with `get_workflow_execution`, holds the `session_id` of the session it ran in; `create_case_comment` returns the new comment's `id` and, when it ran a response action, that run's `execution_id`
- `create_case_comment` mentions a workspace member with `[@Name](mention://user/<user_id>)` in `content`, using a `user_id` from `list_workspace_members`; each mentioned member who can read the case gets an inbox notification, and the comment adds one `user_mentioned` case event

There is no tool to remove a response action; use the Response actions page.

## Notification tools

The inbox and preferences belong to you across the organization's
workspaces; pass `org_id` only if you belong to several organizations.

- `list_notifications(org_id=None, workspace_id=None, status="inbox", type=None, resource_type=None, resource_id=None, limit=20, cursor=None)`
- `update_notifications(notification_ids=None, read=None, archived=None, all_unread=False, workspace_id=None, org_id=None)`
- `get_notification_preferences(org_id=None)`
- `set_notification_preference(type_key, enabled, org_id=None)`
- `send_notification(workspace_id, title, body=None, link=None, user_ids=None, to_workspace=False)`

`send_notification` needs `workspace:read`, and `to_workspace=true` also needs
the `notification:broadcast` scope. Links must be Tracecat page paths under
`/workspaces/` or `/organization/`. There is no tool to delete a
notification; archive it instead.

`list_notifications` filters by `status` (`inbox`, `unread`, `read`,
`archived` or `all`), notification `type`, and the resource a notification is
about. It also returns `unread_count`. To mark the whole inbox
read, call `update_notifications(all_unread=True)`, optionally with
`workspace_id`.

## Subscription tools

Subscriptions record who follows a case, workflow or agent preset. Each tool
needs the resource type's read scope (`case:read`, `workflow:read` or
`agent:read`).

- `get_subscription(workspace_id, resource_type, resource_id, limit=20, cursor=None)`
- `set_subscription(workspace_id, resource_type, resource_id, state)`

`get_subscription` returns your own `state` together with a `subscribers`
page; `limit` and `cursor` page through the subscribers.

There is no tool to delete a subscription; set `state` to `muted` instead.

## Case tag tools

- `list_case_tags(workspace_id, limit=20, cursor=None)`
- `create_case_tag(workspace_id, name, color=None)`
- `update_case_tag(workspace_id, tag_id, name=None, color=None)`
- `delete_case_tag(workspace_id, tag_id)`
- `list_tags_for_case(workspace_id, case_id, limit=20, cursor=None)`
- `add_case_tag(workspace_id, case_id, tag_identifier)`
- `remove_case_tag(workspace_id, case_id, tag_identifier)`

## Case field tools

- `list_case_fields(workspace_id, limit=20, cursor=None)` returns field objects ordered by `position` (then table order) with `name` (the `field_id` of `update_case_field`), `display_name`, `type`, `description`, `nullable`, `default`, `reserved`, `options`, `required_on_closure`, and optional `kind` and `position`
- `create_case_field(workspace_id, name, type, display_name=None, kind=None, options=None, position=None)` where `kind` is create-only; valid values are `LONG_TEXT` with `type=TEXT` and `URL` with `type=JSONB`
- `update_case_field(workspace_id, field_id, name=None, display_name=None, type=None, options=None, position=None)`
- `reorder_case_fields(workspace_id, field_ids)` assigns contiguous 0-based `position` values to custom fields in the requested order (unlisted custom fields follow in their existing order)

Case field and table `type` values are:
- `TEXT`
- `INTEGER`
- `NUMERIC`
- `BOOLEAN`
- `DATE`
- `TIMESTAMPTZ`
- `JSONB`
- `SELECT`
- `MULTI_SELECT`

## Case duration tools

A case duration is the time from a start anchor to an end anchor on each case, computed when read (`search_cases` with `include_durations`, or with `duration_definition_ids`, which turns it on). All need the case add-ons entitlement.

- `list_case_duration_definitions(workspace_id, limit=20, cursor=None)` and `get_case_duration_definition(workspace_id, definition_id)` need `case:read`.
- `get_case_duration_capabilities(workspace_id)` needs `case:read`. It returns `change_anchors`, which is false until the upgrade finishes moving existing durations; until then, use event anchors.
- `create_case_duration_definition(workspace_id, name, start_anchor, end_anchor, description=None)` needs `case:create`.
- `update_case_duration_definition(workspace_id, definition_id, name=None, description=None, start_anchor=None, end_anchor=None)` needs `case:update`. Pass `description=""` to clear the description. The next read uses the new definition over each case's whole history.
- List and get return each anchor as written: `kind` plus that kind's keys. `create_case_duration_definition`'s description lists every anchor key, event type and filter; the tools declare an anchor as `kind` plus free-form keys, and the service validates the rest before anything is written.
- An anchor is an event anchor (`{"kind": "event", "event_type": "case_created"}`, for occurrences such as case created, case viewed and comments) or a change anchor on one field (`{"kind": "change", "field": "status", "from_values": ["new"], "to_values": ["in_progress"], "actor": {"types": ["user"], "via": ["direct"]}}`). A change anchor's `from_values` match the value a change replaced, as recorded with the change. Change anchors match only cases with recorded change lines; older cases match once the background worker's backfill has recorded theirs, which runs automatically after the upgrade. Changes recorded before change sets existed have no actor and never match an actor filter. `ignore_creation` skips the values a case or task was created with. Change anchors are accepted only once the upgrade finishes moving existing durations, about a day after upgrading; until then, create and update reject them with a validation error. After that move, an event anchor on a value change (such as `status_changed`, but not `tag_added` or `tag_removed`) is computed from change lines, but list and get still return it as the event anchor it was written as, and sending it back keeps it as it is stored.
- There is no delete tool; delete definitions in the UI or REST API.

## Case dropdown tools

- `list_case_dropdowns(workspace_id, limit=20, cursor=None)` returns dropdown definitions with embedded `options`; needs `case:read`
- `create_case_dropdown(workspace_id, name, ref=None, icon_name=None, is_ordered=False, required_on_closure=False, position=0, options=None)`; needs `case:create`
- `update_case_dropdown(workspace_id, dropdown_id, name=None, ref=None, icon_name=None, is_ordered=None, required_on_closure=None, position=None)`; needs `case:update`
- `delete_case_dropdown(workspace_id, dropdown_id)` deletes the definition with all its options and per-case values; needs `case:delete`
- `add_case_dropdown_option(workspace_id, dropdown_id, label, ref=None, icon_name=None, color=None, position=None)`; needs `case:create`
- `update_case_dropdown_option(workspace_id, dropdown_id, option_id, label=None, ref=None, icon_name=None, color=None, position=None)`; needs `case:update`
- `delete_case_dropdown_option(workspace_id, dropdown_id, option_id)` clears the value on cases that had the option selected; needs `case:delete`
- `set_case_dropdown_value(workspace_id, case_id, definition_id=None, definition_ref=None, option_id=None, option_ref=None)`; needs `case:update`. Returns the dropdown's `definition_id`, `definition_ref` and `definition_name` with the selected `option_id`, `option_ref` and `option_label`

Notes:

- All case dropdown tools require the case add-ons entitlement.
- Dropdown and option `ref` values default to the slugified name or label
  (e.g. `Threat Level` becomes `threat_level`).
- `set_case_dropdown_value` takes exactly one of `definition_id` or
  `definition_ref`, and at most one of `option_id` or `option_ref`; omitting
  both option arguments clears the value.
- In `update_case_dropdown` and `update_case_dropdown_option`, an empty
  string clears `icon_name` or `color`.
- `create_case` and `update_case` accept a `dropdown_values` list with the
  same per-item identifier rules to set dropdown values in the same call.

## Table tools

- `list_tables(workspace_id, limit=20, cursor=None)`: needs `table:read`.
- `create_table(workspace_id, name, columns=None)`: each column is `{name, type, nullable=true, default=None, is_index=false, options=None}`; `create_column` takes the same object.
- `get_table(workspace_id, table_id)`: needs `table:read`.
- `update_table(workspace_id, table_id, name=None, audit_enabled=None)`: needs
  `table:update`, including to turn row history on or off.
- `list_table_schema_events(workspace_id, table_id, limit=20, cursor=None)`: schema
  changes, newest first, each with its `actor`, plus the `users` the actors
  name. Types are `table_created`, `table_updated`, `table_deleted`,
  `column_created`, `column_updated` and `column_deleted`. Updates have `old`
  and `new` values holding only the settings that changed: for a table, its
  `name` (a rename) and `audit_enabled` (row history on or off); for a column,
  its `name` (a rename), `type`, `nullable`, `default`, `options` and
  `is_index` (a unique index created or dropped). Column updates also have
  `column_id` and `column_name`. Needs `table:read`. Works for deleted tables. Row values are never recorded
  here.
- `list_table_tree(workspace_id, path="/", depth=1, include_tables=True, limit=20, cursor=None)`: returns the page of items only; the normalized root path and depth are no longer echoed.
- `create_table_folder(workspace_id, path, parents=False)`
- `rename_table_folder(workspace_id, path, new_name)`
- `move_table_folder(workspace_id, path, destination_parent_path="/")`
- `delete_table_folder(workspace_id, path, recursive=False)`
- `move_tables(workspace_id, table_ids, destination_path="/", dry_run=False)`
- `create_column(workspace_id, table_id, column)`
- `insert_table_rows(workspace_id, table_id, rows, upsert=False)`
- `update_table_rows(workspace_id, table_id, row_ids, row)`
- `search_table_rows(workspace_id, table_id, search=None, limit=100, cursor=None)`
- `aggregate_table_rows(workspace_id, table_id, group_by, aggs=None, filters=None, min_count=None, order_by=None, sort=None, limit=100)` counts and summarizes a table's rows by group, with the same `group_by` and `aggs` shape as `aggregate_cases`. Needs `table:read`.
- `lookup_table_rows(workspace_id, table_id, column, value, limit=100, cursor=None)`
- `list_table_row_history(workspace_id, table_id, row_id, limit=20, cursor=None)`
- `get_table_row_state_at(workspace_id, table_id, row_id, at=None)`
- `export_csv(workspace_id, table_id, include_header=True)`
- `create_column_index(workspace_id, table_id, column_id)` and `drop_column_index(workspace_id, table_id, column_id)` return `{column_id, column, is_index}`.
- Table tool results leave out fields that are null (pagination cursors excepted), and the row search tools no longer return `total_estimate`.

### Template and CSV file transfer notes

- `validate_template_action` validates a staged uploaded file via `artifact_id` for remote `/mcp` clients.
- `prepare_template_file_upload` is required for remote template validation.
- `export_csv` no longer returns inline CSV text. It returns a short-lived `download_url` for remote `/mcp` clients.
- `export_csv` writes the same CSV as `GET /tables/{table_id}/csv`: system columns are omitted, JSON and multi-select cells are JSON-encoded, and booleans are `true`/`false`, so the file can be re-imported unchanged.

### Table row history notes

- Every row insert, update and delete is recorded with who made it, in the same transaction as the write. `list_table_row_history` returns a row's changes newest first, each with its `actor` (the same shape as case event actors, where `via` is `workflow`, `mcp`, or absent for a direct change), plus the `users` those actors name. It needs `table:read`.
- An insert has no `old` and `new` the whole row; a delete has `old` the whole row and no `new`. An update records only the columns that changed, in both; its `old` is missing when another write changed the row at the same moment and the previous values couldn't be read. A write that changed nothing records nothing.
- Values over 64 KB, or nested too deeply to serialize, read as `{"truncated": true, "sha256": ..., "bytes": ...}`.
- `actor` is missing for a change with no recorded change set, and its `actor_type` is `unknown` when the change set no longer says who.
- A change an agent made, or one made via a workflow, has `overridden_by`: the first person whose direct change was the next change to one of its columns (a delete changes every column). That person's change has `is_override` true. See `list_overrides`.
- Changes are recorded only while both the operator's `TRACECAT__TABLE_ROW_AUDIT_ENABLED` switch and the table's `audit_enabled` setting are on. `update_table(..., audit_enabled=false)` stops recording for one table; existing history is kept.
- Dropping a column deletes its current values; values already in row history stay there until retention removes them.
- `get_table_row_state_at(workspace_id, table_id, row_id, at=None)` rebuilds a row as it was at `at` (default now), without echoing `table_id` and `row_id`: its latest insert up to then plus each later update. A row deleted by `at` has `deleted` true and its last values; `updated_at` is the time of the last history line applied. It fails for a row inserted after `at`, when the row's insert isn't in its history (the row predates history, history was off for the table, or retention removed it), and when a column was added, dropped, renamed or retyped, the table's history setting was changed, or the table was deleted between the insert and `at`. Needs `table:read`.
- History is kept for `TRACECAT__TABLE_ROW_CHANGE_RETENTION_DAYS` (365 by default). It is stored in monthly partitions and a month is dropped only once all of it is past retention, so up to one extra month can be kept.

### Skill file transfer notes

- The staged flow is the only skill upload path: call `prepare_skill_upload`, send raw HTTP PUTs to the returned short-lived URLs, then call `complete_skill_upload`. Inline base64 skill uploads are not supported.
- Skill reads are draft-only. `get_skill` returns the draft manifest with the tables and cases declared in `metadata.resources`, and with a `path` it returns small UTF-8 text inline and otherwise a short-lived presigned download URL.
- Declare a skill's tables and cases in SKILL.md frontmatter `metadata.resources` as `{tables: [{name, access}], cases: [{id, access}]}`: tables by name, cases by UUID, `access` `read` (default) or `write`, at most 16 of each.
- For whole-directory hydration, call `prepare_skill_download` and fetch each presigned GET URL over HTTP (for example with `curl`), verifying SHA-256, so file contents stay out of model context.

## Tunnel tools

Tunnels are an enterprise feature: these tools need the tunnels entitlement. There is no delete tool.

- `list_tunnels(workspace_id, limit=20, cursor=None)` returns each tunnel's full configuration (no `workspace_id`; credentials are never returned). Reference a tunnel by `name` in a workflow action's `tunnel` field and an agent preset's `tool_tunnels`, and by `id` as an MCP integration's `tunnel_id`. Needs `tunnel:read`.
- `get_tunnel_status(workspace_id, tunnel_id)` reports `managed`, `gateway_ready` and `site_online`: a boolean for native tunnels and managed Pangolin tunnels, null for other Pangolin tunnels. Needs `tunnel:read`.
- `create_native_tunnel(workspace_id, name, allowed_targets, description=None)` creates a tunnel served by the tunnel server and returns the tunnel and its one-time enrollment: the code, its expiry and the Docker, Kubernetes and Linux install commands. The Docker and Kubernetes commands are null without a configured agent image, and the Linux command is null until the tunnel server reports its install script. Needs `tunnel:create` and the tunnel server enabled.
- `issue_tunnel_enroll_code(workspace_id, tunnel_id)` replaces a native tunnel's unused code and returns a new enrollment, to reinstall or move the site agent. Every call issues a different code. Needs `tunnel:update`.

## Variable and secret metadata tools

- `list_variables(workspace_id, environment=DEFAULT_SECRETS_ENVIRONMENT, limit=20, cursor=None)`
- `get_variable(workspace_id, variable_name, environment=DEFAULT_SECRETS_ENVIRONMENT)`: returns `values` and `tags`, as do `create_variable` and `update_variable`; `list_variables` returns key names only.
- `create_variable(workspace_id, name, values, description=None, environment=DEFAULT_SECRETS_ENVIRONMENT, tags=None)`
- `update_variable(workspace_id, variable_name, environment=DEFAULT_SECRETS_ENVIRONMENT, new_name=None, description=None, values=None, tags=None, new_environment=None)`
- `delete_variable(workspace_id, variable_name, environment=DEFAULT_SECRETS_ENVIRONMENT)`
- `list_secrets_metadata(workspace_id, environment=DEFAULT_SECRETS_ENVIRONMENT, limit=20, cursor=None)`
- `get_secret_metadata(workspace_id, secret_name, environment=DEFAULT_SECRETS_ENVIRONMENT)`
- `get_slack_udf_channel_bot_auth(workspace_id)`
- `set_slack_udf_channel_bot_auth(workspace_id, bot_id=None)`

## Content pack tools

The built-in SOC content pack: connections, built-in skills, agents, workflows,
response actions, and tables, each with a status computed from the workspace's
secrets, OAuth integrations and variables in the `default` environment.

- `get_content_pack_status(workspace_id)`: every status (the connection, skill, agent, workflow, response-action and table entries are declared as free-form objects to keep the schema small), including connections with separate configured status and advisory `last_test` result, which built-in agents, workflows (with schedules), and response actions are ready, which connections fill empty required slots, the default-model check, and install status including deployed version and managed-rollout ownership. Available when the deployment ships the built-in content pack. Needs `agent:read`.
- `install_content_pack(workspace_id)`: installs or upgrades the built-in skills, agents, workflows (with paused default schedules), response actions, and tables as Tracecat-managed resources; upgrades pack-owned rows when a newer pack version ships while preserving customer-added skill bindings and user-enabled schedules, blocks atomically with zero writes on name collisions, and refuses managed-rollout workspaces. Single-tenant deployments apply the pack on API startup to untouched workspaces; multi-tenant deployments only upgrade workspaces that already have pack resources. Built-in agents inherit the workspace/organization default model at run time. Returns only the pack `version` and `install` status (installed resource IDs); call `get_content_pack_status` for readiness. Needs `agent:create`, `agent:update`, `table:create`, `table:update`, `workflow:create`, `workflow:update`, `schedule:create`, and `schedule:update`.
- `test_content_pack_connection(workspace_id, connection_id, auth_id=None, persist=True)`: runs one cheap read-only (or OAuth2 token-exchange) advisory connection test against a built-in vendor using the workspace's saved `default`-environment credentials and settings. Persists `last_test` when `persist=True`, never changes configured or readiness status, and never returns credential values. Returns `outcome`, `definitive_auth_failure`, `http_status`, `message` and `tested_at`. Available when the deployment ships the built-in content pack. Needs `secret:update` and `variable:update`.

## Integration and agent tools

- `list_mcp_integrations(workspace_id, search=None)` — lists attachable workspace MCP integrations (filterable by `search`, no truncation cap); needs `integration:read`
- `list_oauth_providers(workspace_id, search=None, configured_only=False)` — lists workspace OAuth providers and connection status (filterable by `search` and `configured_only`, no truncation cap); needs `integration:read`
- `list_agent_models(workspace_id, provider=None, search=None)` — returns the workspace's enabled LLM models (`model_provider`, `model_name`, `is_default`, `reasoning_levels`, `default_reasoning_level`, `context_window_warning`, `lifecycle`), `default_model` (its `model_provider` and `model_name`), `has_org_default`, and `workspace_subset_disabled`; needs `agent:read`
- `list_skills(workspace_id, limit=20, cursor=None)` — returns skill summaries (`id`, `name`, `slug`, `description`, `current_version_id`, `folder_id`, `tags`, timestamps)
- `list_skill_tree(workspace_id, path="/", depth=1, include_skills=True, limit=20, cursor=None)` — skill items carry `skill_id` and `skill_slug`
- `create_skill_folder(workspace_id, path, parents=False)`
- `rename_skill_folder(workspace_id, path, new_name)`
- `move_skill_folder(workspace_id, path, destination_parent_path="/")`
- `delete_skill_folder(workspace_id, path, recursive=False)`
- `move_skills(workspace_id, skill_slugs, destination_path="/", dry_run=False)`
- `get_skill(workspace_id, skill_id, path=None)` — returns the draft manifest (file `path`, `sha256`, `size_bytes`, `content_type`), or one draft file with `path`; needs `agent:read`
- `prepare_skill_download(workspace_id, skill_id)`
- `prepare_skill_upload(workspace_id, files, skill_id=None, name=None, description=None)`
- `complete_skill_upload(workspace_id, skill_id, base_revision, files)` — returns `skill_id`, `skill_name`, `draft_revision`, `file_count`, `is_publishable`, and `validation_errors`; call `get_skill` for the file manifest; needs `agent:update`
- `publish_skill(workspace_id, skill_id)` — returns the new immutable version with its file manifest
- `list_skill_versions(workspace_id, skill_id, limit=20, cursor=None)` lists a skill's published versions, newest first
- `get_skill_version(workspace_id, skill_id, version_id, path=None)` returns a published version's file manifest, or one of its files with `path` (remote transport only)
- `list_skill_tags(workspace_id, limit=20, cursor=None)`, `create_skill_tag(workspace_id, name, color=None)`, `add_skill_tag(workspace_id, skill_id, tag)` and `remove_skill_tag(workspace_id, skill_id, tag)` manage skill tags; `tag` is a tag ID or ref. Removing a tag from a skill keeps the tag definition. They need the agent add-ons entitlement.
- `create_agent_preset(workspace_id, name, slug=None, description=None, use_in_chat=None, instructions=None, inherit_default_model=None, model_name=None, model_provider=None, base_url=None, output_type=None, actions=None, namespaces=None, tool_approvals=None, tool_tunnels=None, mcp_integration_ids=None, retries=None, reasoning_effort=None, enable_internet_access=None, skills=None, subagents=None, resource_bindings=None)`
- `update_agent_preset(workspace_id, preset_slug, name=None, slug=None, description=None, use_in_chat=None, instructions=None, inherit_default_model=None, model_name=None, model_provider=None, base_url=None, output_type=None, clear_output_type=False, actions=None, namespaces=None, tool_approvals=None, tool_tunnels=None, mcp_integration_ids=None, retries=None, reasoning_effort=None, clear_reasoning_effort=False, enable_internet_access=None, skills=None, subagents=None, resource_bindings=None)`
- `list_agent_presets(workspace_id, limit=20, cursor=None)`
- `get_agent_preset(workspace_id, preset_slug)` returns the full configuration under the names `update_agent_preset` takes (`mcp_integration_ids`, `subagents`, `skills`, ...), plus `tool_policy`, `context_window_warning`, and resolved `resource_bindings`. The write tools ignore the resolved keys it adds (`subagents[].preset_id`, `subagents[].preset_version_id`, `resource_bindings[].name` and `.tools`), so entries can be sent back unchanged. `create_agent_preset` and `update_agent_preset` return only `id`, `slug`, `name`, `current_version_id`, the resolved model, `reasoning_effort`, and the `context_window_warning` message.
- `list_agent_preset_versions(workspace_id, preset_slug, limit=20, cursor=None)` lists a preset's saved versions (`id`, `version`, `created_at`, `is_current`), newest first
- `get_agent_preset_version(workspace_id, preset_slug, version_id, compare_to=None)` reads one saved version's `config`, with a `diff` against `compare_to` when given. Read-only: versions cannot be restored over MCP.
- `list_agent_preset_approver_options(workspace_id, search=None, limit=20, cursor=None)`
- `list_agent_preset_approvers(workspace_id, preset_slug, limit=20, cursor=None)`
- `add_agent_preset_approvers(workspace_id, preset_slug, approvers)`
- `remove_agent_preset_approvers(workspace_id, preset_slug, approvers)`
- `list_agent_tree(workspace_id, path="/", depth=1, include_presets=True, limit=20, cursor=None)`
- `create_agent_folder(workspace_id, path, parents=False)`
- `rename_agent_folder(workspace_id, path, new_name)`
- `move_agent_folder(workspace_id, path, destination_parent_path="/")`
- `delete_agent_folder(workspace_id, path, recursive=False)`
- `move_agent_presets(workspace_id, preset_slugs, destination_path="/", dry_run=False)`
- `run_agent_preset(workspace_id, preset_slug, prompt, timeout_seconds=120)`

`get_agent_preset` also returns `channel_tools`: tools the agent's channel
connections grant (for example Slack), grouped by provider. They are not
selected in `actions`; set their approvals per tool name through
`update_agent_preset`'s `tool_approvals`. While connected, registry actions
under a group's `supersedes` namespaces are left out at run time.
`channel_tools_failed_plugins` names plugins whose groups could not be read.

`resource_bindings` on `create_agent_preset` and `update_agent_preset` binds
tables and cases (`kind`, `resource_id`, `access` of `read` or `write`).
Binding a resource needs its read scope (`table:read`, `case:read`), plus its
update scope for `write`; attaching a skill checks the resources it declares
the same way. `get_agent_preset` returns them with each resource's current
name, or no name and tools if the caller cannot read it. At run time the agent
gets tools pinned to each bound resource, named like
`resource.table.<slug>_<hash8>.search_rows`, where the slug comes from the
resource's name and the 8-character hash from its ID; skills add their own
through `metadata.resources` in SKILL.md. Tools whose action the invoking user
cannot execute are left out. Bedrock agents can bind at most 16.
`get_agent_preset` lists those tools under `resource_bindings[].tools`, and
the skills' resources under `skill_resource_bindings` (read-only). Each tool
has its `action` and that action's registry `requires_approval` default.
`tool_approvals` uses the first rule found: the exact `tools[].name`, then the
tool's older names after a resource rename (`tools[].rule_names`, in order),
then the action, then the registry default.
