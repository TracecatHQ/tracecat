# Trigger chain replay fixtures

`parent.json` and `child.json` are the histories of one run of
`tests/temporal/trigger_chain_harness.py` (a parent with one action and a
waiting child run with one action), recorded on commit `1f870d486`, before
`DSLRunArgs.trigger_chain` and `RunContext.trigger_chain` existed.
`ids.txt` holds their workflow IDs. Worker identities were replaced with
`1@replay-recorder`.

`test_trigger_chain_workflow.py` replays them with the current `DSLWorkflow`,
standing in for runs in flight when the chain ships.

To record them again, extract the base commit into a directory (for example
`git archive <base> tracecat packages/tracecat-ee packages/tracecat-registry |
tar -x -C "$BASE"`) and put `$BASE`, `$BASE/packages/tracecat-ee` and
`$BASE/packages/tracecat-registry` first on `PYTHONPATH`, then this
repository's root (for `tests`). Check that `tracecat.__file__` is under
`$BASE`. Then start a local Temporal test server (`WorkflowEnvironment.start_local`), call
`trigger_chain_harness.run_parent(client, trigger_chain_harness.parent_run_args())`
and save each handle's `fetch_history().to_json()`.
