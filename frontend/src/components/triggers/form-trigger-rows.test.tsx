import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { RouterContext } from "next/dist/shared/lib/router-context.shared-runtime"
import type { NextRouter } from "next/router"
import type { ReactNode } from "react"
import {
  type FormReadMinimal,
  formsListForms,
  type TriggerRead,
  triggersListTriggers,
} from "@/client"
import { CreateTriggerDialog } from "@/components/triggers/create-trigger-dialog"
import { WorkspaceTriggers } from "@/components/triggers/workspace-triggers"
import { TooltipProvider } from "@/components/ui/tooltip"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  $WebhookMethod: { enum: ["GET", "POST"] },
  $ReasoningLevel: {
    enum: ["off", "minimal", "low", "medium", "high", "xhigh", "max"],
  },
  $WebhookStatus: { enum: ["online", "offline"] },
  formsListForms: jest.fn(),
  triggersListTriggers: jest.fn(),
}))

let scopes: Record<string, boolean | undefined> = {}
let entitlements: Set<string> = new Set()
let entitlementsFailed = false

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => scopes[scope],
}))
jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (key: string) =>
      !entitlementsFailed && entitlements.has(key),
    hasEntitlementData: !entitlementsFailed,
    isLoading: false,
  }),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))
let searchParams = new URLSearchParams()
jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn(), replace: jest.fn() }),
  usePathname: () => "/workspaces/workspace-1/triggers",
  useSearchParams: () => searchParams,
}))
jest.mock("@/components/ui/use-toast", () => ({ toast: jest.fn() }))
jest.mock("@/lib/hooks", () => ({
  useWorkflowManager: () => ({ workflows: [], workflowsLoading: false }),
}))
jest.mock("@/components/loading/spinner", () => ({
  CenteredSpinner: () => <div>Loading</div>,
}))

const SCHEDULE: TriggerRead = {
  id: "trigger-1",
  kind: "schedule",
  name: "Nightly report",
  status: "online",
  config: {
    kind: "schedule",
    workflow_id: "wf_4itKqkgCZrLhgYiq5L211X",
    schedule_id: "sch-6f1c2a7e3b4d4e5f9a1b2c3d4e5f6a7b",
    cron: "0 2 * * *",
    timeout: 0,
  },
  bindings: [],
  created_at: "2026-11-27T00:00:00Z",
  updated_at: "2026-11-27T00:00:00Z",
}

const FORM: FormReadMinimal = {
  id: "form-1",
  workflow_id: "wf_4itKqkgCZrLhgYiq5L211X",
  workflow_title: "Phishing triage",
  status: "online",
  title: "Report phishing",
  description: null,
  submission_count: 3,
  last_submitted_at: null,
  created_at: "2026-11-27T00:00:00Z",
  updated_at: "2026-11-27T00:00:00Z",
}

// A 4xx: the triggers query's retry handler doesn't retry it.
const TRIGGERS_DENIED = Object.assign(new Error("Denied"), {
  status: 403,
  body: { detail: "Denied" },
})

const CASE_TRIGGER: TriggerRead = {
  id: "trigger-2",
  kind: "case_trigger",
  name: "Closed cases",
  status: "offline",
  config: {
    kind: "case_trigger",
    workflow_id: "wf_4itKqkgCZrLhgYiq5L211X",
    case_trigger_id: "case-trigger-1",
    event_types: ["case_closed"],
    tag_filters: [],
  },
  bindings: [],
  created_at: "2026-11-27T00:00:00Z",
  updated_at: "2026-11-27T00:00:00Z",
}

function renderWithClient(ui: ReactNode) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(ui, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <TooltipProvider>{children}</TooltipProvider>
      </QueryClientProvider>
    ),
  })
}

beforeEach(() => {
  jest.clearAllMocks()
  searchParams = new URLSearchParams()
  entitlements = new Set(["forms"])
  entitlementsFailed = false
  scopes = {
    "trigger:read": true,
    "trigger:create": true,
    "form:read": true,
    "form:update": true,
    "workflow:read": true,
    "workflow:update": true,
    "workflow:execute": true,
    "schedule:create": true,
    "schedule:read": true,
  }
  jest
    .mocked(triggersListTriggers)
    .mockResolvedValue({ items: [SCHEDULE], has_more: false })
})

describe("Forms in the Triggers tab", () => {
  it("lists a form beside the triggers, linking to its Forms page", async () => {
    const offline = {
      ...FORM,
      id: "form-2",
      title: "Access request",
      workflow_title: "Grant access",
      status: "offline" as const,
    }
    jest
      .mocked(formsListForms)
      .mockResolvedValue({ items: [FORM, offline], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    const row = await screen.findByRole("link", { name: /Report phishing/ })
    expect(row).toHaveAttribute("href", "/workspaces/workspace-1/forms/form-1")
    expect(row).toHaveTextContent("Form")
    expect(row).toHaveTextContent("Phishing triage")
    expect(row).toHaveTextContent("Online")
    expect(
      screen.getByRole("link", { name: /Access request/ })
    ).toHaveTextContent("Offline")
    expect(
      screen.getByRole("link", { name: /Nightly report/ })
    ).toBeInTheDocument()
  })

  it("lists forms beside case triggers, with both plan notes", async () => {
    entitlements = new Set()
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [CASE_TRIGGER],
      has_more: false,
      locked: [{ kind: "case_trigger", entitlement: "case_addons", count: 2 }],
    })

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("link", { name: /Closed cases/ })
    ).toHaveTextContent("Case event")
    expect(screen.getByText(/2 case event triggers/)).toBeInTheDocument()
    expect(
      screen.getByText(/Forms aren.t listed because your plan/)
    ).toBeInTheDocument()
    expect(formsListForms).not.toHaveBeenCalled()
  })

  it("filters forms in the browser when the Kind filter selects forms", async () => {
    const user = userEvent.setup()
    searchParams = new URLSearchParams("kind=form")
    const offline = {
      ...FORM,
      id: "form-2",
      title: "Access request",
      status: "offline" as const,
    }
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [SCHEDULE],
      has_more: false,
      counts: [{ kind: "schedule", count: 1 }],
    })
    jest
      .mocked(formsListForms)
      .mockResolvedValue({ items: [FORM, offline], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("button", { name: "Kind values" })
    ).toHaveTextContent("Form")
    await screen.findByRole("link", { name: /Report phishing/ })
    expect(
      screen.getByRole("link", { name: /Report phishing/ })
    ).toBeInTheDocument()
    // The schedule does not match the form filter.
    expect(screen.queryByRole("link", { name: /Nightly report/ })).toBeNull()

    await user.type(
      screen.getByRole("textbox", { name: "Search triggers" }),
      "access"
    )
    expect(
      await screen.findByRole("link", { name: /Access request/ })
    ).toBeInTheDocument()
    await waitFor(() =>
      expect(screen.queryByRole("link", { name: /Report phishing/ })).toBeNull()
    )
    await user.click(screen.getByRole("button", { name: "Add filter" }))
    await user.click(await screen.findByRole("option", { name: "Status" }))
    await user.click(await screen.findByRole("option", { name: "Online" }))
    expect(await screen.findByText("No triggers found")).toBeInTheDocument()
  })

  it("says no forms match under the Form filter, whatever the trigger list holds", async () => {
    const user = userEvent.setup()
    searchParams = new URLSearchParams("kind=form")
    // More trigger pages, and a failed one: neither belongs to the Form filter.
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [SCHEDULE],
      has_more: true,
      next_cursor: "next",
      counts: [{ kind: "schedule", count: 60 }],
    })
    jest
      .mocked(formsListForms)
      .mockResolvedValue({ items: [FORM], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    await user.type(
      await screen.findByRole("textbox", { name: "Search triggers" }),
      "no such form"
    )
    expect(await screen.findByText("No triggers found")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull()
  })

  it("keeps a Form deep link when forms fail to load, and shows the error", async () => {
    searchParams = new URLSearchParams("kind=form")
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [SCHEDULE],
      has_more: false,
      counts: [{ kind: "schedule", count: 1 }],
    })
    jest
      .mocked(formsListForms)
      .mockRejectedValue(Object.assign(new Error("Down"), { status: 500 }))

    renderWithClient(<WorkspaceTriggers />)

    expect(await screen.findByText("Couldn't load forms.")).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Kind values" })
    ).toHaveTextContent("Form")
    expect(screen.queryByRole("link", { name: /Nightly report/ })).toBeNull()
  })

  it("lists a form below a case trigger", async () => {
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValue({ items: [CASE_TRIGGER], has_more: false })
    jest
      .mocked(formsListForms)
      .mockResolvedValue({ items: [FORM], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    const form = await screen.findByRole("link", { name: /Report phishing/ })
    const caseTrigger = screen.getByRole("link", { name: /Closed cases/ })
    expect(
      caseTrigger.compareDocumentPosition(form) &
        Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy()
  })

  it("is read-only: a form row has no controls", async () => {
    jest
      .mocked(formsListForms)
      .mockResolvedValue({ items: [FORM], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    const row = await screen.findByRole("link", { name: /Report phishing/ })
    expect(within(row).queryByRole("button")).not.toBeInTheDocument()
    expect(within(row).queryByRole("switch")).not.toBeInTheDocument()
  })

  it("marks each form row read-only with a lock, not a banner", async () => {
    const user = userEvent.setup()
    jest
      .mocked(formsListForms)
      .mockResolvedValue({ items: [FORM], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    const row = await screen.findByRole("link", { name: /Report phishing/ })
    expect(
      within(row).getByRole("img", { name: "Read-only" })
    ).toBeInTheDocument()
    // The note describes the row once, rather than repeating in its name.
    expect(row).toHaveAccessibleDescription(
      "Managed on the Forms page. An online form starts its workflow on each submission."
    )
    expect(row).not.toHaveAccessibleName(/Managed on the Forms page/)
    expect(screen.queryByText(/Forms are managed on the Forms page/)).toBeNull()
    expect(screen.queryByRole("tooltip")).toBeNull()

    // Keyboard focus on the row shows the note, with no extra tab stop.
    while (document.activeElement !== row) {
      await user.tab()
    }
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Managed on the Forms page. An online form starts its workflow on each submission."
    )
    await user.tab()
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull())
  })

  it("shows one note when focus moves to a row while another lock is hovered", async () => {
    const user = userEvent.setup()
    const other = { ...FORM, id: "form-2", title: "Access request" }
    jest
      .mocked(formsListForms)
      .mockResolvedValue({ items: [FORM, other], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    const row = await screen.findByRole("link", { name: /Report phishing/ })
    const otherRow = screen.getByRole("link", { name: /Access request/ })
    const otherLock = within(otherRow).getByRole("img", { name: "Read-only" })
    await user.hover(otherLock)
    await screen.findByRole("tooltip", {}, { timeout: 2000 })

    while (document.activeElement !== row) {
      await user.tab()
    }
    // The focused row's note is the one open; the hovered one closed.
    const lock = within(row).getByRole("img", { name: "Read-only" })
    await waitFor(() => {
      expect(screen.getAllByRole("tooltip")).toHaveLength(1)
      expect(lock).toHaveAttribute(
        "aria-describedby",
        screen.getByRole("tooltip").id
      )
    })
    expect(otherLock).not.toHaveAttribute("aria-describedby")
  })

  it("doesn't open the form when the note is clicked", async () => {
    const user = userEvent.setup()
    const push = jest.fn()
    // next/link routes through the pages router context.
    const router = {
      push,
      replace: jest.fn(),
      prefetch: jest.fn(() => Promise.resolve()),
      isLocaleDomain: false,
    } as unknown as NextRouter
    jest
      .mocked(formsListForms)
      .mockResolvedValue({ items: [FORM], has_more: false })

    renderWithClient(
      <RouterContext.Provider value={router}>
        <WorkspaceTriggers />
      </RouterContext.Provider>
    )

    const row = await screen.findByRole("link", { name: /Report phishing/ })
    await user.hover(within(row).getByRole("img", { name: "Read-only" }))
    const tooltip = await screen.findByRole("tooltip", {}, { timeout: 2000 })
    await user.click(tooltip.parentElement as HTMLElement)
    expect(push).not.toHaveBeenCalled()

    await user.click(within(row).getByText("Form submissions"))
    expect(push).toHaveBeenCalledWith(
      "/workspaces/workspace-1/forms/form-1",
      expect.anything()
    )
  })

  it("lists forms when the workspace has no triggers", async () => {
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValue({ items: [], has_more: false })
    jest
      .mocked(formsListForms)
      .mockResolvedValue({ items: [FORM], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("link", { name: /Report phishing/ })
    ).toBeInTheDocument()
    expect(screen.queryByText("No triggers yet")).not.toBeInTheDocument()
  })

  it("loads every page of forms", async () => {
    const older = { ...FORM, id: "form-0", title: "Older form" }
    jest
      .mocked(formsListForms)
      .mockResolvedValueOnce({
        items: [FORM],
        has_more: true,
        next_cursor: "cursor-2",
      })
      .mockResolvedValueOnce({ items: [older], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("link", { name: /Older form/ })
    ).toBeInTheDocument()
    expect(formsListForms).toHaveBeenLastCalledWith(
      expect.objectContaining({ cursor: "cursor-2" })
    )
  })

  it("asks for no forms without form:read", async () => {
    scopes = { ...scopes, "form:read": false }

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("link", { name: /Nightly report/ })
    ).toBeInTheDocument()
    expect(formsListForms).not.toHaveBeenCalled()
  })

  it("asks for no forms when the plan lacks them, and says why", async () => {
    entitlements = new Set()

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("link", { name: /Nightly report/ })
    ).toBeInTheDocument()
    expect(formsListForms).not.toHaveBeenCalled()
    expect(
      screen.getByText(/Forms aren.t listed because your plan/)
    ).toBeInTheDocument()
  })

  it("says why forms are missing when the plan lacks them and there are no triggers", async () => {
    entitlements = new Set()
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValue({ items: [], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    expect(await screen.findByText("No triggers yet")).toBeInTheDocument()
    expect(
      screen.getByText(/Forms aren.t listed because your plan/)
    ).toBeInTheDocument()
  })

  it("doesn't claim there are no triggers when the plan check fails", async () => {
    entitlementsFailed = true
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValue({ items: [], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    expect(await screen.findByText("Couldn't load forms.")).toBeInTheDocument()
    expect(screen.queryByText("No triggers yet")).not.toBeInTheDocument()
    expect(formsListForms).not.toHaveBeenCalled()
  })

  it("says nothing about the plan without form:read", async () => {
    entitlements = new Set()
    scopes = { ...scopes, "form:read": false }

    renderWithClient(<WorkspaceTriggers />)

    await screen.findByRole("link", { name: /Nightly report/ })
    expect(
      screen.queryByText(/Forms aren.t listed because your plan/)
    ).not.toBeInTheDocument()
  })

  it("lists no form whose workflow the caller can't see", async () => {
    // form:read alone: the list hides the workflow and the Forms page 404s.
    jest.mocked(formsListForms).mockResolvedValue({
      items: [{ ...FORM, workflow_id: null, workflow_title: null }],
      has_more: false,
    })

    renderWithClient(<WorkspaceTriggers />)

    await screen.findByRole("link", { name: /Nightly report/ })
    expect(formsListForms).toHaveBeenCalled()
    expect(
      screen.queryByRole("link", { name: /Report phishing/ })
    ).not.toBeInTheDocument()
  })

  it("shows the forms error, not the empty state, when there are no triggers", async () => {
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValue({ items: [], has_more: false })
    jest.mocked(formsListForms).mockRejectedValue(new Error("boom"))

    renderWithClient(<WorkspaceTriggers />)

    expect(await screen.findByText("Couldn't load forms.")).toBeInTheDocument()
    expect(screen.queryByText("No triggers yet")).not.toBeInTheDocument()
  })

  it("keeps the forms when triggers fail to load", async () => {
    jest.mocked(triggersListTriggers).mockRejectedValue(TRIGGERS_DENIED)
    jest
      .mocked(formsListForms)
      .mockResolvedValue({ items: [FORM], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("link", { name: /Report phishing/ })
    ).toBeInTheDocument()
    expect(screen.getByText(/Couldn't load all triggers/)).toBeInTheDocument()
  })

  it("says both failed when neither list loads", async () => {
    jest.mocked(triggersListTriggers).mockRejectedValue(TRIGGERS_DENIED)
    jest.mocked(formsListForms).mockRejectedValue(new Error("boom"))

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByText(/Couldn't load triggers\..*Couldn't load forms\./)
    ).toBeInTheDocument()
  })

  it("lists a form whose workflow has an empty title", async () => {
    jest.mocked(formsListForms).mockResolvedValue({
      items: [{ ...FORM, workflow_title: "" }],
      has_more: false,
    })

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("link", { name: /Report phishing/ })
    ).toBeInTheDocument()
  })

  it("keeps the triggers when forms fail to load", async () => {
    jest.mocked(formsListForms).mockRejectedValue(new Error("boom"))

    renderWithClient(<WorkspaceTriggers />)

    expect(await screen.findByText("Couldn't load forms.")).toBeInTheDocument()
    expect(
      screen.getByRole("link", { name: /Nightly report/ })
    ).toBeInTheDocument()
  })
})

describe("Forms under a sort", () => {
  const forms = [
    { ...FORM, id: "form-1", title: "bravo", status: "online" as const },
    { ...FORM, id: "form-2", title: "Alpha", status: "offline" as const },
    { ...FORM, id: "form-3", title: "charlie", status: "offline" as const },
  ]

  async function formTitles(): Promise<string[]> {
    await screen.findByRole("link", { name: /bravo/ })
    return screen
      .getAllByRole("link")
      .map((link) => link.textContent ?? "")
      .flatMap((text) => forms.filter((f) => text.startsWith(f.title)))
      .map((form) => form.title)
  }

  beforeEach(() => {
    jest
      .mocked(formsListForms)
      .mockResolvedValue({ items: forms, has_more: false })
  })

  it.each([
    ["", ["bravo", "Alpha", "charlie"]],
    ["order_by=name&sort=asc", ["Alpha", "bravo", "charlie"]],
    ["order_by=name&sort=desc", ["charlie", "bravo", "Alpha"]],
    ["order_by=status&sort=asc", ["Alpha", "charlie", "bravo"]],
    ["order_by=status&sort=desc", ["bravo", "Alpha", "charlie"]],
    ["order_by=kind&sort=desc", ["bravo", "Alpha", "charlie"]],
  ])(
    "sorts forms among themselves after the triggers (%s)",
    async (query, titles) => {
      searchParams = new URLSearchParams(query)

      renderWithClient(<WorkspaceTriggers />)

      expect(await formTitles()).toEqual(titles)
      const links = screen.getAllByRole("link")
      expect(links[0]).toHaveTextContent("Nightly report")
    }
  )
})

describe("CreateTriggerDialog kind picker", () => {
  it("offers no form kind", () => {
    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    expect(screen.getByRole("button", { name: /Schedule/ })).toBeEnabled()
    expect(
      screen.queryByRole("button", { name: /^Form/ })
    ).not.toBeInTheDocument()
  })
})
