---
name: tc-edr-sentinel-one
description: Read SentinelOne alerts, threats and agents to investigate endpoints.
metadata:
  tools:
    - tools.sentinel_one.list_alerts
    - tools.sentinel_one.list_threats
    - tools.sentinel_one.lookup_agent_hostname
---

# SentinelOne

Use SentinelOne to read endpoint alerts, threats and agent details.

- Look up the agent by hostname before reading its threats, and scope `tools.sentinel_one.list_threats` with `query` when narrowing results.
- Don't disable or isolate agents; recommend the action with your reasons.
- Never pass `base_url`; the workspace connection supplies the URL automatically.
