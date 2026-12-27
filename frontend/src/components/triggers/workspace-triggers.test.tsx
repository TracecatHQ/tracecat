import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ReactNode } from "react"
import {
  type EventSourceRead,
  type TriggerRead,
  triggersCreateEventSource,
  triggersCreateTrigger,
  triggersCreateTriggerBinding,
  triggersDeleteEventSource,
  triggersGetEventSource,
  triggersGetManagedSnsSettings,
  triggersGetTrigger,
  triggersGetWebhook,
  triggersListEventSources,
  triggersListTriggers,
  triggersUpdateEventSource,
  triggersUpdateTrigger,
  triggersUpdateTriggerBinding,
  type WebhookRead,
} from "@/client"
import { AddTargetDialog } from "@/components/triggers/add-target-dialog"
import { CreateTriggerDialog } from "@/components/triggers/create-trigger-dialog"
import { EventSourcePanel } from "@/components/triggers/object-storage/event-source-panel"
import {
  describeEventSource,
  EVENT_SOURCE_PROVIDER_LIST,
  getEventSourceProvider,
  shellQuote,
} from "@/components/triggers/object-storage/event-source-providers"
import { EventSourcesButton } from "@/components/triggers/object-storage/event-sources-dialog"
import { describeSchedule } from "@/components/triggers/schedule/schedule-trigger-details"
import { TriggerDetail } from "@/components/triggers/trigger-detail"
import { describeWebhook } from "@/components/triggers/webhook/webhook-trigger-details"
import { WorkspaceTriggers } from "@/components/triggers/workspace-triggers"
import { TooltipProvider } from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import { isEventSourceSettingUp } from "@/hooks/use-triggers"
import { QueryClient, QueryClientProvider } from "@/lib/query"
import { workflowUuidToShortId } from "@/lib/workflow-ids"

jest.mock("@/client", () => ({
  // The webhook form's method and status choices.
  $WebhookMethod: { enum: ["GET", "POST"] },
  $WebhookStatus: { enum: ["online", "offline"] },
  triggersCreateEventSource: jest.fn(),
  triggersCreateTrigger: jest.fn(),
  triggersCreateTriggerBinding: jest.fn(),
  triggersDeleteEventSource: jest.fn(),
  triggersGetEventSource: jest.fn(),
  // Managed SNS is off unless a test turns it on.
  triggersGetManagedSnsSettings: jest.fn(async () => ({
    enabled: false,
    allowed_regions: [],
  })),
  triggersGetTrigger: jest.fn(),
  triggersGetWebhook: jest.fn(),
  triggersListEventSources: jest.fn(),
  triggersListTriggers: jest.fn(),
  triggersUpdateEventSource: jest.fn(),
  triggersUpdateTrigger: jest.fn(),
  triggersUpdateTriggerBinding: jest.fn(),
  // The detail page's Recent runs and Stopped events (trigger-runs.test.tsx).
  triggersListTriggerRuns: jest.fn(async () => ({
    items: [],
    has_more: false,
  })),
  triggersListTriggerStoppedEvents: jest.fn(async () => ({
    items: [],
    has_more: false,
  })),
}))

let scopes: Record<string, boolean | undefined> = {}
let entitled = true
let entitlementsFailed = false
const push = jest.fn()

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => scopes[scope],
}))
jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (key: string) =>
      !entitlementsFailed && key === "object_triggers" && entitled,
    hasEntitlementData: !entitlementsFailed,
    isLoading: false,
  }),
}))
let workspaceId = "workspace-1"
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => workspaceId,
}))
let searchParams = new URLSearchParams()
const replace = jest.fn()
jest.mock("next/navigation", () => ({
  useRouter: () => ({ push, replace }),
  usePathname: () => "/workspaces/workspace-1/triggers",
  useSearchParams: () => searchParams,
}))
jest.mock("@/components/ui/use-toast", () => ({ toast: jest.fn() }))
// The add-target dialog's pickers.
let workflows: { id: string; title: string; version: number | null }[] = []
jest.mock("@/lib/hooks", () => ({
  useWorkflowManager: () => ({ workflows, workflowsLoading: false }),
  useWebhook: () => ({ data: undefined }),
}))
let presets: { id: string; name: string; description: string | null }[] = []
let managedWorkflowIds: string[] = []
jest.mock("@/hooks/use-managed-resources", () => ({
  useManagedResources: () => ({
    isManaged: (_type: string, id?: string | null) =>
      Boolean(id && managedWorkflowIds.includes(id)),
  }),
}))
jest.mock("@/hooks/use-agent-presets", () => ({
  useAgentPresets: () => ({ presets, presetsIsLoading: false }),
}))
jest.mock("@/components/loading/spinner", () => ({
  CenteredSpinner: () => <div>Loading</div>,
}))

const SOURCE = {
  id: "source-1",
  kind: "aws_sns",
  name: "Uploads",
  config: {
    kind: "aws_sns",
    topic_arn: "arn:aws:sns:us-east-1:123456789012:uploads",
  },
  status: "online",
  provisioning_status: "ready",
  provisioning_error: null,
  subscription_status: "pending",
  subscription_ref: null,
  endpoint_url: "https://tracecat.example.com/api/ingest/sns/token",
  created_at: "2026-11-27T00:00:00Z",
  updated_at: "2026-11-27T00:00:00Z",
} satisfies EventSourceRead

const MANAGED_TOPIC_ARN =
  "arn:aws:sns:us-east-1:987654321098:tracecat-ingest-0123456789abcdef"

const MANAGED_SOURCE = {
  ...SOURCE,
  id: "source-2",
  kind: "aws_sns_managed",
  name: "Managed uploads",
  config: {
    kind: "aws_sns_managed",
    bucket: "uploads-bucket",
    aws_account_id: "123456789012",
    region: "us-east-1",
    topic_arn: MANAGED_TOPIC_ARN,
  },
  subscription_status: "confirmed",
  endpoint_url: null,
} satisfies EventSourceRead

const TRIGGER: TriggerRead = {
  id: "trigger-1",
  kind: "object_storage",
  name: "New uploads",
  status: "offline",
  config: {
    kind: "object_storage",
    source_id: SOURCE.id,
    source_name: SOURCE.name,
    key_prefix: "incoming/",
  },
  bindings: [
    {
      id: "binding-1",
      trigger_id: "trigger-1",
      target_type: "workflow",
      target_id: "6f1c2a7e-3b4d-4e5f-9a1b-2c3d4e5f6a7b",
      target_name: "Scan file",
      instruction: null,
      status: "offline",
      created_at: "2026-11-27T00:00:00Z",
      updated_at: "2026-11-27T00:00:00Z",
    },
    {
      id: "binding-2",
      trigger_id: "trigger-1",
      target_type: "agent",
      target_id: "preset-1",
      target_name: "Triage agent",
      instruction: "Summarize the file",
      status: "online",
      created_at: "2026-11-27T00:00:00Z",
      updated_at: "2026-11-27T00:00:00Z",
    },
  ],
  created_at: "2026-11-27T00:00:00Z",
  updated_at: "2026-11-27T00:00:00Z",
}

const SCHEDULE_TRIGGER: TriggerRead = {
  id: "trigger-2",
  kind: "schedule",
  name: "Nightly report schedule",
  status: "online",
  config: {
    kind: "schedule",
    workflow_id: "wf_3nF1fBrbY6AIX7Mr2qhEpR",
    schedule_id: "sch_1",
    cron: "0 9 * * *",
    timeout: 0,
  },
  bindings: [
    {
      id: "binding-3",
      trigger_id: "trigger-2",
      target_type: "workflow",
      target_id: "6f1c2a7e-3b4d-4e5f-9a1b-2c3d4e5f6a7b",
      target_name: "Nightly report",
      instruction: null,
      status: "online",
      created_at: "2026-11-27T00:00:00Z",
      updated_at: "2026-11-27T00:00:00Z",
    },
  ],
  created_at: "2026-11-27T00:00:00Z",
  updated_at: "2026-11-27T00:00:00Z",
}

const WEBHOOK_URL =
  "https://tracecat.example.com/api/webhooks/wf_3nF1fBrbY6AIX7Mr2qhEpR/synthetic-secret"

const WEBHOOK_TRIGGER: TriggerRead = {
  id: "trigger-3",
  kind: "webhook",
  name: "Alert intake webhook",
  status: "online",
  config: {
    kind: "webhook",
    workflow_id: "wf_3nF1fBrbY6AIX7Mr2qhEpR",
    webhook_id: "webhook-1",
    methods: ["POST", "GET"],
    allowlisted_cidrs: ["10.0.0.0/8"],
    include_headers: false,
    awaitable: true,
    url: WEBHOOK_URL,
    api_key: null,
  },
  bindings: [
    {
      id: "binding-4",
      trigger_id: "trigger-3",
      target_type: "workflow",
      target_id: "6f1c2a7e-3b4d-4e5f-9a1b-2c3d4e5f6a7b",
      target_name: "Alert intake",
      instruction: null,
      status: "online",
      created_at: "2026-11-27T00:00:00Z",
      updated_at: "2026-11-27T00:00:00Z",
    },
  ],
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
  workspaceId = "workspace-1"
  entitled = true
  entitlementsFailed = false
  presets = []
  workflows = []
  scopes = {
    "trigger:read": true,
    "trigger:create": true,
    "trigger:update": true,
    "trigger:delete": true,
    "schedule:create": true,
    "schedule:read": true,
    "schedule:update": true,
    "schedule:delete": true,
    "workflow:read": true,
    "workflow:update": true,
  }
})

describe("WorkspaceTriggers", () => {
  it("lists each trigger with its kind, source, targets and status", async () => {
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValue({ items: [TRIGGER], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    const row = await screen.findByRole("link", { name: /New uploads/ })
    expect(row).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/triggers/trigger-1"
    )
    expect(row).toHaveTextContent("Object storage")
    expect(row).toHaveTextContent("Uploads · incoming/")
    expect(row).toHaveTextContent("Scan file")
    expect(row).toHaveTextContent("Triage agent")
    expect(row).toHaveTextContent("Offline")
  })

  it("offers the same trigger action through both row menus", async () => {
    const user = userEvent.setup()
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValue({ items: [TRIGGER], has_more: false })
    renderWithClient(<WorkspaceTriggers />)

    const row = await screen.findByRole("listitem")
    await user.click(
      within(row).getByRole("button", { name: "Open menu for New uploads" })
    )
    const menuItem = await screen.findByRole("menuitem", {
      name: "Open trigger",
    })
    expect(menuItem).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/triggers/trigger-1"
    )
    await user.keyboard("{Escape}")

    fireEvent.contextMenu(row)
    expect(
      await screen.findByRole("menuitem", { name: "Open trigger" })
    ).toHaveAttribute("href", "/workspaces/workspace-1/triggers/trigger-1")
  })

  it("shows a warning count when a trigger has targets that can't start", async () => {
    const brokenTrigger: TriggerRead = {
      ...TRIGGER,
      bindings: [
        {
          ...TRIGGER.bindings[0],
          health: "cannot_start",
          health_reason:
            "This workflow has not been published yet. Publish it before events can start it.",
        },
        {
          ...TRIGGER.bindings[1],
          health: "cannot_start",
          health_reason: "The agent preset was deleted.",
        },
      ],
    }
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [brokenTrigger, SCHEDULE_TRIGGER],
      has_more: false,
    })

    renderWithClient(<WorkspaceTriggers />)

    expect(await screen.findByText("2 can't start")).toBeInTheDocument()
    expect(screen.queryByText("1 can't start")).not.toBeInTheDocument()
  })

  it("explains what a trigger is when there are none", async () => {
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValue({ items: [], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    expect(await screen.findByText("No triggers yet")).toBeInTheDocument()
    expect(
      screen.getByText(/start workflows and agents automatically/)
    ).toBeInTheDocument()
  })

  it("loads older triggers on request", async () => {
    const user = userEvent.setup()
    const older = { ...TRIGGER, id: "trigger-0", name: "Older trigger" }
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValueOnce({
        items: [TRIGGER],
        has_more: true,
        next_cursor: "cursor-2",
      })
      .mockResolvedValueOnce({ items: [older], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    await user.click(await screen.findByRole("button", { name: "Load more" }))

    expect(
      await screen.findByRole("link", { name: /Older trigger/ })
    ).toBeInTheDocument()
    expect(triggersListTriggers).toHaveBeenLastCalledWith(
      expect.objectContaining({ cursor: "cursor-2" })
    )
    expect(
      screen.queryByRole("button", { name: "Load more" })
    ).not.toBeInTheDocument()
  })

  it("lists triggers on every plan", async () => {
    entitled = false
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValue({ items: [SCHEDULE_TRIGGER], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("link", { name: /Nightly report schedule/ })
    ).toBeInTheDocument()
    expect(screen.getByText("0 9 * * *")).toBeInTheDocument()
    expect(screen.getByText("Schedule")).toBeInTheDocument()
  })

  it("says how many triggers the plan hides", async () => {
    entitled = false
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [],
      has_more: false,
      locked: [
        { kind: "object_storage", entitlement: "object_triggers", count: 2 },
      ],
    })

    renderWithClient(<WorkspaceTriggers />)

    expect(await screen.findByText("No triggers yet")).toBeInTheDocument()
    expect(
      screen.getByText(/2 object storage triggers are hidden because your plan/)
    ).toBeInTheDocument()
  })

  it("keeps the list when a later page fails", async () => {
    const user = userEvent.setup()
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValueOnce({
        items: [TRIGGER],
        has_more: true,
        next_cursor: "cursor-2",
      })
      .mockRejectedValueOnce(
        // A 4xx: the shared retry handler doesn't retry it.
        Object.assign(new Error("Bad cursor"), {
          status: 400,
          body: { detail: "Bad cursor" },
        })
      )

    renderWithClient(<WorkspaceTriggers />)

    await user.click(await screen.findByRole("button", { name: "Load more" }))

    expect(
      await screen.findByText(/Couldn't load all triggers/)
    ).toBeInTheDocument()
    expect(
      screen.getByRole("link", { name: /New uploads/ })
    ).toBeInTheDocument()
  })
})

describe("WorkspaceTriggers kind and other filters", () => {
  const COUNTS = [
    { kind: "object_storage" as const, count: 3 },
    { kind: "schedule" as const, count: 1 },
  ]

  it("offers workspace kinds in the add-filter menu instead of tabs", async () => {
    const user = userEvent.setup()
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [TRIGGER, SCHEDULE_TRIGGER],
      has_more: false,
      counts: COUNTS,
    })

    renderWithClient(<WorkspaceTriggers />)

    await screen.findByRole("link", { name: /New uploads/ })
    expect(screen.queryByRole("tab")).not.toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Add filter" }))
    await user.click(await screen.findByRole("option", { name: "Kind" }))
    expect(
      await screen.findByRole("option", { name: "Object storage" })
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("option", { name: "Webhook" })
    ).not.toBeInTheDocument()
    await user.click(screen.getByRole("option", { name: "Schedule" }))
    expect(replace).toHaveBeenLastCalledWith(
      "/workspaces/workspace-1/triggers?kind=schedule",
      { scroll: false }
    )
  })

  it("can exclude a kind and reset the filter", async () => {
    const user = userEvent.setup()
    searchParams = new URLSearchParams("kind=schedule")
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [TRIGGER, SCHEDULE_TRIGGER],
      has_more: false,
      counts: COUNTS,
    })

    const { rerender } = renderWithClient(<WorkspaceTriggers />)
    expect(
      await screen.findByRole("link", { name: /Nightly report schedule/ })
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: /New uploads/ })
    ).not.toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Kind operator: is" }))
    await user.click(await screen.findByRole("menuitem", { name: "is not" }))
    expect(replace).toHaveBeenLastCalledWith(
      "/workspaces/workspace-1/triggers?kind=schedule&kind_mode=exclude",
      { scroll: false }
    )

    searchParams = new URLSearchParams("kind=schedule&kind_mode=exclude")
    rerender(<WorkspaceTriggers />)
    expect(
      await screen.findByRole("link", { name: /New uploads/ })
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: /Nightly report schedule/ })
    ).not.toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Reset" }))
    expect(replace).toHaveBeenLastCalledWith(
      "/workspaces/workspace-1/triggers",
      { scroll: false }
    )
  })

  it("never shows another workspace's rows while the new one loads", async () => {
    jest.mocked(triggersListTriggers).mockResolvedValueOnce({
      items: [TRIGGER],
      has_more: false,
      counts: COUNTS,
    })
    const { rerender } = renderWithClient(<WorkspaceTriggers />)
    expect(
      await screen.findByRole("link", { name: /New uploads/ })
    ).toBeInTheDocument()

    jest
      .mocked(triggersListTriggers)
      // Never settles: the new workspace's list stays loading.
      .mockImplementationOnce(
        () =>
          new Promise(() => {}) as unknown as ReturnType<
            typeof triggersListTriggers
          >
      )
    workspaceId = "workspace-2"
    rerender(<WorkspaceTriggers />)

    await waitFor(() =>
      expect(triggersListTriggers).toHaveBeenLastCalledWith(
        expect.objectContaining({ workspaceId: "workspace-2" })
      )
    )
    expect(screen.queryByRole("link", { name: /New uploads/ })).toBeNull()
    expect(screen.queryByRole("tab")).toBeNull()
  })

  it("never shows another kind's rows under a kind filter while it loads", async () => {
    jest.mocked(triggersListTriggers).mockResolvedValueOnce({
      items: [TRIGGER, SCHEDULE_TRIGGER],
      has_more: false,
      counts: COUNTS,
    })
    const { rerender } = renderWithClient(<WorkspaceTriggers />)
    expect(
      await screen.findByRole("link", { name: /New uploads/ })
    ).toBeInTheDocument()

    jest.mocked(triggersListTriggers).mockImplementationOnce(
      // Never settles: the schedule list stays loading.
      () =>
        new Promise(() => {}) as unknown as ReturnType<
          typeof triggersListTriggers
        >
    )
    searchParams = new URLSearchParams("kind=schedule")
    rerender(<WorkspaceTriggers />)

    await waitFor(() =>
      expect(triggersListTriggers).toHaveBeenLastCalledWith(
        expect.objectContaining({ kind: "schedule" })
      )
    )
    expect(screen.queryByRole("link", { name: /New uploads/ })).toBeNull()
    expect(
      screen.getByRole("button", { name: "Kind values" })
    ).toHaveTextContent("Schedule")
  })

  it("shows the spinner, not an empty list, while an uncached kind loads", async () => {
    searchParams = new URLSearchParams("kind=object_storage")
    jest.mocked(triggersListTriggers).mockResolvedValueOnce({
      items: [TRIGGER],
      has_more: false,
      counts: COUNTS,
    })
    const { rerender } = renderWithClient(<WorkspaceTriggers />)
    expect(
      await screen.findByRole("link", { name: /New uploads/ })
    ).toBeInTheDocument()

    jest.mocked(triggersListTriggers).mockImplementationOnce(
      // Never settles: the schedule list stays loading.
      () =>
        new Promise(() => {}) as unknown as ReturnType<
          typeof triggersListTriggers
        >
    )
    searchParams = new URLSearchParams("kind=schedule")
    rerender(<WorkspaceTriggers />)

    expect(await screen.findByText("Loading")).toBeInTheDocument()
    expect(screen.queryByText("No triggers found")).toBeNull()
    expect(
      screen.getByRole("button", { name: "Kind values" })
    ).toHaveTextContent("Schedule")
  })

  it("shows the spinner, not another kind's rows, while All loads", async () => {
    searchParams = new URLSearchParams("kind=schedule")
    jest.mocked(triggersListTriggers).mockResolvedValueOnce({
      items: [SCHEDULE_TRIGGER],
      has_more: false,
      counts: COUNTS,
    })
    const { rerender } = renderWithClient(<WorkspaceTriggers />)
    expect(
      await screen.findByRole("link", { name: /Nightly report schedule/ })
    ).toBeInTheDocument()

    jest.mocked(triggersListTriggers).mockImplementationOnce(
      // Never settles: the All list stays loading.
      () =>
        new Promise(() => {}) as unknown as ReturnType<
          typeof triggersListTriggers
        >
    )
    searchParams = new URLSearchParams()
    rerender(<WorkspaceTriggers />)

    expect(await screen.findByText("Loading")).toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: /Nightly report schedule/ })
    ).toBeNull()
    expect(
      screen.queryByRole("button", { name: "Kind values" })
    ).not.toBeInTheDocument()
  })

  it("caps the search at the API's limit", async () => {
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValue({ items: [TRIGGER], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("textbox", { name: "Search triggers" })
    ).toHaveAttribute("maxLength", "255")
  })

  it("offers the kind filter with one available kind", async () => {
    const user = userEvent.setup()
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [SCHEDULE_TRIGGER],
      has_more: false,
      counts: [{ kind: "schedule", count: 1 }],
    })

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("link", { name: /Nightly report schedule/ })
    ).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Add filter" }))
    await user.click(await screen.findByRole("option", { name: "Kind" }))
    expect(
      await screen.findByRole("option", { name: "Schedule" })
    ).toBeInTheDocument()
  })

  it("applies a kind deep link without adding a column header", async () => {
    searchParams = new URLSearchParams("kind=schedule")
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [SCHEDULE_TRIGGER],
      has_more: false,
      counts: COUNTS,
    })

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("button", { name: "Kind values" })
    ).toHaveTextContent("Schedule")
    expect(triggersListTriggers).toHaveBeenCalledWith(
      expect.objectContaining({ kind: "schedule" })
    )
    expect(screen.queryByRole("columnheader")).not.toBeInTheDocument()
    expect(replace).not.toHaveBeenCalled()
  })

  it("opens All for a kind the workspace has none of", async () => {
    searchParams = new URLSearchParams("kind=webhook")
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [],
      has_more: false,
      counts: COUNTS,
    })

    renderWithClient(<WorkspaceTriggers />)

    await waitFor(() =>
      expect(replace).toHaveBeenCalledWith("/workspaces/workspace-1/triggers")
    )
  })

  it("sends search, status and target to the API and keeps the kind options", async () => {
    const user = userEvent.setup()
    workflows = [
      { id: "wf_3nF1fBrbY6AIX7Mr2qhEpR", title: "Nightly report", version: 1 },
    ]
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [],
      has_more: false,
      counts: COUNTS,
    })

    renderWithClient(<WorkspaceTriggers />)

    await user.type(
      await screen.findByRole("textbox", { name: "Search triggers" }),
      "night"
    )
    await user.click(screen.getByRole("button", { name: "Add filter" }))
    await user.click(await screen.findByText("Status"))
    await user.click(await screen.findByRole("option", { name: "Online" }))
    await user.keyboard("{Escape}")
    await user.click(screen.getByRole("button", { name: "Add filter" }))
    await user.click(await screen.findByText("Target"))
    await user.click(
      await screen.findByRole("option", { name: "Nightly report" })
    )

    await waitFor(() =>
      expect(triggersListTriggers).toHaveBeenLastCalledWith(
        expect.objectContaining({
          search: "night",
          status: "online",
          workflowId: "wf_3nF1fBrbY6AIX7Mr2qhEpR",
          kind: undefined,
        })
      )
    )
    expect(await screen.findByText("No triggers found")).toBeInTheDocument()
    await user.keyboard("{Escape}")
    await user.click(screen.getByRole("button", { name: "Add filter" }))
    await user.click(await screen.findByRole("option", { name: "Kind" }))
    expect(
      await screen.findByRole("option", { name: "Schedule" })
    ).toBeInTheDocument()
  })
})

describe("WorkspaceTriggers sort", () => {
  const COUNTS = [
    { kind: "object_storage" as const, count: 3 },
    { kind: "schedule" as const, count: 1 },
  ]

  beforeEach(() => {
    Element.prototype.hasPointerCapture = () => false
    Element.prototype.releasePointerCapture = () => {}
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [TRIGGER, SCHEDULE_TRIGGER],
      has_more: false,
      counts: COUNTS,
    })
  })

  it("sorts newest first until another sort field is selected", async () => {
    const user = userEvent.setup()
    renderWithClient(<WorkspaceTriggers />)

    const sort = await screen.findByRole("combobox")
    expect(sort).toHaveTextContent("Sort byCreated")
    // Before any click the list asks for the default order.
    expect(triggersListTriggers).toHaveBeenCalledTimes(1)
    expect(triggersListTriggers).toHaveBeenCalledWith(
      expect.objectContaining({ orderBy: undefined, sort: undefined })
    )
    await user.click(sort)
    await user.click(await screen.findByRole("option", { name: "Name" }))

    expect(replace).toHaveBeenLastCalledWith(
      "/workspaces/workspace-1/triggers?order_by=name&sort=desc",
      { scroll: false }
    )
  })

  it("reads the sort from the URL and cycles asc, desc, newest first", async () => {
    const user = userEvent.setup()
    searchParams = new URLSearchParams("order_by=kind&sort=asc")
    const { rerender } = renderWithClient(<WorkspaceTriggers />)

    expect(await screen.findByRole("combobox")).toHaveTextContent("Sort byKind")
    const kind = screen.getByRole("button", { name: "Sort ascending" })
    expect(triggersListTriggers).toHaveBeenCalledWith(
      expect.objectContaining({ orderBy: "kind", sort: "asc" })
    )
    await user.click(kind)
    expect(replace).toHaveBeenLastCalledWith(
      "/workspaces/workspace-1/triggers?order_by=kind&sort=desc",
      { scroll: false }
    )

    searchParams = new URLSearchParams("order_by=kind&sort=desc")
    rerender(<WorkspaceTriggers />)
    await user.click(screen.getByRole("combobox"))
    await user.click(await screen.findByRole("option", { name: "Created" }))
    expect(replace).toHaveBeenLastCalledWith(
      "/workspaces/workspace-1/triggers",
      { scroll: false }
    )
  })

  it("keeps the sort when an empty kind deep link falls back to All", async () => {
    searchParams = new URLSearchParams("kind=webhook&order_by=name&sort=desc")
    renderWithClient(<WorkspaceTriggers />)

    await waitFor(() =>
      expect(replace).toHaveBeenCalledWith(
        "/workspaces/workspace-1/triggers?order_by=name&sort=desc"
      )
    )
  })

  it("ignores a sort the API doesn't take", async () => {
    searchParams = new URLSearchParams("order_by=targets&sort=desc")
    renderWithClient(<WorkspaceTriggers />)

    expect(await screen.findByRole("combobox")).toHaveTextContent(
      "Sort byCreated"
    )
    expect(triggersListTriggers).toHaveBeenCalledWith(
      expect.objectContaining({ orderBy: undefined, sort: undefined })
    )
  })

  it("sorts filtered results and keeps sort when removing the kind chip", async () => {
    const user = userEvent.setup()
    searchParams = new URLSearchParams(
      "kind=schedule&order_by=status&sort=desc"
    )
    renderWithClient(<WorkspaceTriggers />)

    await user.type(
      await screen.findByRole("textbox", { name: "Search triggers" }),
      "night"
    )
    await waitFor(() =>
      expect(triggersListTriggers).toHaveBeenLastCalledWith(
        expect.objectContaining({
          kind: "schedule",
          search: "night",
          orderBy: "status",
          sort: "desc",
        })
      )
    )
    expect(screen.getByRole("combobox")).toHaveTextContent("Sort byStatus")
    expect(screen.queryByRole("columnheader")).not.toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Remove kind filter" }))
    expect(replace).toHaveBeenLastCalledWith(
      "/workspaces/workspace-1/triggers?order_by=status&sort=desc",
      { scroll: false }
    )
  })
})

describe("CreateTriggerDialog kind picker", () => {
  it("marks the kinds the plan lacks and keeps the others open", () => {
    entitled = false
    scopes = { ...scopes, "workflow:execute": true, "workflow:read": true }

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    const objectStorage = screen.getByRole("button", { name: /Object storage/ })
    expect(objectStorage).toBeDisabled()
    expect(objectStorage).toHaveTextContent("Upgrade required")
    expect(screen.getByRole("button", { name: /Schedule/ })).toBeEnabled()
  })

  it("says the plan is unknown rather than locked when the check fails", () => {
    entitlementsFailed = true
    scopes = { ...scopes, "workflow:execute": true, "workflow:read": true }

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    expect(
      screen.getByRole("button", { name: /Object storage/ })
    ).toHaveTextContent("Plan unknown")
    expect(screen.getByRole("button", { name: /Schedule/ })).toBeEnabled()
  })
})

describe("CreateTriggerDialog", () => {
  it("picks a kind, creates a source inline, then the trigger", async () => {
    const user = userEvent.setup()
    jest
      .mocked(triggersListEventSources)
      .mockResolvedValue({ items: [], has_more: false })
    jest.mocked(triggersCreateEventSource).mockResolvedValue(SOURCE)
    jest.mocked(triggersCreateTrigger).mockResolvedValue(TRIGGER)

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Object storage/ }))
    await user.type(screen.getByLabelText("Name"), "New uploads")
    await user.type(screen.getByLabelText("Event source name"), "Uploads")
    await user.type(
      screen.getByLabelText("SNS topic ARN"),
      SOURCE.config.topic_arn
    )
    await user.type(screen.getByLabelText("Key prefix"), "incoming/")
    await user.click(screen.getByRole("button", { name: "Create trigger" }))

    await waitFor(() =>
      expect(push).toHaveBeenCalledWith(
        "/workspaces/workspace-1/triggers/trigger-1"
      )
    )
    expect(triggersCreateEventSource).toHaveBeenCalledWith({
      workspaceId: "workspace-1",
      requestBody: {
        name: "Uploads",
        config: { kind: "aws_sns", topic_arn: SOURCE.config.topic_arn },
        status: "online",
      },
    })
    expect(triggersCreateTrigger).toHaveBeenCalledWith({
      workspaceId: "workspace-1",
      requestBody: {
        name: "New uploads",
        config: {
          kind: "object_storage",
          source_id: SOURCE.id,
          key_prefix: "incoming/",
        },
      },
    })
  })
})

describe("CreateTriggerDialog name check", () => {
  it("refuses a blank name before creating a source", async () => {
    const user = userEvent.setup()
    jest
      .mocked(triggersListEventSources)
      .mockResolvedValue({ items: [], has_more: false })

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Object storage/ }))
    await user.type(screen.getByLabelText("Name"), "   ")
    await user.type(screen.getByLabelText("Event source name"), "Uploads")
    await user.type(
      screen.getByLabelText("SNS topic ARN"),
      SOURCE.config.topic_arn
    )
    await user.click(screen.getByRole("button", { name: "Create trigger" }))

    expect(
      await screen.findByText("Give the trigger a name.")
    ).toBeInTheDocument()
    expect(triggersCreateEventSource).not.toHaveBeenCalled()
    expect(triggersCreateTrigger).not.toHaveBeenCalled()
  })
})

describe("CreateTriggerDialog while submitting", () => {
  it("locks the name until the inline source and the trigger are created", async () => {
    const user = userEvent.setup()
    let finishSource: (source: EventSourceRead) => void = () => {}
    jest
      .mocked(triggersListEventSources)
      .mockResolvedValue({ items: [], has_more: false })
    jest.mocked(triggersCreateEventSource).mockReturnValue(
      new Promise<EventSourceRead>((resolve) => {
        finishSource = resolve
      }) as never
    )
    jest.mocked(triggersCreateTrigger).mockResolvedValue(TRIGGER)

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Object storage/ }))
    await user.type(screen.getByLabelText("Name"), "New uploads")
    await user.type(screen.getByLabelText("Event source name"), "Uploads")
    await user.type(
      screen.getByLabelText("SNS topic ARN"),
      SOURCE.config.topic_arn
    )
    await user.click(screen.getByRole("button", { name: "Create trigger" }))

    await waitFor(() => expect(screen.getByLabelText("Name")).toBeDisabled())
    expect(screen.getByRole("button", { name: "Existing" })).toBeDisabled()
    expect(
      screen.getByRole("button", { name: "Create trigger" })
    ).toBeDisabled()
    expect(triggersCreateTrigger).not.toHaveBeenCalled()

    finishSource(SOURCE)

    await waitFor(() =>
      expect(triggersCreateTrigger).toHaveBeenCalledWith(
        expect.objectContaining({
          requestBody: expect.objectContaining({ name: "New uploads" }),
        })
      )
    )
  })
})

describe("useEventSources via the form", () => {
  // jsdom lacks the pointer capture API that Radix Select calls on open.
  beforeAll(() => {
    Element.prototype.hasPointerCapture = () => false
    Element.prototype.releasePointerCapture = () => {}
  })

  it("offers sources from every page", async () => {
    const user = userEvent.setup()
    const second = {
      ...SOURCE,
      id: "source-2",
      name: "Archive bucket",
      config: {
        kind: "aws_sns" as const,
        topic_arn: "arn:aws:sns:us-east-1:123456789012:archive",
      },
    }
    jest
      .mocked(triggersListEventSources)
      .mockResolvedValueOnce({
        items: [SOURCE],
        has_more: true,
        next_cursor: "cursor-2",
      })
      .mockResolvedValueOnce({ items: [second], has_more: false })

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Object storage/ }))
    await waitFor(() =>
      expect(triggersListEventSources).toHaveBeenCalledTimes(2)
    )
    expect(triggersListEventSources).toHaveBeenLastCalledWith(
      expect.objectContaining({ cursor: "cursor-2" })
    )
    await user.click(screen.getByRole("combobox", { name: "Event source" }))
    expect(
      await screen.findByRole("option", { name: /Archive bucket/ })
    ).toBeInTheDocument()
  })
})

describe("TriggerDetail", () => {
  beforeEach(() => {
    managedWorkflowIds = []
    jest.mocked(triggersGetTrigger).mockResolvedValue(TRIGGER)
    jest.mocked(triggersGetEventSource).mockResolvedValue(SOURCE)
  })

  it("keeps an unsaved bucket pin across a visit to another tab", async () => {
    const user = userEvent.setup()
    const { rerender } = renderWithClient(
      <TriggerDetail triggerId="trigger-1" />
    )

    const bucket = await screen.findByPlaceholderText(
      "Any bucket (name or ARN to pin one)"
    )
    await user.type(bucket, "uploads-bucket")
    // The tab lives in the URL: open Runs, then come back.
    searchParams = new URLSearchParams("tab=runs")
    rerender(<TriggerDetail triggerId="trigger-1" />)
    expect(screen.getByRole("tab", { name: /Runs/ })).toHaveAttribute(
      "aria-selected",
      "true"
    )
    searchParams = new URLSearchParams()
    rerender(<TriggerDetail triggerId="trigger-1" />)

    expect(
      screen.getByPlaceholderText("Any bucket (name or ARN to pin one)")
    ).toHaveValue("uploads-bucket")
  })

  it("shows targets, the endpoint URL and the setup steps", async () => {
    renderWithClient(<TriggerDetail triggerId="trigger-1" />)

    expect(
      await screen.findByRole("link", { name: "Scan file" })
    ).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/workflows/wf_3nF1fBrbY6AIX7Mr2qhEpR"
    )
    expect(screen.getByRole("link", { name: "Triage agent" })).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/agents/preset-1"
    )
    expect(
      await screen.findByText(SOURCE.endpoint_url ?? "")
    ).toBeInTheDocument()
    expect(screen.getByText("Subscription pending")).toBeInTheDocument()
    expect(
      screen.getByText(
        `aws sns subscribe --topic-arn '${SOURCE.config.topic_arn}' --protocol https --notification-endpoint '${SOURCE.endpoint_url}'`
      )
    ).toBeInTheDocument()
    expect(
      screen.getByText(/Leave raw message delivery off/)
    ).toBeInTheDocument()
  })

  it("shows a warning on target rows that can't start", async () => {
    const reason =
      "This workflow has not been published yet. Publish it before events can start it."
    const brokenTrigger: TriggerRead = {
      ...TRIGGER,
      bindings: [
        {
          ...TRIGGER.bindings[0],
          health: "cannot_start",
          health_reason: reason,
        },
        {
          ...TRIGGER.bindings[1],
          health: "ok",
          health_reason: null,
        },
      ],
    }
    jest.mocked(triggersGetTrigger).mockResolvedValue(brokenTrigger)

    renderWithClient(<TriggerDetail triggerId="trigger-1" />)

    expect(await screen.findByText(reason)).toBeInTheDocument()
    expect(screen.getAllByRole("status")).toHaveLength(1)
  })

  it("offers to view, not edit, a managed workflow's webhook settings", async () => {
    scopes = { ...scopes, "workflow:update": true }
    jest.mocked(triggersGetTrigger).mockResolvedValue(WEBHOOK_TRIGGER)
    const { unmount } = renderWithClient(
      <TriggerDetail triggerId="trigger-3" />
    )
    expect(
      await screen.findByRole("button", { name: "Edit settings" })
    ).toBeInTheDocument()
    unmount()

    managedWorkflowIds = ["wf_3nF1fBrbY6AIX7Mr2qhEpR"]
    renderWithClient(<TriggerDetail triggerId="trigger-3" />)
    expect(
      await screen.findByRole("button", { name: "View settings" })
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Edit settings" })
    ).not.toBeInTheDocument()
  })

  it("pins the source to a bucket and clears the pin", async () => {
    const user = userEvent.setup()
    const pinned: EventSourceRead = {
      ...SOURCE,
      config: { ...SOURCE.config, bucket: "uploads-bucket" },
    }
    jest.mocked(triggersUpdateEventSource).mockResolvedValue(pinned)

    renderWithClient(<TriggerDetail triggerId="trigger-1" />)

    const field = await screen.findByLabelText("Pinned S3 bucket")
    expect(field).toHaveValue("")
    expect(
      screen.getByText("Every bucket that publishes to the topic is accepted.")
    ).toBeInTheDocument()
    await user.type(field, "arn:aws:s3:::uploads-bucket")
    // The refetch after the save returns the pinned source.
    jest.mocked(triggersGetEventSource).mockResolvedValue(pinned)
    await user.click(screen.getByRole("button", { name: "Save" }))

    await waitFor(() =>
      expect(triggersUpdateEventSource).toHaveBeenCalledWith({
        workspaceId: "workspace-1",
        sourceId: SOURCE.id,
        requestBody: {
          config: {
            kind: "aws_sns",
            topic_arn: SOURCE.config.topic_arn,
            bucket: "arn:aws:s3:::uploads-bucket",
          },
        },
      })
    )
    // The API saves the name the ARN names.
    await waitFor(() =>
      expect(screen.getByLabelText("Pinned S3 bucket")).toHaveValue(
        "uploads-bucket"
      )
    )
    expect(
      screen.getByText(
        "Events for any bucket other than uploads-bucket are refused."
      )
    ).toBeInTheDocument()

    jest.mocked(triggersUpdateEventSource).mockResolvedValue(SOURCE)
    // The refetch after the clear returns the unpinned source.
    jest.mocked(triggersGetEventSource).mockResolvedValue(SOURCE)
    await user.clear(screen.getByLabelText("Pinned S3 bucket"))
    await user.click(screen.getByRole("button", { name: "Clear" }))

    await waitFor(() =>
      expect(triggersUpdateEventSource).toHaveBeenLastCalledWith(
        expect.objectContaining({
          requestBody: {
            config: {
              kind: "aws_sns",
              topic_arn: SOURCE.config.topic_arn,
              bucket: null,
            },
          },
        })
      )
    )
    expect(
      await screen.findByText(
        "Every bucket that publishes to the topic is accepted."
      )
    ).toBeInTheDocument()
    expect(screen.getByLabelText("Pinned S3 bucket")).toHaveValue("")
  })

  it("shows the bucket pin read-only without trigger:update", async () => {
    scopes = { "trigger:read": true, "workflow:read": true }
    jest.mocked(triggersGetEventSource).mockResolvedValue({
      ...SOURCE,
      endpoint_url: null,
      config: { ...SOURCE.config, bucket: "uploads-bucket" },
    })

    renderWithClient(<TriggerDetail triggerId="trigger-1" />)

    expect(
      await screen.findByText(
        "Events for any bucket other than uploads-bucket are refused."
      )
    ).toBeInTheDocument()
    expect(screen.queryByLabelText("Pinned S3 bucket")).not.toBeInTheDocument()
  })

  it("explains why the endpoint URL is hidden", async () => {
    jest
      .mocked(triggersGetEventSource)
      .mockResolvedValue({ ...SOURCE, endpoint_url: null })

    renderWithClient(<TriggerDetail triggerId="trigger-1" />)

    expect(
      await screen.findByText(/Only members who can change triggers/)
    ).toBeInTheDocument()
  })

  it("names the missing execute scope when the API refuses a target", async () => {
    const user = userEvent.setup()
    // The UI allows it; the server still refuses (a stale scope set).
    scopes = { ...scopes, "workflow:execute": true, "workflow:read": true }
    jest.mocked(triggersUpdateTriggerBinding).mockRejectedValue(
      Object.assign(new Error("Forbidden"), {
        status: 403,
        body: {
          error: {
            code: "insufficient_scope",
            missing_scopes: ["workflow:execute"],
          },
        },
      })
    )

    renderWithClient(<TriggerDetail triggerId="trigger-1" />)

    await user.click(
      await screen.findByRole("switch", { name: "Scan file online" })
    )

    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Couldn't put the target online",
          description: expect.stringContaining(
            "run workflows (workflow:execute)"
          ),
        })
      )
    )
  })

  it("keeps a target offline without its execute scope", async () => {
    scopes = { ...scopes, "agent:execute": true }

    renderWithClient(<TriggerDetail triggerId="trigger-1" />)

    const workflowSwitch = await screen.findByRole("switch", {
      name: "Scan file online",
    })
    expect(workflowSwitch).toBeDisabled()
    expect(workflowSwitch.parentElement).toHaveAttribute(
      "title",
      "You need permission to run workflows (workflow:execute) to put this target online."
    )
  })

  it("allows putting the trigger online without the execute scope of an online target", async () => {
    const user = userEvent.setup()
    scopes = { ...scopes, "workflow:execute": true, "workflow:read": true }
    jest.mocked(triggersUpdateTrigger).mockResolvedValue({
      ...TRIGGER,
      status: "online",
    })

    renderWithClient(<TriggerDetail triggerId="trigger-1" />)

    const triggerSwitch = await screen.findByRole("switch", {
      name: "New uploads online",
    })
    expect(triggerSwitch).toBeEnabled()

    await user.click(triggerSwitch)

    await waitFor(() =>
      expect(triggersUpdateTrigger).toHaveBeenCalledWith({
        workspaceId: "workspace-1",
        triggerId: "trigger-1",
        requestBody: { status: "online" },
      })
    )
  })

  it("hides add, remove and delete without the scopes", async () => {
    scopes = { "trigger:read": true }

    renderWithClient(<TriggerDetail triggerId="trigger-1" />)

    expect(await screen.findByText("Scan file")).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Add target" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: /Remove/ })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: /Delete/ })
    ).not.toBeInTheDocument()
    expect(
      screen.getByRole("switch", { name: "New uploads online" })
    ).toBeDisabled()
  })
})

describe("TriggerDetail for a schedule", () => {
  it("shows the schedule and keeps its one target fixed", async () => {
    jest.mocked(triggersGetTrigger).mockResolvedValue(SCHEDULE_TRIGGER)

    renderWithClient(<TriggerDetail triggerId="trigger-2" />)

    expect(
      (await screen.findAllByRole("link", { name: "Nightly report" }))[0]
    ).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/workflows/wf_3nF1fBrbY6AIX7Mr2qhEpR"
    )
    expect(screen.getByText("0 9 * * *")).toBeInTheDocument()
    expect(screen.getByText("sch_1")).toBeInTheDocument()
    expect(
      screen.getByText(/A schedule runs the workflow it was created for/)
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Add target" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: /Remove/ })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("switch", { name: "Nightly report online" })
    ).not.toBeInTheDocument()
    // The trigger itself still goes online and offline, and can be deleted.
    expect(
      screen.getByRole("switch", { name: "Nightly report schedule online" })
    ).toBeEnabled()
    expect(
      screen.getByRole("button", { name: "Delete Nightly report schedule" })
    ).toBeInTheDocument()
  })
})

describe("event source providers", () => {
  it("offers Amazon S3 via SNS, and names an unknown kind by its raw name", () => {
    expect(
      EVENT_SOURCE_PROVIDER_LIST.map((provider) => provider.label)
    ).toEqual(["Amazon S3 (via SNS)", "Amazon S3 (Tracecat-managed SNS topic)"])
    expect(getEventSourceProvider("aws_sns")?.sender).toBe("SNS")
    expect(describeEventSource(SOURCE)).toBe(SOURCE.config.topic_arn)
    // A kind from a newer API, and a name that would hit the prototype.
    expect(getEventSourceProvider("gcs_pubsub")).toBeUndefined()
    expect(getEventSourceProvider("toString")).toBeUndefined()
    const unknown = {
      ...SOURCE,
      kind: "gcs_pubsub",
    } as unknown as EventSourceRead
    expect(describeEventSource(unknown)).toBe("gcs_pubsub")
  })

  it("checks the provider's fields before creating a source", () => {
    const [sns] = EVENT_SOURCE_PROVIDER_LIST
    expect(sns.buildConfig({ topicArn: "  " })).toBe("Enter the SNS topic ARN.")
    expect(
      sns.buildConfig({ topicArn: ` ${SOURCE.config.topic_arn} ` })
    ).toEqual({
      kind: "aws_sns",
      topic_arn: SOURCE.config.topic_arn,
    })
    expect(
      sns.buildConfig({
        topicArn: SOURCE.config.topic_arn,
        bucket: " arn:aws:s3:::uploads-bucket ",
      })
    ).toEqual({
      kind: "aws_sns",
      topic_arn: SOURCE.config.topic_arn,
      bucket: "arn:aws:s3:::uploads-bucket",
    })
  })
})

describe("managed SNS provider", () => {
  it("checks the bucket, account ID and region before creating a source", () => {
    const managed = getEventSourceProvider("aws_sns_managed")
    expect(managed).toBeDefined()
    const draft = {
      bucket: " uploads-bucket ",
      awsAccountId: "123456789012",
      region: "us-east-1",
    }
    expect(managed?.buildConfig({ ...draft, bucket: " " })).toBe(
      "Enter the S3 bucket."
    )
    expect(managed?.buildConfig({ ...draft, awsAccountId: "1234" })).toBe(
      "Enter the 12-digit AWS account ID that owns the bucket."
    )
    expect(managed?.buildConfig({ ...draft, region: "" })).toBe(
      "Choose the bucket's AWS region."
    )
    expect(managed?.buildConfig(draft)).toEqual({
      kind: "aws_sns_managed",
      bucket: "uploads-bucket",
      aws_account_id: "123456789012",
      region: "us-east-1",
    })
    expect(managed?.sender).toBeNull()
    expect(describeEventSource(MANAGED_SOURCE)).toBe(
      "uploads-bucket · us-east-1"
    )
  })

  it("hides the managed provider when the deployment has it off", async () => {
    const user = userEvent.setup()
    jest
      .mocked(triggersListEventSources)
      .mockResolvedValue({ items: [], has_more: false })

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Object storage/ }))
    await waitFor(() =>
      expect(triggersGetManagedSnsSettings).toHaveBeenCalled()
    )
    await user.click(await screen.findByRole("combobox", { name: "Provider" }))

    expect(
      await screen.findByRole("option", { name: "Amazon S3 (via SNS)" })
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("option", {
        name: "Amazon S3 (Tracecat-managed SNS topic)",
      })
    ).not.toBeInTheDocument()
  })

  it("creates a managed source in an allowed region, then the trigger", async () => {
    const user = userEvent.setup()
    jest.mocked(triggersGetManagedSnsSettings).mockResolvedValueOnce({
      enabled: true,
      allowed_regions: ["us-east-1", "eu-west-1"],
    })
    jest
      .mocked(triggersListEventSources)
      .mockResolvedValue({ items: [], has_more: false })
    jest.mocked(triggersCreateEventSource).mockResolvedValue({
      ...MANAGED_SOURCE,
      provisioning_status: "pending",
    })
    jest.mocked(triggersCreateTrigger).mockResolvedValue(TRIGGER)

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Object storage/ }))
    await user.type(screen.getByLabelText("Name"), "New uploads")
    await user.click(await screen.findByRole("combobox", { name: "Provider" }))
    await user.click(
      await screen.findByRole("option", {
        name: "Amazon S3 (Tracecat-managed SNS topic)",
      })
    )
    await user.type(screen.getByLabelText("Event source name"), "Uploads")
    await user.type(screen.getByLabelText("S3 bucket"), "uploads-bucket")
    await user.type(screen.getByLabelText("AWS account ID"), "123456789012")
    await user.click(screen.getByRole("combobox", { name: "AWS region" }))
    await user.click(await screen.findByRole("option", { name: "eu-west-1" }))
    await user.click(screen.getByRole("button", { name: "Create trigger" }))

    await waitFor(() => expect(triggersCreateTrigger).toHaveBeenCalled())
    expect(triggersCreateEventSource).toHaveBeenCalledWith({
      workspaceId: "workspace-1",
      requestBody: {
        name: "Uploads",
        config: {
          kind: "aws_sns_managed",
          bucket: "uploads-bucket",
          aws_account_id: "123456789012",
          region: "eu-west-1",
        },
        status: "online",
      },
    })
  })
})

describe("EventSourcePanel for a managed SNS source", () => {
  it("shows the topic ARN and the one bucket step, with no endpoint URL", async () => {
    jest.mocked(triggersGetEventSource).mockResolvedValue(MANAGED_SOURCE)

    renderWithClient(
      <EventSourcePanel
        workspaceId="workspace-1"
        sourceId={MANAGED_SOURCE.id}
      />
    )

    expect(await screen.findByText(MANAGED_TOPIC_ARN)).toBeInTheDocument()
    expect(screen.queryByText("Endpoint URL")).not.toBeInTheDocument()
    expect(screen.getByText(/done by the bucket's owner/)).toBeInTheDocument()
    expect(
      screen.getByText(
        /aws s3api put-bucket-notification-configuration --bucket 'uploads-bucket'/
      )
    ).toHaveTextContent(MANAGED_TOPIC_ARN)
    expect(screen.getByText(/ignores the bucket's uploads/)).toBeInTheDocument()
    expect(screen.getByLabelText("AWS region")).toBeDisabled()
  })

  it("waits for the topic while provisioning is pending", async () => {
    jest.mocked(triggersGetEventSource).mockResolvedValue({
      ...MANAGED_SOURCE,
      config: { ...MANAGED_SOURCE.config, topic_arn: null },
      provisioning_status: "pending",
      subscription_status: "pending",
    })

    renderWithClient(
      <EventSourcePanel
        workspaceId="workspace-1"
        sourceId={MANAGED_SOURCE.id}
      />
    )

    expect(
      await screen.findByText(/Tracecat is creating the topic/)
    ).toBeInTheDocument()
    expect(screen.getByText("Provisioning pending")).toBeInTheDocument()
    expect(screen.queryByText(/Connect the bucket/)).not.toBeInTheDocument()
  })

  it("saves a new account ID with the same region, and retries a failed source", async () => {
    const user = userEvent.setup()
    jest.mocked(triggersGetEventSource).mockResolvedValue({
      ...MANAGED_SOURCE,
      provisioning_status: "failed",
      provisioning_error: "Access denied",
    })
    jest.mocked(triggersUpdateEventSource).mockResolvedValue(MANAGED_SOURCE)

    renderWithClient(
      <EventSourcePanel
        workspaceId="workspace-1"
        sourceId={MANAGED_SOURCE.id}
      />
    )

    await user.click(await screen.findByRole("button", { name: "Retry" }))
    await waitFor(() =>
      expect(triggersUpdateEventSource).toHaveBeenCalledWith({
        workspaceId: "workspace-1",
        sourceId: MANAGED_SOURCE.id,
        requestBody: {
          config: {
            kind: "aws_sns_managed",
            bucket: "uploads-bucket",
            aws_account_id: "123456789012",
            region: "us-east-1",
          },
        },
      })
    )

    const account = screen.getByLabelText("AWS account ID")
    await user.clear(account)
    await user.type(account, "210987654321")
    await user.click(screen.getByRole("button", { name: "Save" }))
    await waitFor(() =>
      expect(triggersUpdateEventSource).toHaveBeenLastCalledWith(
        expect.objectContaining({
          requestBody: {
            config: expect.objectContaining({
              aws_account_id: "210987654321",
              region: "us-east-1",
            }),
          },
        })
      )
    )
  })

  it("clears the change once a bucket ARN saves as the same bucket name", async () => {
    const user = userEvent.setup()
    jest.mocked(triggersGetEventSource).mockResolvedValue(MANAGED_SOURCE)
    jest.mocked(triggersUpdateEventSource).mockResolvedValue(MANAGED_SOURCE)

    renderWithClient(
      <EventSourcePanel
        workspaceId="workspace-1"
        sourceId={MANAGED_SOURCE.id}
      />
    )

    const bucket = await screen.findByLabelText("S3 bucket")
    await user.clear(bucket)
    await user.type(bucket, "arn:aws:s3:::uploads-bucket")
    await user.click(screen.getByRole("button", { name: "Save" }))

    await waitFor(() => expect(bucket).toHaveValue("uploads-bucket"))
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled()
  })

  it("keeps reading a source while Tracecat may still change it", () => {
    expect(
      isEventSourceSettingUp({
        ...MANAGED_SOURCE,
        provisioning_status: "pending",
      })
    ).toBe(true)
    // The background worker retries failed sources.
    expect(
      isEventSourceSettingUp({
        ...MANAGED_SOURCE,
        provisioning_status: "failed",
      })
    ).toBe(true)
    expect(
      isEventSourceSettingUp({
        ...MANAGED_SOURCE,
        subscription_status: "pending",
      })
    ).toBe(true)
    expect(isEventSourceSettingUp(MANAGED_SOURCE)).toBe(false)
    expect(
      isEventSourceSettingUp({
        ...MANAGED_SOURCE,
        provisioning_status: "deleting",
      })
    ).toBe(false)
    // A customer's own topic waits on the customer, not on Tracecat.
    expect(isEventSourceSettingUp(SOURCE)).toBe(false)
    expect(isEventSourceSettingUp(undefined)).toBe(false)
  })

  it("says deleting removes the topic", async () => {
    const user = userEvent.setup()
    jest.mocked(triggersGetEventSource).mockResolvedValue(MANAGED_SOURCE)

    renderWithClient(
      <EventSourcePanel
        workspaceId="workspace-1"
        sourceId={MANAGED_SOURCE.id}
      />
    )

    await user.click(
      await screen.findByRole("button", {
        name: `Delete ${MANAGED_SOURCE.name}`,
      })
    )
    expect(
      await screen.findByText(/also deletes the source's SNS topic/)
    ).toBeInTheDocument()
  })
})

describe("CreateTriggerDialog kind scopes", () => {
  it("marks Schedule when the caller lacks a scope creating one needs", () => {
    // Has trigger:create and the schedule scopes, but not workflow:execute.
    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    const schedule = screen.getByRole("button", { name: /Schedule/ })
    expect(schedule).toBeDisabled()
    expect(schedule).toHaveTextContent("No permission")
  })
})

describe("CreateTriggerDialog provider picker", () => {
  it("describes object storage without a provider and starts a new source with the provider picker", async () => {
    const user = userEvent.setup()
    jest
      .mocked(triggersListEventSources)
      .mockResolvedValue({ items: [], has_more: false })

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    const kind = screen.getByRole("button", { name: /Object storage/ })
    expect(kind).toHaveTextContent(
      "Runs when a new object lands in a storage bucket."
    )
    expect(kind).not.toHaveTextContent(/S3|SNS/)
    await user.click(kind)

    expect(
      await screen.findByRole("combobox", { name: "Provider" })
    ).toHaveTextContent("Amazon S3 (via SNS)")
    expect(screen.getByText("New source")).toBeInTheDocument()
    expect(screen.getByLabelText("SNS topic ARN")).toBeInTheDocument()
  })
})

describe("EventSourcePanel for an unknown provider", () => {
  it("still shows the source, with its raw kind", async () => {
    jest.mocked(triggersGetTrigger).mockResolvedValue(TRIGGER)
    jest.mocked(triggersGetEventSource).mockResolvedValue({
      ...SOURCE,
      kind: "gcs_pubsub",
    } as unknown as EventSourceRead)

    renderWithClient(<TriggerDetail triggerId="trigger-1" />)

    expect(
      await screen.findByText(/can't show setup steps for gcs_pubsub sources/)
    ).toBeInTheDocument()
    expect(screen.getByText("gcs_pubsub")).toBeInTheDocument()
  })
})

describe("EventSourcePanel delete and provisioning status", () => {
  it("confirms deletion with bound-trigger and queued-event warning, and deletes when allowed", async () => {
    const user = userEvent.setup()
    const onDeleted = jest.fn()
    jest.mocked(triggersGetEventSource).mockResolvedValue(SOURCE)
    jest.mocked(triggersDeleteEventSource).mockResolvedValue(undefined)

    renderWithClient(
      <EventSourcePanel
        workspaceId="workspace-1"
        sourceId={SOURCE.id}
        onDeleted={onDeleted}
      />
    )

    const deleteButton = await screen.findByRole("button", {
      name: `Delete ${SOURCE.name}`,
    })
    await user.click(deleteButton)

    expect(
      await screen.findByText(`Delete ${SOURCE.name}?`)
    ).toBeInTheDocument()
    expect(
      screen.getByText(
        /Queued and stopped events for this source will be discarded/
      )
    ).toBeInTheDocument()
    expect(
      screen.getByText(/can't delete a source while any trigger uses it/)
    ).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Delete" }))

    await waitFor(() =>
      expect(triggersDeleteEventSource).toHaveBeenCalledWith({
        workspaceId: "workspace-1",
        sourceId: SOURCE.id,
      })
    )
    expect(onDeleted).toHaveBeenCalledTimes(1)
    expect(toast).toHaveBeenCalledWith({ title: "Event source deleted" })
  })

  it("shows the API conflict message when bound triggers block deletion", async () => {
    const user = userEvent.setup()
    const onDeleted = jest.fn()
    jest.mocked(triggersGetEventSource).mockResolvedValue(SOURCE)
    jest.mocked(triggersDeleteEventSource).mockRejectedValue(
      Object.assign(new Error("Conflict"), {
        status: 409,
        body: {
          detail: {
            code: "conflict",
            message:
              "Cannot delete this event source while 1 trigger uses it. Delete or repoint those triggers first.",
          },
        },
      })
    )

    renderWithClient(
      <EventSourcePanel
        workspaceId="workspace-1"
        sourceId={SOURCE.id}
        onDeleted={onDeleted}
      />
    )

    await user.click(
      await screen.findByRole("button", { name: `Delete ${SOURCE.name}` })
    )
    await user.click(await screen.findByRole("button", { name: "Delete" }))

    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Couldn't delete the event source",
          description: expect.stringContaining("1 trigger uses it"),
          variant: "destructive",
        })
      )
    )
    expect(onDeleted).not.toHaveBeenCalled()
  })

  it("hides the delete button without trigger:delete", async () => {
    scopes = { "trigger:read": true, "trigger:update": true }
    jest.mocked(triggersGetEventSource).mockResolvedValue(SOURCE)

    renderWithClient(
      <EventSourcePanel workspaceId="workspace-1" sourceId={SOURCE.id} />
    )

    expect(await screen.findByText(SOURCE.name)).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: `Delete ${SOURCE.name}` })
    ).not.toBeInTheDocument()
  })

  it("shows non-ready provisioning status and provisioning error", async () => {
    jest.mocked(triggersGetEventSource).mockResolvedValue({
      ...SOURCE,
      provisioning_status: "failed",
      provisioning_error: "Region is not enabled for this account",
    })

    renderWithClient(
      <EventSourcePanel workspaceId="workspace-1" sourceId={SOURCE.id} />
    )

    expect(await screen.findByText("Provisioning failed")).toBeInTheDocument()
    expect(
      screen.getByText("Region is not enabled for this account")
    ).toBeInTheDocument()
  })
})

describe("EventSourcesButton and EventSourcesDialog", () => {
  it("stays closed without fetching, lists sources on open, and deletes an unbound source", async () => {
    const user = userEvent.setup()
    jest
      .mocked(triggersListEventSources)
      .mockResolvedValue({ items: [SOURCE], has_more: false })
    jest.mocked(triggersGetEventSource).mockResolvedValue(SOURCE)
    jest.mocked(triggersDeleteEventSource).mockResolvedValue(undefined)

    renderWithClient(<EventSourcesButton />)

    const triggerButton = screen.getByRole("button", { name: "Event sources" })
    expect(triggersListEventSources).not.toHaveBeenCalled()

    await user.click(triggerButton)
    const sourceRow = await screen.findByRole("button", {
      name: new RegExp(SOURCE.name),
    })
    await user.click(sourceRow)

    const deleteButton = await screen.findByRole("button", {
      name: `Delete ${SOURCE.name}`,
    })
    // Refetch after delete returns empty list.
    jest
      .mocked(triggersListEventSources)
      .mockResolvedValue({ items: [], has_more: false })
    await user.click(deleteButton)
    await user.click(await screen.findByRole("button", { name: "Delete" }))

    expect(await screen.findByText(/No event sources yet/)).toBeInTheDocument()
  })

  it("is hidden without the object_triggers entitlement", () => {
    entitled = false
    renderWithClient(<EventSourcesButton />)
    expect(
      screen.queryByRole("button", { name: "Event sources" })
    ).not.toBeInTheDocument()
  })
})

describe("TriggerDetail for a schedule without the schedule scopes", () => {
  it("hides delete and locks the switch", async () => {
    scopes = {
      ...scopes,
      "schedule:update": false,
      "schedule:delete": false,
    }
    jest.mocked(triggersGetTrigger).mockResolvedValue(SCHEDULE_TRIGGER)

    renderWithClient(<TriggerDetail triggerId="trigger-2" />)

    expect(
      await screen.findByRole("switch", {
        name: "Nightly report schedule online",
      })
    ).toBeDisabled()
    expect(
      screen.queryByRole("button", { name: /Delete/ })
    ).not.toBeInTheDocument()
  })
})

describe("describeSchedule", () => {
  it("shows both when cron and interval are both stored", () => {
    const both = {
      ...SCHEDULE_TRIGGER,
      config: { ...SCHEDULE_TRIGGER.config, every: "PT1H" },
    } as TriggerRead
    expect(describeSchedule(SCHEDULE_TRIGGER)).toBe("0 9 * * *")
    expect(describeSchedule(both)).toMatch(/^0 9 \* \* \* or every /)
  })
})

describe("shellQuote", () => {
  it("keeps a value with shell metacharacters as one literal word", () => {
    expect(shellQuote("a b;$(x)'y")).toBe(`'a b;$(x)'"'"'y'`)
  })
})

describe("AddTargetDialog", () => {
  it("locks every control while the target is being added", async () => {
    const user = userEvent.setup()
    scopes = { ...scopes, "agent:read": true, "agent:execute": true }
    presets = [{ id: "preset-9", name: "Report agent", description: null }]
    jest
      .mocked(triggersCreateTriggerBinding)
      .mockReturnValue(new Promise(() => {}) as never)

    renderWithClient(
      <AddTargetDialog
        workspaceId="workspace-1"
        trigger={TRIGGER}
        open
        onOpenChange={jest.fn()}
      />
    )

    await user.click(screen.getByRole("button", { name: /Agent/ }))
    await user.click(screen.getByText("Report agent"))
    await user.type(screen.getByLabelText("Instruction"), "Summarize it")
    await user.click(screen.getByRole("button", { name: "Add target" }))

    await waitFor(() =>
      expect(screen.getByLabelText("Instruction")).toBeDisabled()
    )
    expect(screen.getByRole("button", { name: /Workflow/ })).toBeDisabled()
    expect(screen.getByRole("button", { name: "Add target" })).toBeDisabled()
    expect(triggersCreateTriggerBinding).toHaveBeenCalledWith({
      workspaceId: "workspace-1",
      triggerId: "trigger-1",
      requestBody: {
        target: {
          type: "agent",
          agent_preset_id: "preset-9",
          instruction: "Summarize it",
        },
      },
    })
  })

  it("warns when selecting and binding an unpublished workflow", async () => {
    const user = userEvent.setup()
    scopes = { ...scopes, "workflow:read": true, "workflow:execute": true }
    workflows = [
      { id: "wf_draft123", title: "Draft intake", version: null },
      { id: "wf_pub456", title: "Published intake", version: 2 },
    ]
    const reason =
      "This workflow has not been published yet. Publish it before events can start it."
    jest.mocked(triggersCreateTriggerBinding).mockResolvedValue({
      id: "binding-new",
      trigger_id: "trigger-1",
      target_type: "workflow",
      target_id: "11111111-1111-1111-1111-111111111111",
      target_name: "Draft intake",
      instruction: null,
      status: "online",
      health: "cannot_start",
      health_reason: reason,
      created_at: "2026-12-08T00:00:00Z",
      updated_at: "2026-12-08T00:00:00Z",
    })
    const onOpenChange = jest.fn()

    renderWithClient(
      <AddTargetDialog
        workspaceId="workspace-1"
        trigger={TRIGGER}
        open
        onOpenChange={onOpenChange}
      />
    )

    expect(screen.getByText("Unpublished")).toBeInTheDocument()
    await user.click(screen.getByText("Draft intake"))
    expect(
      screen.getByText(/This workflow has not been published yet/i)
    ).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Add target" }))

    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: "Target added, but can't start yet",
        description: reason,
      })
    )
    expect(onOpenChange).toHaveBeenCalledWith(false)
  })
})

describe("Webhook triggers", () => {
  beforeEach(() => {
    scopes = { ...scopes, "workflow:execute": true }
  })

  it("lists a webhook with its methods and allowlist", async () => {
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValue({ items: [WEBHOOK_TRIGGER], has_more: false })

    renderWithClient(<WorkspaceTriggers />)

    const row = await screen.findByRole("link", {
      name: /Alert intake webhook/,
    })
    expect(row).toHaveTextContent("Webhook")
    expect(row).toHaveTextContent("GET, POST · 1 allowed IP range")
    expect(describeWebhook({ ...WEBHOOK_TRIGGER })).toBe(
      "GET, POST · 1 allowed IP range"
    )
  })

  it("shows the URL and keeps its one target fixed", async () => {
    jest.mocked(triggersGetTrigger).mockResolvedValue(WEBHOOK_TRIGGER)

    renderWithClient(<TriggerDetail triggerId="trigger-3" />)

    expect(await screen.findByText(WEBHOOK_URL)).toBeInTheDocument()
    expect(screen.getByText("10.0.0.0/8")).toBeInTheDocument()
    expect(
      screen.getByText(/A webhook runs the workflow it belongs to/)
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Add target" })
    ).not.toBeInTheDocument()
    expect(
      screen.getByRole("switch", { name: "Alert intake webhook online" })
    ).toBeEnabled()
    expect(
      screen.getByRole("button", { name: "Delete Alert intake webhook" })
    ).toBeInTheDocument()
  })

  it("hides delete and locks the switch without workflow:update", async () => {
    scopes = { ...scopes, "workflow:update": false }
    jest.mocked(triggersGetTrigger).mockResolvedValue(WEBHOOK_TRIGGER)

    renderWithClient(<TriggerDetail triggerId="trigger-3" />)

    expect(
      await screen.findByRole("switch", {
        name: "Alert intake webhook online",
      })
    ).toBeDisabled()
    expect(
      screen.queryByRole("button", { name: /Delete/ })
    ).not.toBeInTheDocument()
  })

  it("marks Webhook when the caller can't change webhooks", () => {
    scopes = { ...scopes, "workflow:update": false }

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    const webhook = screen.getByRole("button", { name: /Webhook/ })
    expect(webhook).toBeDisabled()
    expect(webhook).toHaveTextContent("No permission")
  })

  it("won't create until the workflow's saved settings load, and retries", async () => {
    const user = userEvent.setup()
    workflows = [{ id: "wf_alert", title: "Alert intake", version: null }]
    jest
      .mocked(triggersGetWebhook)
      .mockRejectedValueOnce(
        Object.assign(new Error("Unavailable"), { status: 503 })
      )
      .mockResolvedValue({
        id: "webhook-1",
        secret: "synthetic-secret",
        status: "offline",
        methods: ["GET"],
        allowlisted_cidrs: [],
        include_headers: false,
        workflow_id: "wf_alert",
        url: WEBHOOK_URL,
      })

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Webhook/ }))
    await user.type(screen.getByLabelText("Name"), "Alert intake webhook")
    await user.click(screen.getByRole("combobox", { name: "Workflow" }))
    await user.click(
      await screen.findByRole("option", { name: "Alert intake" })
    )
    expect(
      await screen.findByText(/Couldn't load this workflow's webhook settings/)
    ).toBeInTheDocument()

    // The failed pick is cleared, so Create has nothing to submit.
    await user.click(screen.getByRole("button", { name: "Create trigger" }))
    expect(await screen.findByText("Pick a workflow.")).toBeInTheDocument()
    expect(triggersCreateTrigger).not.toHaveBeenCalled()

    // Picking the same workflow again reads its settings again.
    await user.click(screen.getByRole("combobox", { name: "Workflow" }))
    await user.click(
      await screen.findByRole("option", { name: "Alert intake" })
    )
    await waitFor(() => expect(triggersGetWebhook).toHaveBeenCalledTimes(2))
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Allowed HTTP methods" })
      ).toHaveTextContent("GET")
    )
  })

  it("won't create while an allowlist entry is invalid", async () => {
    const user = userEvent.setup()
    workflows = [{ id: "wf_alert", title: "Alert intake", version: null }]
    jest.mocked(triggersGetWebhook).mockResolvedValue({
      id: "webhook-1",
      secret: "synthetic-secret",
      status: "offline",
      methods: ["POST"],
      allowlisted_cidrs: [],
      include_headers: false,
      workflow_id: "wf_alert",
      url: WEBHOOK_URL,
    })

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Webhook/ }))
    await user.type(screen.getByLabelText("Name"), "Alert intake webhook")
    await user.click(screen.getByRole("combobox", { name: "Workflow" }))
    await user.click(
      await screen.findByRole("option", { name: "Alert intake" })
    )
    await user.type(
      await screen.findByRole("textbox", { name: "IP allowlist" }),
      "10.0.0.0/33{Enter}"
    )
    await user.click(screen.getByRole("button", { name: "Create trigger" }))

    expect(
      await screen.findByText(/An IP allowlist entry was rejected/)
    ).toBeInTheDocument()
    expect(triggersCreateTrigger).not.toHaveBeenCalled()

    // A second Create is the user choosing to go on without it.
    jest.mocked(triggersCreateTrigger).mockResolvedValue(WEBHOOK_TRIGGER)
    await user.click(screen.getByRole("button", { name: "Create trigger" }))
    await waitFor(() => expect(triggersCreateTrigger).toHaveBeenCalledTimes(1))
  })

  it("forgets a rejected allowlist entry when another workflow is picked", async () => {
    const user = userEvent.setup()
    workflows = [
      { id: "wf_alert", title: "Alert intake", version: null },
      { id: "wf_other", title: "Other", version: null },
    ]
    jest.mocked(triggersGetWebhook).mockResolvedValue({
      id: "webhook-1",
      secret: "synthetic-secret",
      status: "offline",
      methods: ["POST"],
      allowlisted_cidrs: [],
      include_headers: false,
      workflow_id: "wf_alert",
      url: WEBHOOK_URL,
    })
    jest.mocked(triggersCreateTrigger).mockResolvedValue(WEBHOOK_TRIGGER)

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Webhook/ }))
    await user.type(screen.getByLabelText("Name"), "Intake")
    await user.click(screen.getByRole("combobox", { name: "Workflow" }))
    await user.click(
      await screen.findByRole("option", { name: "Alert intake" })
    )
    const allowlist = await screen.findByRole("textbox", {
      name: "IP allowlist",
    })
    await user.type(allowlist, "10.0.0.0/33{Enter}")
    expect(await screen.findByRole("alert")).toBeInTheDocument()
    expect(allowlist).toHaveAttribute("aria-invalid", "true")

    await user.click(screen.getByRole("combobox", { name: "Workflow" }))
    await user.click(await screen.findByRole("option", { name: "Other" }))
    await waitFor(() =>
      expect(screen.queryByRole("alert")).not.toBeInTheDocument()
    )
    await user.click(screen.getByRole("button", { name: "Create trigger" }))
    await waitFor(() =>
      expect(triggersCreateTrigger).toHaveBeenCalledWith({
        workspaceId: "workspace-1",
        requestBody: {
          name: "Intake",
          config: {
            kind: "webhook",
            workflow_id: "wf_other",
            methods: ["POST"],
            allowlisted_cidrs: [],
            include_headers: false,
          },
        },
      })
    )
  })

  it("ignores a late read of a workflow picked again", async () => {
    const user = userEvent.setup()
    workflows = [
      { id: "wf_alert", title: "Alert intake", version: null },
      { id: "wf_other", title: "Other", version: null },
    ]
    const settings = (methods: WebhookRead["methods"]): WebhookRead => ({
      id: "webhook-1",
      secret: "synthetic-secret",
      status: "offline",
      methods,
      allowlisted_cidrs: [],
      include_headers: false,
      workflow_id: "wf_alert",
      url: WEBHOOK_URL,
    })
    let releaseFirst: (value: WebhookRead) => void = () => {}
    jest
      .mocked(triggersGetWebhook)
      .mockReturnValueOnce(
        new Promise<WebhookRead>((resolve) => {
          releaseFirst = resolve
        }) as never
      )
      .mockResolvedValueOnce(settings(["POST"]))
      .mockResolvedValueOnce(settings(["GET"]))

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Webhook/ }))
    for (const title of ["Alert intake", "Other", "Alert intake"]) {
      await user.click(screen.getByRole("combobox", { name: "Workflow" }))
      await user.click(await screen.findByRole("option", { name: title }))
    }
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Allowed HTTP methods" })
      ).toHaveTextContent("GET")
    )

    // The first read of Alert intake lands last; it must not win.
    releaseFirst(settings(["POST"]))
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(
      screen.getByRole("button", { name: "Allowed HTTP methods" })
    ).toHaveTextContent("GET")
  })

  it("says a live webhook stays online and sends no status", async () => {
    const user = userEvent.setup()
    workflows = [{ id: "wf_alert", title: "Alert intake", version: null }]
    jest.mocked(triggersGetWebhook).mockResolvedValue({
      id: "webhook-1",
      secret: "synthetic-secret",
      status: "online",
      methods: ["POST"],
      allowlisted_cidrs: [],
      include_headers: false,
      workflow_id: "wf_alert",
      url: WEBHOOK_URL,
    })
    jest.mocked(triggersCreateTrigger).mockResolvedValue(WEBHOOK_TRIGGER)

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Webhook/ }))
    await user.type(screen.getByLabelText("Name"), "Alert intake webhook")
    await user.click(screen.getByRole("combobox", { name: "Workflow" }))
    await user.click(
      await screen.findByRole("option", { name: "Alert intake" })
    )
    expect(
      await screen.findByText("This webhook is online and stays online.")
    ).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Create trigger" }))

    await waitFor(() => expect(triggersCreateTrigger).toHaveBeenCalledTimes(1))
    const [call] = jest.mocked(triggersCreateTrigger).mock.calls
    expect(call[0].requestBody).not.toHaveProperty("status")
  })

  it("starts from the workflow's saved webhook settings", async () => {
    const user = userEvent.setup()
    workflows = [{ id: "wf_alert", title: "Alert intake", version: null }]
    const saved: WebhookRead = {
      id: "webhook-1",
      secret: "synthetic-secret",
      status: "offline",
      methods: ["GET"],
      allowlisted_cidrs: ["10.0.0.0/8"],
      include_headers: true,
      workflow_id: "wf_alert",
      url: WEBHOOK_URL,
    }
    jest.mocked(triggersGetWebhook).mockResolvedValue(saved)
    jest.mocked(triggersCreateTrigger).mockResolvedValue(WEBHOOK_TRIGGER)

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Webhook/ }))
    await user.type(screen.getByLabelText("Name"), "Alert intake webhook")
    await user.click(screen.getByRole("combobox", { name: "Workflow" }))
    await user.click(
      await screen.findByRole("option", { name: "Alert intake" })
    )
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Allowed HTTP methods" })
      ).toHaveTextContent("GET")
    )
    await user.click(screen.getByRole("button", { name: "Create trigger" }))

    await waitFor(() =>
      expect(push).toHaveBeenCalledWith(
        "/workspaces/workspace-1/triggers/trigger-3"
      )
    )
    expect(triggersGetWebhook).toHaveBeenCalledWith({
      workspaceId: "workspace-1",
      workflowId: "wf_alert",
    })
    expect(
      screen.getByRole("textbox", { name: "IP allowlist" })
    ).toBeInTheDocument()
    expect(triggersCreateTrigger).toHaveBeenCalledWith({
      workspaceId: "workspace-1",
      requestBody: {
        name: "Alert intake webhook",
        config: {
          kind: "webhook",
          workflow_id: "wf_alert",
          methods: ["GET"],
          allowlisted_cidrs: ["10.0.0.0/8"],
          include_headers: true,
        },
      },
    })
  })
})

describe("CreateTriggerDialog for a webhook already a trigger", () => {
  beforeEach(() => {
    scopes = { ...scopes, "workflow:execute": true }
    // Radix Select's pointer handling, which jsdom lacks.
    Element.prototype.hasPointerCapture = () => false
    Element.prototype.releasePointerCapture = () => {}
  })

  it("marks workflows whose webhook is already a trigger", async () => {
    const user = userEvent.setup()
    // The API names the workflow by UUID; the workflow list by short ID.
    const listedUuid = "6f1c2a7e-3b4d-4e5f-9a1b-2c3d4e5f6a7b"
    workflows = [
      {
        id: workflowUuidToShortId(listedUuid),
        title: "Alert intake",
        version: 1,
      },
      { id: "wf_other", title: "Other", version: 1 },
    ]
    jest.mocked(triggersListTriggers).mockResolvedValue({
      items: [
        {
          ...WEBHOOK_TRIGGER,
          config: { ...WEBHOOK_TRIGGER.config, workflow_id: listedUuid },
        } as TriggerRead,
      ],
      has_more: false,
      locked: [],
    })

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Webhook/ }))
    await user.click(screen.getByRole("combobox", { name: "Workflow" }))

    const listed = await screen.findByRole("option", {
      name: /Alert intake.*Already a trigger/,
    })
    expect(listed).toHaveAttribute("aria-disabled", "true")
    expect(screen.getByRole("option", { name: "Other" })).not.toHaveAttribute(
      "aria-disabled"
    )
    expect(triggersListTriggers).toHaveBeenCalledWith(
      expect.objectContaining({ workspaceId: "workspace-1", kind: "webhook" })
    )
  })

  it("marks workflows from every page of triggers", async () => {
    const user = userEvent.setup()
    workflows = [
      { id: "wf_first", title: "First page", version: 1 },
      { id: "wf_second", title: "Second page", version: 1 },
    ]
    const listedOn = (workflowId: string, id: string): TriggerRead =>
      ({
        ...WEBHOOK_TRIGGER,
        id,
        config: { ...WEBHOOK_TRIGGER.config, workflow_id: workflowId },
      }) as TriggerRead
    jest
      .mocked(triggersListTriggers)
      .mockResolvedValueOnce({
        items: [listedOn("wf_first", "trigger-a")],
        has_more: true,
        next_cursor: "page-2",
        locked: [],
      })
      .mockResolvedValueOnce({
        items: [listedOn("wf_second", "trigger-b")],
        has_more: false,
        locked: [],
      })

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Webhook/ }))
    await user.click(screen.getByRole("combobox", { name: "Workflow" }))

    for (const title of ["First page", "Second page"]) {
      expect(
        await screen.findByRole("option", {
          name: new RegExp(`${title}.*Already a trigger`),
        })
      ).toHaveAttribute("aria-disabled", "true")
    }
    expect(triggersListTriggers).toHaveBeenLastCalledWith(
      expect.objectContaining({ kind: "webhook", cursor: "page-2" })
    )
  })

  it("brings a refused create's message into view", async () => {
    const user = userEvent.setup()
    // jest.setup.js stubs scrollIntoView, which jsdom lacks.
    const scrollIntoView = jest.spyOn(Element.prototype, "scrollIntoView")
    workflows = [{ id: "wf_alert", title: "Alert intake", version: 1 }]
    jest.mocked(triggersGetWebhook).mockResolvedValue({
      id: "webhook-1",
      secret: "synthetic-secret",
      status: "online",
      methods: ["POST"],
      allowlisted_cidrs: [],
      include_headers: false,
      workflow_id: "wf_alert",
      url: WEBHOOK_URL,
    })
    const conflict =
      "This workflow's webhook is already a trigger. Open it in the Triggers tab to change it."
    jest.mocked(triggersCreateTrigger).mockRejectedValue(
      Object.assign(new Error("Conflict"), {
        status: 409,
        body: { detail: conflict },
      })
    )

    renderWithClient(<CreateTriggerDialog open onOpenChange={jest.fn()} />)

    await user.click(screen.getByRole("button", { name: /Webhook/ }))
    await user.type(screen.getByLabelText("Name"), "Alert intake webhook")
    await user.click(screen.getByRole("combobox", { name: "Workflow" }))
    await user.click(
      await screen.findByRole("option", { name: "Alert intake" })
    )
    await waitFor(() => expect(triggersGetWebhook).toHaveBeenCalled())
    await user.click(screen.getByRole("button", { name: "Create trigger" }))

    const alert = await screen.findByRole("alert")
    expect(alert).toHaveTextContent(conflict)
    expect(scrollIntoView).toHaveBeenCalledWith({ block: "nearest" })
    expect(scrollIntoView.mock.contexts).toContain(alert)
  })
})
