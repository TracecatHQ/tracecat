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
- Add a comment to an existing issue instead of opening a duplicate.
- Never pass `base_url`; the workspace connection supplies the URL automatically.
