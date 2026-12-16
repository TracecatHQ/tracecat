import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { LayersIcon, RadioIcon } from "lucide-react"
import type { ReactNode } from "react"
import type { TriggerBindingRead, TriggerRead } from "@/client"
import {
  ExtensionBannersSlot,
  findExtensionTargetType,
  findExtensionTriggerKind,
  getExtensionTargetTypes,
  getExtensionTriggerKinds,
  getTriggerDetailViews,
  getWorkspaceTriggersViews,
} from "@/components/extensions/extension-slots"
import { AddTargetDialog } from "@/components/triggers/add-target-dialog"
import { CreateTriggerDialog } from "@/components/triggers/create-trigger-dialog"
import { TriggerDetail } from "@/components/triggers/trigger-detail"
import { getTriggerKindIcon } from "@/components/triggers/trigger-kind-icons"
import {
  TargetChip,
  WorkspaceTriggers,
} from "@/components/triggers/workspace-triggers"
import type { FrontendExtensions } from "@/lib/extensions"
import { QueryClient, QueryClientProvider } from "@/lib/query"

const mockExtensions: FrontendExtensions = {}

jest.mock("@/extensions", () => ({
  get extensions(): FrontendExtensions {
    return mockExtensions
  },
}))

const mockTriggersGetTrigger = jest.fn()
const mockTriggersListTriggers = jest.fn()

jest.mock("@/client", () => ({
  $WebhookMethod: { enum: ["GET", "POST"] },
  $WebhookStatus: { enum: ["online", "offline"] },
  triggersCreateTrigger: jest.fn(),
  triggersCreateTriggerBinding: jest.fn(),
  triggersGetTrigger: (...args: unknown[]) => mockTriggersGetTrigger(...args),
  triggersListTriggers: (...args: unknown[]) =>
    mockTriggersListTriggers(...args),
  triggersListTriggerRuns: jest.fn(async () => ({
    items: [],
    has_more: false,
  })),
  triggersListTriggerStoppedEvents: jest.fn(async () => ({
    items: [],
    has_more: false,
  })),
}))

let mockGrantedScopes = new Set<string>(["trigger:create", "trigger:update"])

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => mockGrantedScopes.has(scope),
}))

jest.mock("@/providers/scopes", () => ({
  useOptionalScopes: () => ({
    scopes: mockGrantedScopes,
    isLoading: false,
    error: null,
    hasScope: (scope: string) => mockGrantedScopes.has(scope),
    hasAnyScope: (list: string[]) => list.some((s) => mockGrantedScopes.has(s)),
    hasAllScopes: (list: string[]) =>
      list.every((s) => mockGrantedScopes.has(s)),
  }),
}))

let mockEntitlements: { loading: boolean; granted: boolean } = {
  loading: false,
  granted: true,
}

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: () => !mockEntitlements.loading && mockEntitlements.granted,
    hasEntitlementData: !mockEntitlements.loading,
    isLoading: mockEntitlements.loading,
  }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "ws-1",
}))

const mockPush = jest.fn()
const mockReplace = jest.fn()
let mockSearchParams = new URLSearchParams()

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockPush, replace: mockReplace }),
  usePathname: () => "/workspaces/ws-1/triggers",
  useSearchParams: () => mockSearchParams,
}))

jest.mock("@/components/ui/use-toast", () => ({ toast: jest.fn() }))

jest.mock("@/lib/hooks", () => ({
  useWorkflowManager: () => ({ workflows: [], workflowsLoading: false }),
}))

jest.mock("@/hooks/use-agent-presets", () => ({
  useAgentPresets: () => ({ presets: [], presetsIsLoading: false }),
}))

jest.mock("@/components/triggers/form-trigger-rows", () => ({
  FormTriggerRows: () => null,
  FormsLockedNote: () => null,
  useFormTriggers: () => ({
    forms: [],
    isLoading: false,
    error: null,
    locked: false,
  }),
}))

function renderWithClient(ui: ReactNode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(ui, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  })
}

function makeExtensionTrigger(overrides?: Partial<TriggerRead>): TriggerRead {
  return {
    id: "trig-ext-1",
    name: "Custom intake",
    kind: "custom_stream" as TriggerRead["kind"],
    status: "online",
    config: { kind: "custom_stream" } as unknown as TriggerRead["config"],
    bindings: [],
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  }
}

function resetExtensions() {
  delete mockExtensions.triggerKinds
  delete mockExtensions.triggerTargetTypes
  delete mockExtensions.extraViews
  delete mockExtensions.banners
  delete mockExtensions.useRunningComposer
}

beforeEach(() => {
  jest.clearAllMocks()
  resetExtensions()
  mockGrantedScopes = new Set<string>([
    "trigger:create",
    "trigger:read",
    "trigger:update",
    "trigger:delete",
    "workflow:read",
    "workflow:execute",
    "agent:read",
    "agent:execute",
  ])
  mockEntitlements = { loading: false, granted: true }
  mockSearchParams = new URLSearchParams()
  mockTriggersListTriggers.mockResolvedValue({
    items: [],
    counts: [],
    locked: [],
    has_more: false,
  })
})

describe("FrontendExtensions registry helpers and slots", () => {
  it("renders nothing and returns empty collections when registry is empty", () => {
    expect(getExtensionTriggerKinds({})).toEqual([])
    expect(findExtensionTriggerKind("custom_stream", {})).toBeUndefined()
    expect(getExtensionTargetTypes({})).toEqual([])
    expect(findExtensionTargetType("custom_target", {})).toBeUndefined()
    expect(getWorkspaceTriggersViews({ workspaceId: "ws-1" }, {})).toEqual([])
    expect(
      getTriggerDetailViews(
        { workspaceId: "ws-1", trigger: makeExtensionTrigger() },
        {}
      )
    ).toEqual([])

    const { container: wsBannerContainer } = render(
      <ExtensionBannersSlot
        placement="workspace-triggers"
        context={{ workspaceId: "ws-1" }}
        registry={{}}
      />
    )
    expect(wsBannerContainer).toBeEmptyDOMElement()

    const { container: detailBannerContainer } = render(
      <ExtensionBannersSlot
        placement="trigger-detail"
        context={{ workspaceId: "ws-1", trigger: makeExtensionTrigger() }}
        registry={{}}
      />
    )
    expect(detailBannerContainer).toBeEmptyDOMElement()
  })

  it("ignores extension entries that collide with built-in kinds, targets, or tabs", () => {
    const collidingRegistry: FrontendExtensions = {
      triggerKinds: [
        {
          kind: "webhook",
          label: "Shadow webhook",
          description: "Must be ignored",
          icon: RadioIcon,
        },
        {
          kind: "custom_stream",
          label: "Custom stream",
          description: "Valid extension kind",
          icon: RadioIcon,
        },
        {
          kind: "custom_stream",
          label: "Duplicate",
          description: "Ignored duplicate",
          icon: LayersIcon,
        },
      ],
      triggerTargetTypes: [
        { type: "workflow", label: "Shadow workflow", icon: LayersIcon },
        { type: "agent", label: "Shadow agent", icon: LayersIcon },
        { type: "custom_target", label: "Custom target", icon: LayersIcon },
      ],
      extraViews: [
        {
          id: "overview",
          placement: "trigger-detail",
          label: "Shadow overview",
          Component: () => <div>shadow</div>,
        },
        {
          id: "diagnostics",
          placement: "trigger-detail",
          label: "Diagnostics",
          Component: () => <div>diag</div>,
        },
      ],
    }

    expect(
      getExtensionTriggerKinds(collidingRegistry).map((k) => k.kind)
    ).toEqual(["custom_stream"])
    expect(
      findExtensionTriggerKind("webhook", collidingRegistry)
    ).toBeUndefined()
    expect(
      getExtensionTargetTypes(collidingRegistry).map((t) => t.type)
    ).toEqual(["custom_target"])
    expect(
      findExtensionTargetType("workflow", collidingRegistry)
    ).toBeUndefined()
    expect(
      getTriggerDetailViews(
        { workspaceId: "ws-1", trigger: makeExtensionTrigger() },
        collidingRegistry
      ).map((v) => v.id)
    ).toEqual(["diagnostics"])

    // A workspace-triggers extra view may share its id with an extension trigger kind
    // because extension kinds do not receive automatic built-in kind tabs.
    const sharedIdRegistry: FrontendExtensions = {
      triggerKinds: [
        {
          kind: "custom_stream",
          label: "Custom stream",
          description: "Valid extension kind",
          icon: RadioIcon,
        },
      ],
      extraViews: [
        {
          id: "custom_stream",
          placement: "workspace-triggers",
          label: "Custom stream",
          Component: () => <div>custom stream view</div>,
        },
      ],
    }
    expect(
      getWorkspaceTriggersViews({ workspaceId: "ws-1" }, sharedIdRegistry).map(
        (v) => v.id
      )
    ).toEqual(["custom_stream"])
  })

  it("renders matching banners and hides non-matching or invisible banners", () => {
    const registry: FrontendExtensions = {
      banners: [
        {
          id: "visible-banner",
          placement: "workspace-triggers",
          Component: ({ workspaceId }) => (
            <div role="status">Banner for {workspaceId}</div>
          ),
        },
        {
          id: "hidden-banner",
          placement: "workspace-triggers",
          isVisible: () => false,
          Component: () => <div>Should not show</div>,
        },
        {
          id: "other-placement",
          placement: "trigger-detail",
          Component: () => <div>Wrong placement</div>,
        },
      ],
    }

    render(
      <ExtensionBannersSlot
        placement="workspace-triggers"
        context={{ workspaceId: "ws-42" }}
        registry={registry}
      />
    )

    expect(screen.getByText("Banner for ws-42")).toBeInTheDocument()
    expect(screen.queryByText("Should not show")).not.toBeInTheDocument()
    expect(screen.queryByText("Wrong placement")).not.toBeInTheDocument()
  })
})

describe("Triggers UI extension slot integration", () => {
  it("renders extension trigger kinds in CreateTriggerDialog and invokes onCreated", async () => {
    const user = userEvent.setup()
    const onOpenChange = jest.fn()

    mockExtensions.triggerKinds = [
      {
        kind: "custom_stream",
        label: "Custom stream",
        description: "Collects structured signals.",
        icon: RadioIcon,
        CreateForm: ({ formId, workspaceId, onCreated }) => (
          <form
            id={formId}
            onSubmit={(event) => {
              event.preventDefault()
              onCreated(`/workspaces/${workspaceId}/triggers/trig-new`)
            }}
          >
            <p>Custom stream fields for {workspaceId}</p>
          </form>
        ),
      },
    ]

    expect(getTriggerKindIcon("custom_stream")).toBe(RadioIcon)

    renderWithClient(
      <CreateTriggerDialog open={true} onOpenChange={onOpenChange} />
    )

    await user.click(screen.getByRole("button", { name: /Custom stream/i }))
    expect(
      screen.getByText("Custom stream fields for ws-1")
    ).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Create trigger" }))
    expect(onOpenChange).toHaveBeenCalledWith(false)
    expect(mockPush).toHaveBeenCalledWith("/workspaces/ws-1/triggers/trig-new")
  })

  it("renders extension banners, trigger kind rows, and extra views in WorkspaceTriggers", async () => {
    const trigger = makeExtensionTrigger()
    mockTriggersListTriggers.mockResolvedValue({
      items: [trigger],
      counts: [{ kind: "custom_stream", count: 1 }],
      locked: [],
      has_more: false,
    })

    mockExtensions.banners = [
      {
        id: "ws-notice",
        placement: "workspace-triggers",
        Component: () => <div>Extension workspace banner</div>,
      },
    ]
    mockExtensions.triggerKinds = [
      {
        kind: "custom_stream",
        label: "Custom stream",
        description: "Collects signals.",
        icon: RadioIcon,
        describeSource: () => "stream://alpha",
      },
    ]
    mockExtensions.extraViews = [
      {
        id: "extra-overview",
        placement: "workspace-triggers",
        label: "Extra view",
        icon: LayersIcon,
        Component: ({ workspaceId }) => (
          <div>Extra workspace view for {workspaceId}</div>
        ),
      },
    ]

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByText("Extension workspace banner")
    ).toBeInTheDocument()
    expect(await screen.findByText("Custom intake")).toBeInTheDocument()
    expect(screen.getByText("stream://alpha")).toBeInTheDocument()
    expect(screen.getByRole("tab", { name: "Extra view" })).toBeInTheDocument()

    // Selecting the extra view via search param renders its component.
    mockSearchParams = new URLSearchParams("kind=extra-overview")
    renderWithClient(<WorkspaceTriggers />)
    expect(
      await screen.findByText("Extra workspace view for ws-1")
    ).toBeInTheDocument()
  })

  it("renders extension target types in AddTargetDialog and TargetChip", async () => {
    const user = userEvent.setup()
    const onOpenChange = jest.fn()
    const trigger = makeExtensionTrigger()

    mockExtensions.triggerTargetTypes = [
      {
        type: "custom_target",
        label: "Custom target",
        icon: LayersIcon,
        AddForm: ({ formId, onAdded }) => (
          <form
            id={formId}
            onSubmit={(event) => {
              event.preventDefault()
              onAdded()
            }}
          >
            <p>Pick a custom target</p>
          </form>
        ),
      },
    ]

    renderWithClient(
      <AddTargetDialog
        workspaceId="ws-1"
        trigger={trigger}
        open={true}
        onOpenChange={onOpenChange}
      />
    )

    await user.click(screen.getByRole("button", { name: "Custom target" }))
    expect(screen.getByText("Pick a custom target")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Add target" }))
    expect(onOpenChange).toHaveBeenCalledWith(false)

    const binding: TriggerBindingRead = {
      id: "bind-1",
      trigger_id: "trig-ext-1",
      target_type: "custom_target" as TriggerBindingRead["target_type"],
      target_id: "tgt-1",
      target_name: "Downstream sink",
      status: "online",
      health: "ok",
      health_reason: null,
      instruction: null,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    }
    render(<TargetChip binding={binding} />)
    expect(screen.getByText("Downstream sink")).toBeInTheDocument()
  })

  it("renders extension Details, banner, target row, and extra view tab in TriggerDetail", async () => {
    const trigger = makeExtensionTrigger({
      bindings: [
        {
          id: "bind-1",
          trigger_id: "trig-ext-1",
          target_type: "custom_target" as TriggerBindingRead["target_type"],
          target_id: "tgt-1",
          target_name: "Downstream sink",
          status: "online",
          health: "ok",
          health_reason: null,
          instruction: null,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        },
      ],
    })
    mockTriggersGetTrigger.mockResolvedValue(trigger)

    mockExtensions.triggerKinds = [
      {
        kind: "custom_stream",
        label: "Custom stream",
        description: "Collects signals.",
        icon: RadioIcon,
        Details: ({ trigger: current }) => (
          <div>Custom settings for {current.name}</div>
        ),
      },
    ]
    mockExtensions.triggerTargetTypes = [
      {
        type: "custom_target",
        label: "Sink",
        icon: LayersIcon,
        getHref: (wsId, b) => `/workspaces/${wsId}/triggers/${b.target_id}`,
      },
    ]
    mockExtensions.banners = [
      {
        id: "detail-banner",
        placement: "trigger-detail",
        Component: ({ trigger: current }) => (
          <div>Detail banner for {current.id}</div>
        ),
      },
    ]
    mockExtensions.extraViews = [
      {
        id: "diagnostics",
        placement: "trigger-detail",
        label: "Diagnostics",
        Component: ({ trigger: current }) => (
          <div>Diagnostics panel for {current.name}</div>
        ),
      },
    ]

    mockSearchParams = new URLSearchParams("tab=diagnostics")
    renderWithClient(<TriggerDetail triggerId="trig-ext-1" />)

    expect(
      await screen.findByText("Detail banner for trig-ext-1")
    ).toBeInTheDocument()
    expect(
      screen.getByText("Custom settings for Custom intake")
    ).toBeInTheDocument()
    expect(
      screen.getByRole("link", { name: "Downstream sink" })
    ).toHaveAttribute("href", "/workspaces/ws-1/triggers/tgt-1")
    expect(screen.getByRole("tab", { name: "Diagnostics" })).toBeInTheDocument()
    expect(
      screen.getByText("Diagnostics panel for Custom intake")
    ).toBeInTheDocument()
  })

  it("gates extension trigger kinds and target types on arbitrary custom scopes", async () => {
    const user = userEvent.setup()
    const trigger = makeExtensionTrigger()

    mockExtensions.triggerKinds = [
      {
        kind: "custom_stream",
        label: "Custom stream",
        description: "Needs custom scope.",
        icon: RadioIcon,
        scopes: { create: ["custom:stream:create"] },
        CreateForm: ({ formId }) => <form id={formId} />,
      },
    ]
    mockExtensions.triggerTargetTypes = [
      {
        type: "custom_target",
        label: "Custom target",
        icon: LayersIcon,
        executeScope: "custom:target:execute",
        AddForm: ({ formId }) => <form id={formId}>Custom form</form>,
      },
    ]

    // Without custom scope, create kind option and add-target submit are disabled.
    const { rerender: rerenderCreate } = renderWithClient(
      <CreateTriggerDialog open={true} onOpenChange={jest.fn()} />
    )
    expect(
      screen.getByRole("button", { name: /Custom stream/i })
    ).toBeDisabled()

    mockGrantedScopes.add("custom:stream:create")
    rerenderCreate(<CreateTriggerDialog open={true} onOpenChange={jest.fn()} />)
    expect(screen.getByRole("button", { name: /Custom stream/i })).toBeEnabled()

    renderWithClient(
      <AddTargetDialog
        workspaceId="ws-1"
        trigger={trigger}
        open={true}
        onOpenChange={jest.fn()}
      />
    )
    await user.click(screen.getByRole("button", { name: "Custom target" }))
    expect(screen.getByText(/custom:target:execute/)).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Add target" })).toBeDisabled()
  })

  it("falls back to workflow when an active extension target stops being attachable", async () => {
    const user = userEvent.setup()
    let attachable = true
    const trigger = makeExtensionTrigger()

    mockExtensions.triggerTargetTypes = [
      {
        type: "custom_target",
        label: "Custom target",
        icon: LayersIcon,
        canAttachToTrigger: () => attachable,
        AddForm: ({ formId }) => <form id={formId}>Custom form</form>,
      },
    ]

    const { rerender } = renderWithClient(
      <AddTargetDialog
        workspaceId="ws-1"
        trigger={trigger}
        open={true}
        onOpenChange={jest.fn()}
      />
    )
    await user.click(screen.getByRole("button", { name: "Custom target" }))
    expect(screen.getByText("Custom form")).toBeInTheDocument()

    // Extension target becomes unattachable: dialog cleanly falls back to workflow.
    attachable = false
    rerender(
      <AddTargetDialog
        workspaceId="ws-1"
        trigger={{ ...trigger }}
        open={true}
        onOpenChange={jest.fn()}
      />
    )
    expect(screen.queryByText("Custom form")).not.toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Add target" }))
    expect(screen.getByText("Pick a workflow.")).toBeInTheDocument()
  })

  it("does not forward extension kind params to GET /triggers and hides single kind tab beside extra views", async () => {
    mockTriggersListTriggers.mockResolvedValue({
      items: [],
      counts: [{ kind: "webhook", count: 2 }],
      locked: [],
      has_more: false,
    })
    mockExtensions.triggerKinds = [
      {
        kind: "custom_stream",
        label: "Custom stream",
        description: "Collects signals.",
        icon: RadioIcon,
      },
    ]
    mockExtensions.extraViews = [
      {
        id: "extra-overview",
        placement: "workspace-triggers",
        label: "Extra view",
        Component: () => <div>Extra view body</div>,
      },
    ]
    mockSearchParams = new URLSearchParams("kind=custom_stream")

    renderWithClient(<WorkspaceTriggers />)

    expect(
      await screen.findByRole("tab", { name: "Extra view" })
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("tab", { name: /Webhook/i })
    ).not.toBeInTheDocument()
    expect(mockTriggersListTriggers).toHaveBeenCalled()
    for (const call of mockTriggersListTriggers.mock.calls) {
      const arg = call[0] as { kind?: string } | undefined
      expect(arg?.kind).toBeUndefined()
    }
  })
  it.each([
    { name: "entitled", loading: false, granted: true, shown: true },
    { name: "not entitled", loading: false, granted: false, shown: false },
    {
      name: "entitlements loading",
      loading: true,
      granted: true,
      shown: false,
    },
  ])(
    "gates entitlement-scoped extra views in WorkspaceTriggers when $name",
    async ({ loading, granted, shown }) => {
      mockEntitlements = { loading, granted }
      mockExtensions.extraViews = [
        {
          id: "gated-view",
          placement: "workspace-triggers",
          label: "Gated view",
          entitlement: "trigger_targets",
          Component: () => <div>Gated view body</div>,
        },
        {
          id: "open-view",
          placement: "workspace-triggers",
          label: "Open view",
          Component: () => <div>Open view body</div>,
        },
      ]
      // A deep link to the gated view.
      mockSearchParams = new URLSearchParams("kind=gated-view")

      renderWithClient(<WorkspaceTriggers />)

      expect(
        await screen.findByRole("tab", { name: "Open view" })
      ).toBeInTheDocument()
      if (shown) {
        expect(
          screen.getByRole("tab", { name: "Gated view" })
        ).toBeInTheDocument()
        expect(screen.getByText("Gated view body")).toBeInTheDocument()
      } else {
        expect(
          screen.queryByRole("tab", { name: "Gated view" })
        ).not.toBeInTheDocument()
        expect(screen.queryByText("Gated view body")).not.toBeInTheDocument()
        // The deep link falls back to All, like an unknown kind.
        expect(screen.getByRole("tab", { name: /^All/ })).toHaveAttribute(
          "aria-selected",
          "true"
        )
      }
    }
  )

  it("includes extra view counts in the All tab and links to non-empty extra views", async () => {
    const user = userEvent.setup()
    mockTriggersListTriggers.mockResolvedValue({
      items: [],
      counts: [],
      locked: [],
      has_more: false,
    })
    mockExtensions.extraViews = [
      {
        id: "extra-queues",
        placement: "workspace-triggers",
        label: "Extra queues",
        useCount: () => 2,
        Component: () => <div>Extra queues body</div>,
      },
    ]

    renderWithClient(<WorkspaceTriggers />)

    const linkRow = await screen.findByRole("button", { name: /Extra queues/ })
    expect(
      screen.getByRole("tab", { name: "Extra queues 2" })
    ).toBeInTheDocument()
    expect(screen.getByRole("tab", { name: "All 2" })).toBeInTheDocument()
    expect(screen.queryByText("No triggers yet")).not.toBeInTheDocument()

    await user.click(linkRow)
    expect(mockReplace).toHaveBeenCalledWith(
      "/workspaces/ws-1/triggers?kind=extra-queues",
      { scroll: false }
    )
  })

  it("does not invoke useCount for entitlement-gated extra views while hidden", async () => {
    mockEntitlements = { loading: false, granted: false }
    const useCount = jest.fn(() => 5)
    mockTriggersListTriggers.mockResolvedValue({
      items: [],
      counts: [{ kind: "webhook", count: 1 }],
      locked: [],
      has_more: false,
    })
    mockExtensions.extraViews = [
      {
        id: "gated-view",
        placement: "workspace-triggers",
        label: "Gated view",
        entitlement: "trigger_targets",
        useCount,
        Component: () => <div>Gated view body</div>,
      },
    ]

    renderWithClient(<WorkspaceTriggers />)

    expect(await screen.findByText("No triggers yet")).toBeInTheDocument()
    expect(useCount).not.toHaveBeenCalled()
  })

  it("holds the empty state and All count while an extra view count is loading, and settles on null", async () => {
    let count: number | null | undefined
    mockTriggersListTriggers.mockResolvedValue({
      items: [],
      counts: [],
      locked: [],
      has_more: false,
    })
    mockExtensions.extraViews = [
      {
        id: "extra-queues",
        placement: "workspace-triggers",
        label: "Extra queues",
        useCount: () => count,
        Component: () => <div>Extra queues body</div>,
      },
    ]

    const { rerender } = renderWithClient(<WorkspaceTriggers />)

    expect(await screen.findByRole("tab", { name: "All" })).toBeInTheDocument()
    expect(screen.queryByText("No triggers yet")).not.toBeInTheDocument()

    // Once useCount settles to null (unavailable/disabled), empty state renders.
    count = null
    rerender(<WorkspaceTriggers />)
    expect(await screen.findByText("No triggers yet")).toBeInTheDocument()
    expect(screen.getByRole("tab", { name: "All 0" })).toBeInTheDocument()
  })
})
