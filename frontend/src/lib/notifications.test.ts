import { describeSender, isAppLink, senderInitials } from "@/lib/notifications"

describe("isAppLink", () => {
  it.each([
    "/workspaces/w/cases/c",
    "/workspaces/w/inbox?filter=unread",
    "/organization/settings/rbac",
    "/workspaces/w/",
  ])("accepts the app path %s", (link) => {
    expect(isAppLink(link)).toBe(true)
  })

  it.each([
    "https://evil.example.com",
    "//evil.example.com",
    "/\t/evil.example.com",
    "/\\evil.example.com",
    "javascript:alert(1)",
    "/ /evil",
  ])("rejects %s", (link) => {
    expect(isAppLink(link)).toBe(false)
  })
})

describe("isAppLink and API routes", () => {
  it.each(["/api/auth/oauth/connect", "/API?x=1", "/api"])(
    "rejects the API route %s",
    (link) => {
      expect(isAppLink(link)).toBe(false)
    }
  )

  it("rejects any path the proxy routes to the API", () => {
    expect(isAppLink("/apis-and-more")).toBe(false)
  })
})

describe("describeSender", () => {
  it.each([
    [{ actor_type: "user" as const, actor_name: "Alex Kim" }, "Alex Kim"],
    [
      {
        actor_type: "user" as const,
        actor_name: "Alex Kim",
        actor_via: "workflow" as const,
      },
      "Alex Kim via a workflow",
    ],
    [{ actor_type: "agent" as const, actor_name: null }, "An agent"],
    [
      { actor_type: "system" as const, actor_via: "workflow" as const },
      "Tracecat via a workflow",
    ],
  ])("describes %p as %s", (item, expected) => {
    expect(describeSender(item)).toBe(expected)
  })
})

describe("isAppLink and dot segments", () => {
  it.each([
    "/x/../api/x",
    "/%2e%2e/api/x",
    "/./api/x",
    "/apix",
    "/a/../../api",
    "/%2Fapi/x",
    "/%61pi/x",
    "/x/..%2Fapi",
    "/workspaces//api",
    "/authorize?client_id=x",
    "/mcp",
    "/workspaces",
    "/workspaces/%E0%A4%A",
  ])("rejects %s, which resolves to an API route", (link) => {
    expect(isAppLink(link)).toBe(false)
  })
})

describe("senderInitials", () => {
  it.each([
    ["Alex Kim", "AK"],
    ["dev@tracecat.com", "D"],
    ["", "?"],
  ])("gives %s the initials %s", (name, initials) => {
    expect(senderInitials(name)).toBe(initials)
  })
})
