import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import {
  CancelablePromise,
  type CaseClosureProperty,
  type WorkspaceRead,
  workspacesGetWorkspace,
  workspacesUpdateWorkspace,
} from "@/client"
import { ClosureRequirementsView } from "@/components/cases/closure-requirements-view"
import { toast } from "@/components/ui/use-toast"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  ...jest.requireActual("@/client"),
  workspacesGetWorkspace: jest.fn(),
  workspacesUpdateWorkspace: jest.fn(),
}))
jest.mock("@/components/ui/use-toast", () => ({ toast: jest.fn() }))
jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({ hasEntitlement: () => true, isLoading: false }),
}))
jest.mock("@/lib/hooks", () => ({
  useCaseFields: () => ({ caseFields: [] }),
  useCaseDropdownDefinitions: () => ({ dropdownDefinitions: [] }),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-test",
}))

function workspaceWith(properties?: CaseClosureProperty[]): WorkspaceRead {
  return {
    id: "workspace-test",
    name: "Test workspace",
    organization_id: "org-test",
    settings: {
      case_closure_required_properties: properties,
      effective_allowed_attachment_extensions: [],
      effective_allowed_attachment_mime_types: [],
    },
  }
}

function renderView(properties?: CaseClosureProperty[]) {
  let workspace = workspaceWith(properties)
  jest
    .mocked(workspacesGetWorkspace)
    .mockImplementation(
      () => new CancelablePromise((resolve) => resolve(workspace))
    )
  jest.mocked(workspacesUpdateWorkspace).mockImplementation((request) => {
    workspace = workspaceWith(
      request.requestBody.settings?.case_closure_required_properties ??
        undefined
    )
    return new CancelablePromise((resolve) => resolve(workspace))
  })
  const queryClient = new QueryClient()
  render(
    <QueryClientProvider client={queryClient}>
      <ClosureRequirementsView />
    </QueryClientProvider>
  )
}

beforeEach(() => {
  jest.clearAllMocks()
})

describe("ClosureRequirementsView", () => {
  it("can enable Verdict even without custom fields or dropdowns", async () => {
    const user = userEvent.setup()
    renderView()

    const verdict = await screen.findByRole("switch", {
      name: "Require Verdict on closure",
    })
    expect(verdict).not.toBeChecked()
    expect(screen.getByText("Built-in property")).toBeInTheDocument()
    await user.click(verdict)

    expect(workspacesUpdateWorkspace).toHaveBeenCalledWith({
      workspaceId: "workspace-test",
      requestBody: {
        settings: { case_closure_required_properties: ["verdict"] },
      },
    })
    await waitFor(() => {
      expect(
        screen.getByRole("switch", { name: "Require Verdict on closure" })
      ).toBeChecked()
      expect(jest.mocked(workspacesGetWorkspace).mock.calls).toHaveLength(2)
    })
  })

  it("can disable a saved Verdict requirement", async () => {
    const user = userEvent.setup()
    renderView(["verdict"])
    const verdict = await screen.findByRole("switch", {
      name: "Require Verdict on closure",
    })
    expect(verdict).toBeChecked()
    await user.click(verdict)

    expect(workspacesUpdateWorkspace).toHaveBeenCalledWith({
      workspaceId: "workspace-test",
      requestBody: { settings: { case_closure_required_properties: [] } },
    })
    await waitFor(() =>
      expect(
        screen.getByRole("switch", { name: "Require Verdict on closure" })
      ).not.toBeChecked()
    )
  })

  it("keeps the saved setting and displays an error when saving fails", async () => {
    const user = userEvent.setup()
    renderView(["verdict"])
    jest
      .mocked(workspacesUpdateWorkspace)
      .mockImplementationOnce(
        () =>
          new CancelablePromise((_resolve, reject) =>
            reject(new Error("Update failed"))
          )
      )
    const verdict = await screen.findByRole("switch", {
      name: "Require Verdict on closure",
    })

    await user.click(verdict)

    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          variant: "destructive",
          title: "Failed to update",
        })
      )
    )
    expect(verdict).toBeChecked()
  })
})
