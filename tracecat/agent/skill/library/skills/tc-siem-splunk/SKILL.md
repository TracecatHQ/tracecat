---
name: tc-siem-splunk
description: Search Splunk events and indexes to investigate alerts and build timelines.
metadata:
  tools:
    - tools.splunk.search_events
    - tools.splunk.list_indexes
    - tools.splunk.list_sourcetypes
---

# Splunk

Use Splunk to find the events behind an alert and the activity around it.

- List indexes and sourcetypes first when you don't know where the data lives.
- Search a narrow time window around the alert, then widen it if you need more context.
- Quote the exact search you ran and the time window in your findings.
- Never pass `base_url`; the workspace connection supplies the URL automatically.
