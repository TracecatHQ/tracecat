---
name: tc-edr-crowdstrike
description: Read CrowdStrike Falcon alerts, hosts and host online state to investigate endpoints.
metadata:
  tools:
    - tools.crowdstrike.get_alerts
    - tools.crowdstrike.get_hosts
    - tools.crowdstrike.get_host_online_state
---

# CrowdStrike Falcon

Use CrowdStrike Falcon to read endpoint alerts and host context.

- Read the alert first, then the affected host's details and online state.
- Don't contain hosts; recommend containment with your reasons.
- Never pass `base_url`; the workspace connection supplies the URL automatically.
