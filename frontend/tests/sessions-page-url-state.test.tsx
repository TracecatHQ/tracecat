/**
 * @jest-environment jsdom
 */

import { render } from "@testing-library/react"
import SessionsPage from "@/app/workspaces/[workspaceId]/sessions/page"

const CASE_ID = "11111111-1111-4111-8111-111111111111"
const mockUseSessions = jest.fn()
const SESSION_ID = "22222222-2222-4222-8222-222222222222"
let mockSearch: Record<string, string> = { caseId: CASE_ID }

jest.mock("next/navigation", () => ({
  usePathname: () => "/workspaces/workspace-test/sessions",
  useRouter: () => ({ replace: jest.fn() }),
  useSearchParams: () => new URLSearchParams(mockSearch),
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => true,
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

jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceDetails: () => ({
    workspace: { id: "workspace-test", settings: {} },
    workspaceLoading: false,
  }),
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

describe("Sessions page URL state", () => {
  beforeEach(() => {
    mockUseSessions.mockClear()
    mockSearch = { caseId: CASE_ID }
  })

  it("applies the case filter on every plan", () => {
    const { getByTestId } = render(<SessionsPage />)

    expect(mockUseSessions).toHaveBeenLastCalledWith(
      expect.objectContaining({ caseId: CASE_ID, initialSelectedId: null })
    )
    expect(getByTestId("case-filter")).toHaveTextContent(CASE_ID)
  })

  it("opens the session named in the URL", () => {
    mockSearch = { session: SESSION_ID }
    render(<SessionsPage />)

    expect(mockUseSessions).toHaveBeenLastCalledWith(
      expect.objectContaining({ caseId: null, initialSelectedId: SESSION_ID })
    )
  })

  it("ignores a session that is not an ID", () => {
    mockSearch = { session: "latest" }
    render(<SessionsPage />)

    expect(mockUseSessions).toHaveBeenLastCalledWith(
      expect.objectContaining({ initialSelectedId: null })
    )
  })
})
