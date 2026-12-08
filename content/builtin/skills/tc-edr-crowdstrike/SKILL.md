---
name: tc-edr-crowdstrike
description: Read CrowdStrike Falcon alerts, hosts and host online state to investigate endpoints.
metadata:
  tools:
    - tools.crowdstrike.list_alerts
    - tools.crowdstrike.get_alerts
    - tools.crowdstrike.get_hosts
    - tools.crowdstrike.get_host_online_state
---

# CrowdStrike Falcon

Use CrowdStrike Falcon to read endpoint alerts and host context.

- Use `tools.crowdstrike.list_alerts` with required `start_time` and `end_time` (pass an FQL `query` to override the time window); use `tools.crowdstrike.get_alerts` when you already have composite alert IDs.
- Read the alert first, then the affected host's details and online state.
- Don't contain hosts; recommend containment with your reasons.
- Never pass `base_url`; the workspace connection supplies the URL automatically.
