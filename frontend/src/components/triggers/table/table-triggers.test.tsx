import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ReactNode } from "react"
import {
  type TableRead,
  type TriggerRead,
  triggersCreateTrigger,
  triggersGetTrigger,
  triggersListTriggers,
  triggersUpdateTrigger,
} from "@/client"
import { CreateTriggerDialog } from "@/components/triggers/create-trigger-dialog"
import { describeTableTrigger } from "@/components/triggers/table/table-trigger-details"
import { TriggerDetail } from "@/components/triggers/trigger-detail"
import { WorkspaceTriggers } from "@/components/triggers/workspace-triggers"
import { TooltipProvider } from "@/components/ui/tooltip"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  $WebhookMethod: { enum: ["GET", "POST"] },
  $ReasoningLevel: {
    enum: ["off", "minimal", "low", "medium", "high", "xhigh", "max"],
  },
  $WebhookStatus: { enum: ["online", "offline"] },
  triggersCreateTrigger: jest.fn(),
  triggersGetTrigger: jest.fn(),
  triggersListTriggers: jest.fn(),
  triggersUpdateTrigger: jest.fn(),
}))

let scopes: Record<string, boolean | undefined> = {}
let entitled = true
const push = jest.fn()

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => scopes[scope],
}))
jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (key: string) => key !== "table_triggers" || entitled,
    hasEntitlementData: true,
    isLoading: false,
  }),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))
jest.mock("next/navigation", () => ({
  useRouter: () => ({ push, replace: jest.fn() }),
  usePathname: () => "/workspaces/workspace-1/triggers",
  useSearchParams: () => new URLSearchParams(),
}))
jest.mock("@/components/ui/use-toast", () => ({ toast: jest.fn() }))
jest.mock("@/components/loading/spinner", () => ({
  CenteredSpinner: () => <div>Loading</div>,
}))
// The list-value input, as a text box of comma-separated values.
jest.mock("@/components/tags-input", () => ({
  MultiTagCommandInput: ({
    value,
    onChange,
  }: {
    value: string[]
    onChange: (value: string[]) => void
  }) => (
    <input
      aria-label="Values"
      value={value.join(",")}
      onChange={(event) =>
        onChange(event.target.value.split(",").filter(Boolean))
      }
    />
  ),
}))

const TABLE: TableRead = {
  id: "table-1",
  name: "alerts",
  columns: [
    { id: "col-1", name: "severity", type: "SELECT", options: ["low", "high"] },
    { id: "col-2", name: "score", type: "INTEGER" },
    { id: "col-3", name: "raw", type: "JSONB" },
  ],
}
jest.mock("@/lib/hooks", () => ({
  useWorkflowManager: () => ({ workflows: [], workflowsLoading: false }),
  useListTables: () => ({
    tables: [{ id: "table-1", name: "alerts" }],
    tablesIsLoading: false,
  }),
  useGetTable: ({ tableId }: { tableId: string }) => ({
    table: tableId ? TABLE : undefined,
    tableIsLoading: false,
    tableError: null,
  }),
}))

const TABLE_TRIGGER: TriggerRead = {
  id: "trigger-9",
  kind: "table",
  name: "High alerts",
  status: "offline",
  config: {
    kind: "table",
    table_id: "table-1",
    table_name: "alerts",
    operations: ["insert", "update"],
    filter: {
      and: [
        { field: "severity", op: "eq", value: "high" },
        { field: "score", op: "gte", value: 50 },
      ],
    },
    filter_error: null,
  },
  bindings: [],
  created_at: "2026-11-30T00:00:00Z",
  updated_at: "2026-11-30T00:00:00Z",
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

async function pick(
  user: ReturnType<typeof userEvent.setup>,
  combobox: string,
  option: string
) {
  await user.click(screen.getByRole("combobox", { name: combobox }))
  await user.click(await screen.findByRole("option", { name: option }))
}

beforeEach(() => {
  jest.clearAllMocks()
  entitled = true
  scopes = {
    "trigger:read": true,
    "trigger:create": true,
    "trigger:update": true,
    "trigger:delete": true,
    "table:read": true,
  }
})

describe("Table triggers", () => {
  // jsdom lacks the pointer capture API that Radix Select calls on open.
  beforeAll(() => {
    Element.prototype.hasPointerCapture = () => false
    Element.prototype.releasePointerCapture = () => {}
    Element.prototype.scrollIntoView = () => {}
  })

  it("is not offered without the plan feature", () => {
    entitled = false
    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    expect(screen.getByRole("button", { name: /Schedule/ })).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /Table/ })).toBeNull()
  })

  it("needs table:read to create", () => {
    scopes["table:read"] = false
    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    expect(screen.getByRole("button", { name: /Table/ })).toBeDisabled()
  })

  it("creates one with operations and typed column conditions", async () => {
    const user = userEvent.setup()
    jest.mocked(triggersCreateTrigger).mockResolvedValue(TABLE_TRIGGER)
    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Table/ }))
    await user.type(screen.getByLabelText("Name"), "High alerts")
    await pick(user, "Table", "alerts")
    await user.click(screen.getByLabelText("Row updated"))

    await user.click(screen.getByRole("button", { name: "Add condition" }))
    // A JSON column can't be filtered on, so it isn't offered.
    await user.click(
      screen.getByRole("combobox", { name: "Condition 1 column" })
    )
    expect(screen.queryByRole("option", { name: "raw" })).toBeNull()
    await user.click(await screen.findByRole("option", { name: "severity" }))
    await pick(user, "Condition 1 operation", "is any of")
    await user.click(screen.getByLabelText("Values"))
    await user.paste("high,low")

    await user.click(screen.getByRole("button", { name: "Add condition" }))
    await pick(user, "Condition 2 column", "score")
    await pick(user, "Condition 2 operation", "is at least")
    await user.type(screen.getByLabelText("Condition 2 value"), "50")

    await user.click(screen.getByRole("button", { name: "Add condition" }))
    await pick(user, "Condition 3 column", "created_at")
    await pick(user, "Condition 3 operation", "is not empty")

    await user.click(screen.getByRole("button", { name: "Any" }))
    await user.click(screen.getByRole("button", { name: "Create trigger" }))

    await waitFor(() => expect(triggersCreateTrigger).toHaveBeenCalled())
    expect(triggersCreateTrigger).toHaveBeenCalledWith({
      workspaceId: "workspace-1",
      requestBody: {
        name: "High alerts",
        config: {
          kind: "table",
          table_id: "table-1",
          operations: ["insert", "update"],
          filter: {
            or: [
              { field: "severity", op: "in", value: ["high", "low"] },
              { field: "score", op: "gte", value: 50 },
              { not: { field: "created_at", op: "is_null" } },
            ],
          },
        },
      },
    })
    expect(push).toHaveBeenCalledWith(
      "/workspaces/workspace-1/triggers/trigger-9"
    )
    // About 20 interactions: slower than the default 5 s on a loaded machine.
  }, 20_000)

  it("checks the form before asking the API", async () => {
    const user = userEvent.setup()
    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Table/ }))
    await user.type(screen.getByLabelText("Name"), "High alerts")
    await user.click(screen.getByLabelText("Row inserted"))
    await user.click(screen.getByRole("button", { name: "Create trigger" }))

    expect(await screen.findByText("Pick a table.")).toBeInTheDocument()
    expect(
      screen.getByText("Pick at least one row change.")
    ).toBeInTheDocument()

    await pick(user, "Table", "alerts")
    await user.click(screen.getByLabelText("Row inserted"))
    await user.click(screen.getByRole("button", { name: "Add condition" }))
    await pick(user, "Condition 1 column", "score")
    await user.click(screen.getByRole("button", { name: "Create trigger" }))

    expect(
      within(screen.getByRole("group", { name: "Condition 1" })).getByText(
        "Enter a value."
      )
    ).toBeInTheDocument()
    expect(triggersCreateTrigger).not.toHaveBeenCalled()
  })

  it("shows the API's filter error on the condition it names", async () => {
    const user = userEvent.setup()
    jest.mocked(triggersCreateTrigger).mockRejectedValue(
      Object.assign(new Error("Bad Request"), {
        status: 400,
        body: {
          detail: {
            code: "invalid",
            message:
              "Invalid filter condition for field 'score' with operation 'eq': value is invalid for number",
          },
        },
      })
    )
    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Table/ }))
    await user.type(screen.getByLabelText("Name"), "High alerts")
    await pick(user, "Table", "alerts")
    await user.click(screen.getByRole("button", { name: "Add condition" }))
    await pick(user, "Condition 1 column", "score")
    await user.type(screen.getByLabelText("Condition 1 value"), "ten")
    await user.click(screen.getByRole("button", { name: "Create trigger" }))

    expect(
      await within(
        screen.getByRole("group", { name: "Condition 1" })
      ).findByText(/value is invalid for number/)
    ).toBeInTheDocument()
    expect(
      jest.mocked(triggersCreateTrigger).mock.calls[0][0].requestBody
    ).toMatchObject({
      config: { filter: { field: "score", op: "eq", value: "ten" } },
    })
  })

  it("lists one with its table, operations and filter", async () => {
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValue({ items: [TABLE_TRIGGER], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    const row = await screen.findByRole("link", { name: /High alerts/ })
    expect(row).toHaveTextContent("Table")
    expect(row).toHaveTextContent("alerts · insert, update · filtered")
  })

  it("says when a deleted column broke the filter", () => {
    expect(
      describeTableTrigger({
        ...TABLE_TRIGGER,
        config: {
          ...TABLE_TRIGGER.config,
          kind: "table",
          table_id: "table-1",
          table_name: "alerts",
          operations: ["insert"],
          filter_error: "The filter uses a deleted column.",
        },
      })
    ).toBe("alerts · insert · filter matches nothing")
  })

  it("shows its settings in words and the stored filter's error", async () => {
    jest.mocked(triggersGetTrigger).mockResolvedValue({
      ...TABLE_TRIGGER,
      config: {
        kind: "table",
        table_id: "table-1",
        table_name: "alerts",
        operations: ["update"],
        filter: {
          field: "6f1c2a7e-3b4d-4e5f-9a1b-2c3d4e5f6a7b",
          op: "eq",
          value: "x",
        },
        filter_error:
          "The filter uses a deleted column, so the trigger matches no rows. Replace the filter to fix it.",
      },
    })

    renderWithClient(<TriggerDetail triggerId="trigger-9" />)

    expect(await screen.findByRole("link", { name: "alerts" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/tables/table-1"
    )
    expect(screen.getByText("Update")).toBeInTheDocument()
    expect(screen.getByText('(deleted column) is "x"')).toBeInTheDocument()
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The filter uses a deleted column"
    )
    // No stopped events: the kind doesn't record them.
    expect(screen.queryByRole("tab", { name: /Stopped events/ })).toBeNull()
    expect(screen.getByRole("tab", { name: "Runs" })).toBeInTheDocument()
  })

  it("edits operations and conditions, not the table", async () => {
    const user = userEvent.setup()
    jest.mocked(triggersGetTrigger).mockResolvedValue(TABLE_TRIGGER)
    jest.mocked(triggersUpdateTrigger).mockResolvedValue(TABLE_TRIGGER)

    renderWithClient(<TriggerDetail triggerId="trigger-9" />)

    // A top-level group shows one condition per line.
    expect(await screen.findByText("All of")).toBeInTheDocument()
    expect(
      screen.getAllByRole("listitem").map((item) => item.textContent)
    ).toEqual(['severity is "high"', "score ≥ 50"])
    await user.click(screen.getByRole("button", { name: "Edit settings" }))

    const dialog = await screen.findByRole("dialog")
    expect(within(dialog).queryByRole("combobox", { name: "Table" })).toBeNull()
    expect(
      within(dialog).getByRole("combobox", { name: "Condition 1 column" })
    ).toHaveTextContent("severity")
    await user.click(within(dialog).getByLabelText("Row updated"))
    await user.click(
      within(dialog).getByRole("button", { name: "Remove condition 1" })
    )
    await user.click(within(dialog).getByRole("button", { name: "Save" }))

    await waitFor(() => expect(triggersUpdateTrigger).toHaveBeenCalled())
    expect(triggersUpdateTrigger).toHaveBeenCalledWith({
      workspaceId: "workspace-1",
      triggerId: "trigger-9",
      requestBody: {
        config: {
          kind: "table",
          table_id: "table-1",
          operations: ["insert"],
          filter: { field: "score", op: "gte", value: 50 },
        },
      },
    })
  })

  it("keeps a nested filter it can't edit unless replaced", async () => {
    const user = userEvent.setup()
    const nested = {
      and: [
        { field: "score", op: "gt" as const, value: 1 },
        {
          or: [
            { field: "severity", op: "eq" as const, value: "high" },
            { field: "severity", op: "eq" as const, value: "low" },
          ],
        },
      ],
    }
    jest.mocked(triggersGetTrigger).mockResolvedValue({
      ...TABLE_TRIGGER,
      config: {
        ...TABLE_TRIGGER.config,
        kind: "table",
        table_id: "table-1",
        table_name: "alerts",
        operations: ["insert"],
        filter: nested,
      },
    })
    jest.mocked(triggersUpdateTrigger).mockResolvedValue(TABLE_TRIGGER)

    renderWithClient(<TriggerDetail triggerId="trigger-9" />)
    await user.click(
      await screen.findByRole("button", { name: "Edit settings" })
    )
    const dialog = await screen.findByRole("dialog")
    expect(
      within(dialog).getByText(/This form can't edit this filter/)
    ).toBeInTheDocument()
    await user.click(within(dialog).getByRole("button", { name: "Save" }))

    await waitFor(() => expect(triggersUpdateTrigger).toHaveBeenCalled())
    expect(
      jest.mocked(triggersUpdateTrigger).mock.calls[0][0].requestBody.config
    ).toMatchObject({ filter: nested })
  })

  it("hides edit without table:read", async () => {
    scopes["table:read"] = false
    jest.mocked(triggersGetTrigger).mockResolvedValue(TABLE_TRIGGER)

    renderWithClient(<TriggerDetail triggerId="trigger-9" />)

    expect(await screen.findByText("Insert, update")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Edit settings" })).toBeNull()
  })
})
