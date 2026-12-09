---
name: tc-identity-okta
description: Read Okta users and group memberships to investigate identity activity.
metadata:
  tools:
    - tools.okta.get_user
    - tools.okta.list_users
    - tools.okta.get_groups_assigned_to_user
---

# Okta

Use Okta to read a user's profile, status and group memberships.

- Confirm the user's identity and status before judging their activity.
- Don't change users or sessions; recommend the action with your reasons.
- Never pass `base_url`; the workspace connection supplies the URL automatically.
