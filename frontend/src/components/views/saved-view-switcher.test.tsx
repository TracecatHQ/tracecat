import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { AgentSessionViewRead } from "@/client"
import { TooltipProvider } from "@/components/ui/tooltip"
import {
  SavedViewActions,
  type SavedViewEditor,
  SavedViewMenu,
} from "@/components/views/saved-view-switcher"
import type { SavedViewControls } from "@/hooks/use-saved-views"

const pinView = jest.fn()
const unpinView = jest.fn()
const updateWorkspace = jest.fn().mockResolvedValue({})

jest.mock("next/navigation", () => ({
  usePathname: () => "/workspaces/workspace-1/sessions",
}))
jest.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ user: { id: "user-1" } }),
}))
jest.mock("@/providers/scopes", () => ({
  useHasScope: () => true,
}))
jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceDetails: () => ({
    workspace: {
      id: "workspace-1",
      settings: { default_session_view_id: null, default_run_view_id: null },
    },
  }),
}))
jest.mock("@/lib/hooks", () => ({
  useWorkspaceSettings: () => ({
    updateWorkspace,
    isUpdating: false,
  }),
}))
jest.mock("@/hooks/use-saved-views", () => ({
  useSavedViewMutations: () => ({
    deleteView: { mutate: jest.fn() },
    pinView: { mutate: pinView },
    unpinView: { mutate: unpinView },
  }),
}))

const BUILTIN = {
  id: "approval_required",
  kind: "builtin",
  name: "Approval required",
  visibility: "workspace",
  can_edit: false,
  pinned: false,
  query: { status: ["approval_required"] },
} as unknown as AgentSessionViewRead

function controls(savedViewsEnabled: boolean): SavedViewControls {
  return {
    active: {
      viewId: null,
      view: null,
      isLoading: false,
      isMissing: false,
      isUsingDefault: false,
      selectView: jest.fn(),
    },
    lists: {
      builtins: [BUILTIN],
      personal: [],
      shared: [],
      pinned: [],
      savedViewsEnabled,
      isLoading: false,
    },
    isModified: false,
    save: jest.fn(),
    saveAsNew: jest.fn(),
    reset: jest.fn(),
    isSaving: false,
  }
}

function editor(): SavedViewEditor {
  return { mode: null, open: jest.fn(), close: jest.fn() }
}

function renderMenu(viewControls: SavedViewControls, viewEditor = editor()) {
  render(
    <TooltipProvider>
      <SavedViewMenu
        resource="sessions"
        workspaceId="workspace-1"
        controls={viewControls}
        editor={viewEditor}
      />
      <SavedViewActions
        controls={viewControls}
        editor={viewEditor}
        hasFilters
        clearFilters={jest.fn()}
      />
    </TooltipProvider>
  )
  return viewEditor
}

beforeEach(() => {
  jest.clearAllMocks()
})

describe("saved views without the custom views entitlement", () => {
  it("locks creating and saving views", async () => {
    const viewEditor = renderMenu(controls(false))

    expect(
      screen.queryByRole("button", { name: "New view" })
    ).not.toBeInTheDocument()
    const save = screen.getByRole("button", { name: "Save view" })
    expect(save).toBeDisabled()
    expect(save).toHaveAttribute(
      "title",
      "Saved views are an Enterprise feature."
    )
    expect(viewEditor.open).not.toHaveBeenCalled()
  })

  it("still opens and pins the built-in view", async () => {
    const user = userEvent.setup()
    const viewControls = controls(false)
    renderMenu(viewControls)

    await user.click(screen.getByRole("button", { name: "Session views" }))
    expect(
      screen.getByText("Saved views are an Enterprise feature")
    ).toBeInTheDocument()
    expect(
      screen.queryByText("New view from current filters")
    ).not.toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Pin to sidebar" }))
    expect(pinView).toHaveBeenCalledWith(BUILTIN)

    await user.click(screen.getByText("Approval required"))
    expect(viewControls.active.selectView).toHaveBeenCalledWith(
      "approval_required"
    )
  })
})

describe("saved views with the custom views entitlement", () => {
  it("opens the create form from New view and Save view", async () => {
    const user = userEvent.setup()
    const viewEditor = renderMenu(controls(true))

    await user.click(screen.getByRole("button", { name: "Save view" }))
    await user.click(screen.getByRole("button", { name: "Session views" }))
    await user.click(screen.getByText("New view from current filters"))

    await waitFor(() => expect(viewEditor.open).toHaveBeenCalledTimes(2))
    expect(viewEditor.open).toHaveBeenCalledWith({ kind: "create" })
  })

  it("supports setting default session view via right-click on view name", async () => {
    const user = userEvent.setup()
    renderMenu(controls(true))

    await user.click(screen.getByRole("button", { name: "Session views" }))
    fireEvent.contextMenu(screen.getByText("Approval required"))

    await user.click(await screen.findByText("Set as default"))
    await waitFor(() =>
      expect(updateWorkspace).toHaveBeenCalledWith({
        settings: { default_session_view_id: "approval_required" },
      })
    )
  })
})
