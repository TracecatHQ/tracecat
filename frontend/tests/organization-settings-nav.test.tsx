import { render, screen } from "@testing-library/react"
import { useOrganizationSettingsNav } from "@/components/sidebar/settings-nav"

let mockScopes: Record<string, boolean> = {}
let mockEntitlements: Record<string, boolean> = {}

jest.mock("next/navigation", () => ({
  usePathname: () => "/organization/vcs",
}))
jest.mock("@/hooks/use-mobile", () => ({ useIsMobile: () => false }))
jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => mockScopes[scope] ?? false,
}))
jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlementData: true,
    isLoading: false,
    hasEntitlement: (key: string) => mockEntitlements[key] ?? false,
  }),
}))

function OrganizationNav() {
  const items = useOrganizationSettingsNav().filter((item) => item.visible)
  return (
    <ul>
      {items.map((item) => (
        <li key={item.url}>
          <a href={item.url}>{item.title}</a>
          {item.locked ? <span>Requires upgrade</span> : null}
        </li>
      ))}
    </ul>
  )
}

function renderSidebar() {
  render(<OrganizationNav />)
}

function gitProvidersItem() {
  return screen.getByRole("link", { name: "Git providers" }).closest("li")
}

beforeEach(() => {
  mockScopes = { "org:vcs:read": true }
  mockEntitlements = { git_sync: true }
})

describe("organization settings nav", () => {
  it("labels the VCS route as Git providers", () => {
    renderSidebar()

    expect(screen.getByRole("link", { name: "Git providers" })).toHaveAttribute(
      "href",
      "/organization/vcs"
    )
    expect(screen.queryByRole("link", { name: /git sync/i })).toBeNull()
    expect(gitProvidersItem()).not.toHaveTextContent("Requires upgrade")
  })

  it("hides Git providers without org settings access", () => {
    mockScopes = {}

    renderSidebar()

    expect(screen.queryByRole("link", { name: "Git providers" })).toBeNull()
  })

  it("locks Git providers when the plan lacks Git Sync", () => {
    mockEntitlements = {}

    renderSidebar()

    expect(gitProvidersItem()).toHaveTextContent("Requires upgrade")
  })
})
