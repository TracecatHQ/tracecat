import { render, screen } from "@testing-library/react"
import type { ReactNode } from "react"
import WorkspaceCasesSettingsPage from "@/app/workspaces/[workspaceId]/general/cases/page"

let scopes: Record<string, boolean> = {}
let entitled = false

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => scopes[scope] ?? false,
}))
jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({ hasEntitlement: () => entitled }),
}))
jest.mock("@/components/settings/workspace-settings-page", () => ({
  WorkspaceSettingsPage: ({
    children,
  }: {
    children: (workspace: { id: string }) => ReactNode
  }) => <div>{children({ id: "workspace-1" })}</div>,
}))
jest.mock("@/components/settings/workspace-case-settings", () => ({
  WorkspaceCaseSettings: () => <div>case settings</div>,
}))
jest.mock("@/components/settings/case-transfer-settings", () => ({
  CaseTransferSettings: ({
    canExport,
    canImport,
  }: {
    canExport: boolean
    canImport: boolean
  }) => (
    <div>
      transfer export={String(canExport)} import={String(canImport)}
    </div>
  ),
}))

describe("WorkspaceCasesSettingsPage", () => {
  beforeEach(() => {
    scopes = {}
    entitled = false
  })

  it("hides export and import without the scopes or the entitlement", () => {
    const { unmount } = render(<WorkspaceCasesSettingsPage />)
    expect(screen.getByText("case settings")).toBeInTheDocument()
    expect(screen.queryByText(/transfer/)).toBeNull()
    unmount()

    scopes["case:import"] = true
    render(<WorkspaceCasesSettingsPage />)
    expect(screen.queryByText(/transfer/)).toBeNull()
  })

  it("shows export and import as sections for those allowed", () => {
    scopes["case:import"] = true
    entitled = true
    render(<WorkspaceCasesSettingsPage />)
    expect(screen.getByText("case settings")).toBeInTheDocument()
    expect(
      screen.getByText("transfer export=false import=true")
    ).toBeInTheDocument()
  })
})
