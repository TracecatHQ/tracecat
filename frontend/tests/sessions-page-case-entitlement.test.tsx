/**
 * @jest-environment jsdom
 */

import { render } from "@testing-library/react"
import SessionsPage from "@/app/workspaces/[workspaceId]/sessions/page"

const CASE_ID = "11111111-1111-4111-8111-111111111111"
const mockUseSessions = jest.fn()
let mockCaseAddonsEnabled = false
let mockEntitlementsLoading = false

jest.mock("next/navigation", () => ({
  usePathname: () => "/workspaces/workspace-test/sessions",
  useRouter: () => ({ replace: jest.fn() }),
  useSearchParams: () => new URLSearchParams({ caseId: CASE_ID }),
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => true,
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (key: string) =>
      key === "case_addons" && mockCaseAddonsEnabled,
    isLoading: mockEntitlementsLoading,
  }),
}))

jest.mock("@/hooks/use-sessions", () => ({
  useSessions: (options: unknown) => {
    mockUseSessions(options)
    return { sessions: [] }
  },
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-test",
}))

jest.mock("@/hooks/use-saved-views", () => ({
  useSavedViews: () => ({
    builtin: [],
    personal: [],
    shared: [],
    pinned: [],
    savedViewsEnabled: false,
    isLoading: false,
  }),
  useActiveSavedView: () => ({
    viewId: null,
    view: null,
    isLoading: false,
    isMissing: false,
    selectView: jest.fn(),
  }),
  useSavedViewControls: () => ({}),
}))

jest.mock("@/components/views/saved-view-switcher", () => ({
  SavedViewActions: () => null,
  SavedViewEditorPanel: () => null,
  SavedViewMenu: () => null,
  useSavedViewEditor: () => ({ mode: null, open: jest.fn(), close: jest.fn() }),
}))

jest.mock("@/components/sessions/sessions-header", () => ({
  hasSessionFilters: () => false,
}))

jest.mock("@/components/sessions", () => ({
  SessionsLayout: ({ caseId }: { caseId: string | null }) => (
    <div data-testid="case-filter">{caseId ?? "none"}</div>
  ),
}))

describe("Sessions page case filter entitlement", () => {
  beforeEach(() => {
    mockUseSessions.mockClear()
    mockCaseAddonsEnabled = false
    mockEntitlementsLoading = false
  })

  it("ignores the case filter without case add-ons", () => {
    const { getByTestId } = render(<SessionsPage />)

    expect(mockUseSessions).toHaveBeenLastCalledWith(
      expect.objectContaining({ caseId: null, enabled: true })
    )
    expect(getByTestId("case-filter")).toHaveTextContent("none")
  })

  it("applies the case filter with case add-ons", () => {
    mockCaseAddonsEnabled = true
    const { getByTestId } = render(<SessionsPage />)

    expect(mockUseSessions).toHaveBeenLastCalledWith(
      expect.objectContaining({ caseId: CASE_ID, enabled: true })
    )
    expect(getByTestId("case-filter")).toHaveTextContent(CASE_ID)
  })

  it("waits for entitlements before fetching a case-filtered sessions list", () => {
    mockEntitlementsLoading = true
    render(<SessionsPage />)

    expect(mockUseSessions).toHaveBeenLastCalledWith(
      expect.objectContaining({ enabled: false })
    )
  })
})
