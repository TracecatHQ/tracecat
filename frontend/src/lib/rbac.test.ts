import type { ScopeRead } from "@/client"
import {
  ALL_ACTIONS_SCOPE_NAME,
  abbreviateName,
  abbreviateRoleName,
  describePermissionLevel,
  getActionAccessMode,
  getActionScopeGroup,
  getActionScopeKey,
  getAllActionsScopeIds,
  getCategoryPermissionLevel,
  getCategoryScopes,
  getScopesForLevel,
  organizationTier,
  RESOURCE_CATEGORIES,
  rolesForAssignmentEdit,
  rolesForScope,
  withoutDeprecatedScopes,
} from "@/lib/rbac"

const integrationReadScope: ScopeRead = {
  id: "integration-read",
  name: "integration:read",
  resource: "integration",
  action: "read",
  description: "View integrations and provider metadata",
  source: "platform",
  source_ref: null,
  organization_id: null,
  created_at: "",
  updated_at: "",
}

describe("RESOURCE_CATEGORIES", () => {
  it("exposes integration scopes in the service account permission editor", () => {
    const integrations = RESOURCE_CATEGORIES.integrations

    expect(integrations).toMatchObject({
      label: "Integrations",
      resources: ["integration"],
    })
    expect(
      getCategoryScopes(integrations.resources, [integrationReadScope])
    ).toEqual([integrationReadScope])
    expect(
      getScopesForLevel(integrations.resources, [integrationReadScope], "read")
    ).toEqual([integrationReadScope.id])
  })
})

describe("forms category", () => {
  // Resources and actions as seeded in tracecat/authz/seeding.py.
  const scopes = [
    "form:read",
    "form:create",
    "form:update",
    "form:delete",
    "form:submit",
    "form:submission:read",
    "form:submission:delete",
    "workflow:execute",
  ].map((id) => ({
    ...integrationReadScope,
    id,
    name: id,
    resource: id.slice(0, id.lastIndexOf(":")),
    action: id.slice(id.lastIndexOf(":") + 1),
  }))
  const { resources } = RESOURCE_CATEGORIES.forms

  it.each([
    ["read", ["form:read", "form:submission:read"]],
    [
      "write",
      ["form:read", "form:create", "form:update", "form:submission:read"],
    ],
    // Executing a form is submitting it.
    ["execute", ["form:read", "form:submit", "form:submission:read"]],
    ["admin", scopes.slice(0, 7).map((scope) => scope.id)],
  ] as const)(
    "maps the %s level to its form scopes and back",
    (level, expected) => {
      const selected = getScopesForLevel(resources, scopes, level)

      expect(selected).toEqual(expected)
      expect(
        getCategoryPermissionLevel(resources, scopes, new Set(selected))
      ).toBe(level)
    }
  )
})

describe("rolesForScope and rolesForAssignmentEdit", () => {
  const scope = (name: string) => ({
    id: name,
    name,
    resource: name.split(":")[0],
    action: "read",
    source: "platform" as const,
    created_at: "2026-01-01",
    updated_at: "2026-01-01",
  })
  const orgRole = { id: "org", scopes: [scope("org:read")] }
  const workspaceRole = { id: "ws", scopes: [scope("workflow:read")] }
  const roles = [orgRole, workspaceRole]

  it("offers every role org-wide and only workspace roles on a workspace", () => {
    expect(rolesForScope(roles, null)).toEqual(roles)
    expect(rolesForScope(roles, "w1")).toEqual([workspaceRole])
  })

  it("returns a current role that no longer fits as legacy", () => {
    expect(rolesForAssignmentEdit(roles, "w1", "org")).toEqual({
      options: [workspaceRole],
      legacy: orgRole,
    })
    expect(rolesForAssignmentEdit(roles, "w1", "ws").legacy).toBeUndefined()
  })
})

describe("abbreviateRoleName", () => {
  it("uses uppercased word initials", () => {
    expect(abbreviateRoleName("Workspace Admin")).toBe("WA")
    expect(abbreviateRoleName("Organization Owner")).toBe("OO")
    expect(abbreviateRoleName("  security  analyst ")).toBe("SA")
    expect(abbreviateRoleName("Viewer")).toBe("V")
  })
})

describe("abbreviateName", () => {
  it("uses the first three non-space characters, uppercased", () => {
    expect(abbreviateName("Engineering")).toBe("ENG")
    expect(abbreviateName("a b team")).toBe("ABT")
    expect(abbreviateName("IT")).toBe("IT")
  })
})

describe("organizationTier", () => {
  it("maps owner and admin slugs and defaults to member", () => {
    expect(organizationTier("organization-owner")).toBe("Owner")
    expect(organizationTier("organization-admin")).toBe("Admin")
    expect(organizationTier("organization-member")).toBe("Member")
    expect(organizationTier("workspace-admin")).toBe("Member")
    expect(organizationTier(null)).toBe("Member")
    expect(organizationTier(undefined)).toBe("Member")
  })
})

describe("Git sync category", () => {
  // Upgraded databases keep the deprecated sync rows.
  const toScope = (id: string) => ({
    ...integrationReadScope,
    id,
    name: id,
    resource: id.slice(0, id.indexOf(":")),
    action: id.slice(id.indexOf(":") + 1),
  })
  const scopes = [
    "workspace_sync:push",
    "workspace_sync:pull",
    "workspace_sync:sync",
    "workflow:sync",
    "workflow:read",
  ].map(toScope)
  const { resources } = RESOURCE_CATEGORIES.gitSync
  const workflows = RESOURCE_CATEGORIES.workflows.resources

  it("lists both deprecated scopes so setting a level removes them", () => {
    expect(getCategoryScopes(resources, scopes).map((s) => s.id)).toEqual([
      "workspace_sync:push",
      "workspace_sync:pull",
      "workspace_sync:sync",
      "workflow:sync",
    ])
    expect(getCategoryScopes(workflows, scopes).map((s) => s.id)).toEqual([
      "workflow:read",
    ])
  })

  it("reads as Custom while a deprecated scope is selected", () => {
    // Older app versions still honor them as push and pull.
    const migrated = new Set(scopes.map((s) => s.id))
    expect(getCategoryPermissionLevel(resources, scopes, migrated)).toBe(
      "mixed"
    )
    expect(
      getCategoryPermissionLevel(resources, scopes, new Set(["workflow:sync"]))
    ).toBe("mixed")
  })

  it("drops deprecated scopes from a selection", () => {
    const migrated = scopes.map((s) => s.id)
    expect([...withoutDeprecatedScopes(migrated, scopes)]).toEqual([
      "workspace_sync:push",
      "workspace_sync:pull",
      "workflow:read",
    ])
  })

  it.each([
    // Editors push; admins also pull.
    ["write", ["workspace_sync:push"]],
    ["admin", ["workspace_sync:push", "workspace_sync:pull"]],
  ] as const)(
    "maps the %s level to its Git sync scopes and back",
    (level, expected) => {
      const selected = getScopesForLevel(resources, scopes, level)

      expect(selected).toEqual(expected)
      expect(
        getCategoryPermissionLevel(resources, scopes, new Set(selected))
      ).toBe(level)
    }
  )
})

const toScope = (name: string): ScopeRead => ({
  ...integrationReadScope,
  id: name,
  name,
  resource: name.slice(0, name.lastIndexOf(":")),
  action: name.slice(name.lastIndexOf(":") + 1),
})

describe("admin level", () => {
  const workflowScopes = [
    "workflow:read",
    "workflow:create",
    "workflow:update",
    "workflow:delete",
    "workflow:execute",
    "workflow:terminate",
  ].map(toScope)
  const orgScopes = [
    "org:read",
    "org:update",
    "org:owner:assign",
    "org:scim:token",
  ].map(toScope)

  it("grants terminate and reads back as Admin", () => {
    const { resources } = RESOURCE_CATEGORIES.workflows
    const selected = getScopesForLevel(resources, workflowScopes, "admin")

    expect(selected).toContain("workflow:terminate")
    expect(
      getCategoryPermissionLevel(resources, workflowScopes, new Set(selected))
    ).toBe("admin")
  })

  it("leaves owner assignment and SCIM tokens out of organization Admin", () => {
    const { resources } = RESOURCE_CATEGORIES.organization
    const selected = getScopesForLevel(resources, orgScopes, "admin")

    expect(selected).toEqual(["org:read", "org:update"])
    expect(
      getCategoryPermissionLevel(resources, orgScopes, new Set(selected))
    ).toBe("admin")
    expect(
      getCategoryPermissionLevel(
        resources,
        orgScopes,
        new Set(orgScopes.map((scope) => scope.id))
      )
    ).toBe("mixed")
  })

  it("describes what each level grants", () => {
    const { resources } = RESOURCE_CATEGORIES.workflows
    const describe = (level: "none" | "write" | "admin") =>
      describePermissionLevel(resources, workflowScopes, level)

    expect(describe("none")).toBe("No access")
    expect(describe("write")).toBe("Read, create and update")
    expect(describe("admin")).toBe("Read, create, update, delete and 2 more")
  })
})

describe("action scopes", () => {
  const toActionScope = (key: string): ScopeRead => ({
    ...integrationReadScope,
    id: key,
    name: `action:${key}:execute`,
    resource: "action",
    action: "execute",
    source_ref: key.includes("*") ? null : key,
  })
  const wildcard = toActionScope("*")
  const okta = toActionScope("tools.okta.list_users")
  const http = toActionScope("core.http_request")
  const scopes = [wildcard, okta, http]

  it("reads None, All, and Selected from the selection", () => {
    expect(getActionAccessMode(scopes, new Set())).toBe("none")
    expect(getActionAccessMode(scopes, new Set([wildcard.id]))).toBe("all")
    expect(getActionAccessMode(scopes, new Set([okta.id]))).toBe("selected")
  })

  it("grants all actions through the wildcard when it is seeded", () => {
    expect(wildcard.name).toBe(ALL_ACTIONS_SCOPE_NAME)
    expect(getAllActionsScopeIds(scopes)).toEqual([wildcard.id])
    expect(getAllActionsScopeIds([okta, http])).toEqual([okta.id, http.id])
    expect(getActionAccessMode([okta, http], new Set([okta.id, http.id]))).toBe(
      "all"
    )
  })

  it("groups actions by integration", () => {
    expect(getActionScopeGroup(okta)).toBe("tools.okta")
    expect(getActionScopeGroup(http)).toBe("core")
    expect(getActionScopeGroup(integrationReadScope)).toBeNull()
  })

  it("keys a seeded prefix wildcard by its pattern", () => {
    const coreWildcard: ScopeRead = {
      ...okta,
      id: "core-wildcard",
      name: "action:core.*:execute",
      resource: "action:core",
      source_ref: null,
    }
    expect(getActionScopeKey(coreWildcard)).toBe("core.*")
    expect(getActionScopeGroup(coreWildcard)).toBe("core")
  })
})
