---
name: tc-ticketing-jira
description: Create and update Jira issues to document investigations.
metadata:
  tools:
    - tools.jira.create_issue
    - tools.jira.add_issue_comment
    - tools.jira.get_issue
---

# Jira

Use Jira to record what you found and what should happen next.

- Open one issue per incident, with the verdict, evidence and recommended actions.
- When an existing issue key is provided, inspect it with `tools.jira.get_issue` and add a comment with `tools.jira.add_issue_comment`.
- Never pass `base_url`; the workspace connection supplies the URL automatically.
