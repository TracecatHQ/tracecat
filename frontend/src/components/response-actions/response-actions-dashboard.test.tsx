import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ManagedResourceRead, ResponseActionRead } from "@/client"
import { ResponseActionsDashboard } from "@/components/response-actions/response-actions-dashboard"

function responseAction(
  id: string,
  title: string,
  kind: ResponseActionRead["kind"] = "workflow"
): ResponseActionRead {
  return {
    id,
    ref: id,
    kind,
    title,
    workflow_alias: "synthetic_workflow",
    agent: kind === "agent" ? "synthetic-agent" : null,
    args: {},
    check: { workflow_alias: "synthetic_check", args: {} },
    revert: null,
    available: true,
    workflow_published: true,
    revertible: false,
    task_count: 0,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  } as ResponseActionRead
}

const RESPONSE_ACTIONS = [
  responseAction("builtin", "Built-in lookup"),
  responseAction("builtin-agent", "Built-in agent", "agent"),
  responseAction("custom", "Custom lookup"),
]

const MANAGED = {
  resource_type: "response_action",
  deployed_tag: "0.1.0",
} as ManagedResourceRead

let mockEditingId: string | null = null
let mockManagedLoading = false
const mockReplace = jest.fn()

function mockGetManaged(type: string, id?: string | null) {
  return type === "response_action" && id?.startsWith("builtin")
    ? MANAGED
    : undefined
}

jest.mock("next/navigation", () => ({
  usePathname: () => "/workspaces/workspace-1/response-actions",
  useRouter: () => ({ replace: mockReplace }),
  useSearchParams: () =>
    new URLSearchParams(mockEditingId ? { edit: mockEditingId } : {}),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => true,
}))

jest.mock("@/hooks/use-managed-resources", () => ({
  useManagedResources: () => ({
    isLoading: mockManagedLoading,
    isManaged: (type: string, id?: string | null) =>
      !mockManagedLoading && mockGetManaged(type, id) !== undefined,
    getManaged: (type: string, id?: string | null) =>
      mockManagedLoading ? undefined : mockGetManaged(type, id),
    getDetachedCopy: () => undefined,
  }),
}))

jest.mock("@/hooks/use-response-actions", () => ({
  RESPONSE_ACTION_EDIT_PARAM: "edit",
  useAllResponseActions: () => ({ responseActions: RESPONSE_ACTIONS }),
  useResponseActions: () => ({
    responseActions: RESPONSE_ACTIONS,
    isLoading: false,
    error: null,
    hasNextPage: false,
    fetchNextPage: jest.fn(),
    isFetchingNextPage: false,
  }),
  useResponseActionMutations: () => ({
    deleteResponseAction: { mutate: jest.fn(), isPending: false },
  }),
}))

function rowOf(title: string): HTMLElement {
  const row = screen
    .getAllByRole("row")
    .find((candidate) => within(candidate).queryByText(title))
  if (!row) throw new Error(`No row titled ${title}`)
  return row
}

describe("ResponseActionsDashboard", () => {
  beforeEach(() => {
    mockEditingId = null
    mockManagedLoading = false
    mockReplace.mockClear()
  })

  it("offers only View on a built-in row", async () => {
    const user = userEvent.setup()
    render(<ResponseActionsDashboard />)
    const row = rowOf("Built-in lookup")

    expect(within(row).getByLabelText(/^Managed/)).toBeInTheDocument()
    await user.click(within(row).getByRole("button", { name: "Open menu" }))

    expect(screen.getByRole("menuitem", { name: "View" })).toBeInTheDocument()
    expect(screen.queryByRole("menuitem", { name: "Edit" })).toBeNull()
    expect(screen.queryByRole("menuitem", { name: /Remove/ })).toBeNull()
  })

  it("still offers Edit and Remove on a custom row", async () => {
    const user = userEvent.setup()
    render(<ResponseActionsDashboard />)
    const row = rowOf("Custom lookup")

    expect(within(row).queryByLabelText(/^Managed/)).toBeNull()
    await user.click(within(row).getByRole("button", { name: "Open menu" }))

    expect(screen.getByRole("menuitem", { name: "Edit" })).toBeInTheDocument()
    expect(screen.getByRole("menuitem", { name: "Remove" })).toBeInTheDocument()
  })

  it.each(["builtin", "builtin-agent"])(
    "shows %s read-only in the drawer",
    async (id) => {
      const user = userEvent.setup()
      mockEditingId = id
      render(<ResponseActionsDashboard />)
      const drawer = screen.getByRole("dialog")

      expect(within(drawer).queryByRole("button", { name: /^Edit/ })).toBeNull()
      expect(within(drawer).queryByRole("button", { name: /^Add/ })).toBeNull()

      await user.hover(within(drawer).getByLabelText(/^Managed/))
      const tooltip = await screen.findByRole("tooltip")
      expect(tooltip).toHaveTextContent("duplicate the workflow it runs")
      expect(tooltip).not.toHaveTextContent(/detach/i)
    }
  )

  it("keeps every edit control for a custom response action", () => {
    mockEditingId = "custom"
    render(<ResponseActionsDashboard />)
    const drawer = screen.getByRole("dialog")

    for (const name of [
      "Edit details",
      "Edit icon",
      "Edit inputs",
      "Edit check",
      "Add revert",
    ]) {
      expect(within(drawer).getByRole("button", { name })).toBeInTheDocument()
    }
  })

  it("offers no edits until it knows what is built in", () => {
    mockManagedLoading = true
    mockEditingId = "builtin"
    render(<ResponseActionsDashboard />)

    expect(
      within(screen.getByRole("dialog")).queryByRole("button", {
        name: /^Edit/,
      })
    ).toBeNull()
  })
})
