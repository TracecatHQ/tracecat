---
name: tc-siem-elastic-security
description: Search Elastic Security detection alerts and entities to investigate detections.
metadata:
  tools:
    - tools.elastic_security.search_detection_alerts
    - tools.elastic_security.search_entities
---

# Elastic Security

Use Elastic Security to read detection alerts and the entities involved.

- Search detection alerts by rule, host or user to find related alerts.
- Look up the hosts and users in an alert before deciding a verdict.
- Don't change alert status yourself; report the verdict and evidence instead.
- Never pass `base_url`; the workspace connection supplies the URL automatically.
