---
name: tc-siem-datadog
description: List Datadog security signals to investigate detections.
metadata:
  tools:
    - tools.datadog.list_security_signals
---

# Datadog

Use Datadog security signals to find the detection and related signals.

- Filter signals with `start_time` and `end_time` (plus the rule, host or user in the alert you are investigating).
- Report the signal IDs you relied on.
- Never pass `base_url`; the workspace connection supplies the URL automatically.
