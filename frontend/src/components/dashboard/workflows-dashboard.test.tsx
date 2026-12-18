import { fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ContentPackRead, WorkflowDirectoryItem } from "@/client"
import { WorkflowsDashboard } from "@/components/dashboard/workflows-dashboard"
import { QueryClient, QueryClientProvider } from "@/lib/query"

// The workflow list and directory APIs return short `wf_` ids; the content
// pack install map holds the UUID. This pair is the backend's encoding.
const WORKFLOW_UUID = "6f1c2a7e-3b4d-4e5f-9a1b-2c3d4e5f6a7b"
const WORKFLOW_SHORT_ID = "wf_3nF1fBrbY6AIX7Mr2qhEpR"

const mockSearchParams = { current: new URLSearchParams() }
const mockUseContentPack = jest.fn()
let mockCanReadAgents = true
let mockBuiltinFlagOn = true

// The builtin-content-pack flag is on; app info decides single- vs multi-tenant.
jest.mock("@/hooks/use-feature-flags", () => ({
  useFeatureFlag: () => ({
    isFeatureEnabled: (flag: string) =>
      mockBuiltinFlagOn && flag === "builtin-content-pack",
    isLoading: false,
    hasFeatureData: true,
  }),
}))

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn(), replace: jest.fn() }),
  usePathname: () => "/workspaces/workspace-1/workflows",
  useSearchParams: () => mockSearchParams.current,
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

jest.mock("@/components/auth/scope-guard", () => ({
  ...jest.requireActual("@/components/auth/scope-guard"),
  useScopeCheck: (scope: string) =>
    scope === "agent:read" ? mockCanReadAgents : true,
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: () => false,
    isLoading: false,
    hasEntitlementData: true,
  }),
}))

jest.mock("@/hooks/use-managed-resources", () => ({
  useManagedResources: () => ({
    managedResources: [],
    detachedCopies: [],
    isLoading: false,
    isManaged: () => false,
    getManaged: () => undefined,
    getDetachedCopy: () => undefined,
  }),
}))

const WORKFLOW_ITEM: WorkflowDirectoryItem = {
  type: "workflow",
  id: WORKFLOW_SHORT_ID,
  title: "Okta inventory",
  description: "",
  status: "online",
  icon_url: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  version: 1,
  alias: "tc_inventory_okta",
  tags: [],
}

jest.mock("@/hooks/pagination/use-workflows-pagination", () => ({
  useWorkflowsPagination: () => ({
    data: [WORKFLOW_ITEM],
    isLoading: false,
    error: null,
    hasNextPage: false,
    hasPreviousPage: false,
    totalEstimate: 1,
    goToNextPage: jest.fn(),
    goToPreviousPage: jest.fn(),
    goToFirstPage: jest.fn(),
  }),
}))

jest.mock("@/lib/hooks", () => ({
  ...jest.requireActual("@/lib/hooks"),
  useAppInfo: () => ({ appInfo: { ee_multi_tenant: false } }),
  useWorkflowManager: () => ({
    createWorkflow: jest.fn(),
    moveWorkflow: jest.fn(),
    addWorkflowTag: jest.fn(),
    removeWorkflowTag: jest.fn(),
  }),
  useFolders: () => ({ folders: [], foldersIsLoading: false }),
  useWorkflowTags: () => ({ tags: [], tagsIsLoading: false }),
  useGetDirectoryItems: () => ({
    directoryItems: [WORKFLOW_ITEM],
    directoryItemsIsLoading: false,
    directoryItemsError: null,
  }),
  useOrgAppSettings: () => ({ appSettings: undefined }),
}))

const PACK = {
  connections: [
    {
      id: "okta",
      name: "Okta",
      category: "identity",
      namespace: "tools.okta",
      status: "not_connected",
      auth: [],
    },
  ],
  skills: [],
  agents: [],
  workflows: [
    {
      alias: "tc_inventory_okta",
      title: "Okta inventory",
      description: "",
      installed: true,
      active: false,
      ready: false,
      requires: ["okta"],
      missing_connections: ["okta"],
      schedules: [],
      online: false,
    },
  ],
  install: {
    installed: true,
    workflow_ids: { tc_inventory_okta: WORKFLOW_UUID },
  },
} as unknown as ContentPackRead

jest.mock("@/hooks/use-content-pack", () => ({
  ...jest.requireActual("@/hooks/use-content-pack"),
  useContentPack: (...args: unknown[]) => mockUseContentPack(...args),
}))

function renderDashboard() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <WorkflowsDashboard />
    </QueryClientProvider>
  )
}

describe("WorkflowsDashboard built-in readiness", () => {
  beforeEach(() => {
    mockSearchParams.current = new URLSearchParams()
    mockCanReadAgents = true
    mockBuiltinFlagOn = true
    mockUseContentPack.mockReset().mockReturnValue({ contentPack: PACK })
  })

  it("offers the same workflow actions from the overflow and context menus", async () => {
    const user = userEvent.setup()
    renderDashboard()

    await user.click(screen.getByRole("button", { name: "Open menu" }))
    expect(
      screen.getByRole("menuitem", { name: "Rename workflow" })
    ).toBeVisible()
    await user.keyboard("{Escape}")

    fireEvent.contextMenu(screen.getByText("Okta inventory"))
    expect(
      await screen.findByRole("menuitem", { name: "Rename workflow" })
    ).toBeVisible()
  })

  it("aligns workflow rows to the shared list gutter", () => {
    mockSearchParams.current = new URLSearchParams("view=list")
    renderDashboard()

    const workflow = screen.getByText("Okta inventory")
    const row = workflow.closest('[class~="group/item"]')

    expect(row).toHaveClass("pl-3", "pr-4", "gap-2")
    expect(workflow.closest("button")).toHaveClass("ml-2")
  })

  it.each([
    ["folder", ""],
    ["list", "view=list"],
  ])("shows readiness for a wf_ id in %s view", (_view, query) => {
    mockSearchParams.current = new URLSearchParams(query)

    renderDashboard()

    expect(mockUseContentPack).toHaveBeenCalledTimes(1)
    expect(mockUseContentPack).toHaveBeenCalledWith("workspace-1", {
      enabled: true,
    })
    expect(screen.getByText("Okta inventory")).toBeInTheDocument()
    expect(screen.getByRole("img", { name: "Not ready" })).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Connect Okta" })
    ).toBeInTheDocument()
  })

  it.each([
    { reason: "agent:read denied", canReadAgents: false, flagEnabled: true },
    { reason: "flag disabled", canReadAgents: true, flagEnabled: false },
  ])(
    "does not expose readiness when $reason",
    ({ canReadAgents, flagEnabled }) => {
      mockCanReadAgents = canReadAgents
      mockBuiltinFlagOn = flagEnabled

      renderDashboard()

      expect(mockUseContentPack).toHaveBeenCalledWith("workspace-1", {
        enabled: false,
      })
      expect(
        screen.queryByRole("img", { name: "Not ready" })
      ).not.toBeInTheDocument()
    }
  )
})
