import { fireEvent, render, screen } from "@testing-library/react"
import type { MCPIntegrationRead, RegistryActionReadMinimal } from "@/client"
import {
  buildChatToolIndex,
  ChatToolsPicker,
  DEFAULT_CAPABILITY_GROUPS,
} from "@/components/chat/chat-tools-picker"

const runrevealIntegration = {
  id: "mcp-1",
  workspace_id: "workspace-1",
  name: "RunReveal",
  description: "RunReveal MCP",
  slug: "runreveal",
  server_type: "http",
  server_uri: "https://mcp.example.test",
  auth_type: "OAUTH2",
  oauth_integration_id: null,
  state: "connected",
  stdio_command: null,
  stdio_args: null,
  has_stdio_env: false,
  timeout: null,
  created_at: "2024-01-01T00:00:00.000Z",
  updated_at: "2024-01-01T00:00:00.000Z",
} satisfies MCPIntegrationRead

function registryAction(
  action: string,
  overrides: Partial<RegistryActionReadMinimal> = {}
): RegistryActionReadMinimal {
  return {
    id: action,
    name: action,
    description: `${action} description`,
    namespace: action.split(".").slice(0, -1).join("."),
    type: "udf",
    origin: "tracecat",
    action,
    ...overrides,
  }
}

describe("DEFAULT_CAPABILITY_GROUPS", () => {
  /**
   * This must mirror `WORKSPACE_CHAT_DEFAULT_TOOLS` in
   * `tracecat/chat/tools.py`. The two lists are hand-maintained in different
   * languages, so this test pins the exact set to force a deliberate edit here
   * whenever the backend defaults change (the prior drift showed only
   * `create_workflow` under Workflows while the backend had eight tools).
   */
  it("matches the backend workspace-chat default tool set", () => {
    const actual = DEFAULT_CAPABILITY_GROUPS.flatMap((group) => group.tools)
    expect([...actual].sort()).toEqual(
      [
        // ai.agent.* (agent presets)
        "ai.agent.create_preset",
        "ai.agent.get_preset",
        "ai.agent.list_presets",
        "ai.agent.update_preset",
        // core.cases.*
        "core.cases.aggregate_cases",
        "core.cases.create_case",
        "core.cases.delete_case",
        "core.cases.get_case",
        "core.cases.list_cases",
        "core.cases.search_cases",
        "core.cases.update_case",
        // core.table.*
        "core.table.aggregate_rows",
        "core.table.create_column",
        "core.table.create_table",
        "core.table.delete_column",
        "core.table.delete_row",
        "core.table.download",
        "core.table.get_table_metadata",
        "core.table.insert_row",
        "core.table.insert_rows",
        "core.table.is_in",
        "core.table.list_tables",
        "core.table.lookup",
        "core.table.lookup_many",
        "core.table.search_rows",
        "core.table.update_column",
        "core.table.update_row",
        "core.table.update_table",
        // core.workflow.*
        "core.workflow.create_workflow",
        "core.workflow.edit_workflow",
        "core.workflow.execute",
        "core.workflow.get_authoring_context",
        "core.workflow.get_case_trigger",
        "core.workflow.get_status",
        "core.workflow.get_webhook",
        "core.workflow.get_workflow",
        "core.workflow.list_executions",
        "core.workflow.publish",
        "core.workflow.run",
        "core.workflow.update_case_trigger",
        "core.workflow.update_webhook",
      ].sort()
    )
  })

  it("lists every workflow tool under the Workflows capability", () => {
    const workflows = DEFAULT_CAPABILITY_GROUPS.find(
      (group) => group.id === "workflows"
    )
    expect(workflows?.tools).toContain("core.workflow.execute")
    expect(workflows?.tools).toContain("core.workflow.publish")
    expect(workflows?.tools).toContain("core.workflow.run")
    expect(workflows?.tools).toContain("core.workflow.list_executions")
    expect(workflows?.tools).toContain("core.workflow.get_status")
    expect(workflows?.tools.length).toBe(13)
  })
})

const WORKSPACE_DEFAULTS = new Set(
  DEFAULT_CAPABILITY_GROUPS.flatMap((group) => group.tools)
)

function indexKeys(
  options: Partial<Parameters<typeof buildChatToolIndex>[0]> = {}
): string[] {
  return buildChatToolIndex({
    registryActions: [],
    selectedTools: [],
    mcpIntegrations: [],
    selectedMcpIntegrations: [],
    mcpEnabled: true,
    defaultTools: new Set(),
    formsEnabled: false,
    ...options,
  }).entries.map((entry) => entry.id)
}

describe("buildChatToolIndex", () => {
  it("offers only actions whose credentials are set up", () => {
    expect(
      indexKeys({
        registryActions: [
          registryAction("tools.acme.ready"),
          registryAction("tools.acme.missing"),
        ],
        unconfiguredActions: new Set(["tools.acme.missing"]),
      })
    ).toEqual(["tools.acme.ready"])
  })

  it("offers every action while readiness is unknown", () => {
    expect(
      indexKeys({
        registryActions: [
          registryAction("tools.acme.ready"),
          registryAction("tools.acme.missing"),
        ],
      })
    ).toEqual(["tools.acme.ready", "tools.acme.missing"])
  })

  it("keeps a selected tool that lost its credentials so it can be removed", () => {
    expect(
      indexKeys({
        registryActions: [registryAction("tools.acme.missing")],
        selectedTools: ["tools.acme.missing"],
        unconfiguredActions: new Set(["tools.acme.missing"]),
      })
    ).toEqual(["tools.acme.missing"])
  })

  it("marks a selected tool that lost its credentials", () => {
    const index = buildChatToolIndex({
      registryActions: [registryAction("tools.acme.missing")],
      selectedTools: ["tools.acme.missing"],
      mcpIntegrations: [],
      selectedMcpIntegrations: [],
      mcpEnabled: true,
      defaultTools: new Set(),
      formsEnabled: false,
      unconfiguredActions: new Set(["tools.acme.missing"]),
    })
    expect(index.byKey.get("tools.acme.missing")?.description).toBe(
      "Credentials are not set up. Add them or remove this tool."
    )
  })

  it("marks a selected MCP integration that is not connected", () => {
    const index = buildChatToolIndex({
      registryActions: [],
      selectedTools: [],
      mcpIntegrations: [{ ...runrevealIntegration, state: "reauth_required" }],
      selectedMcpIntegrations: [runrevealIntegration.id],
      mcpEnabled: true,
      defaultTools: new Set(),
      formsEnabled: false,
    })
    expect(index.byKey.get(`mcp:${runrevealIntegration.id}`)?.description).toBe(
      "This MCP integration is not connected. Reconnect it or remove it."
    )
  })

  it("lists a selected tool the registry no longer has", () => {
    const index = buildChatToolIndex({
      registryActions: [],
      selectedTools: ["tools.gone.call"],
      mcpIntegrations: [],
      selectedMcpIntegrations: [],
      mcpEnabled: true,
      defaultTools: new Set(),
      formsEnabled: false,
    })
    expect(index.groups.map((group) => group.title)).toEqual([
      "No longer available",
    ])
    expect(index.byKey.get("tools.gone.call")).toBeDefined()
  })

  it("does not offer actions excluded from agent toolsets", () => {
    expect(
      indexKeys({
        registryActions: [
          registryAction("core.script.run_python"),
          registryAction("core.http_request"),
        ],
      })
    ).toEqual(["core.http_request"])
  })

  it("leaves out the surface's always-on defaults unless selected", () => {
    expect(
      indexKeys({
        registryActions: [
          registryAction("core.cases.aggregate_cases"),
          registryAction("core.table.aggregate_rows"),
        ],
        selectedTools: ["core.table.aggregate_rows"],
        defaultTools: WORKSPACE_DEFAULTS,
      })
    ).toEqual(["core.table.aggregate_rows"])
  })

  it("offers form tools only with Forms", () => {
    const registryActions = [registryAction("core.forms.get_form")]
    expect(indexKeys({ registryActions })).toEqual([])
    expect(indexKeys({ registryActions, formsEnabled: true })).toEqual([
      "core.forms.get_form",
    ])
  })

  it("offers only connected MCP integrations, keeping selected ones", () => {
    const pending = {
      ...runrevealIntegration,
      id: "mcp-2",
      slug: "pending",
      state: "configured",
    } satisfies MCPIntegrationRead
    const errored = {
      ...runrevealIntegration,
      id: "mcp-3",
      slug: "errored",
      state: "error",
    } satisfies MCPIntegrationRead
    expect(
      indexKeys({
        mcpIntegrations: [runrevealIntegration, pending, errored],
        selectedMcpIntegrations: ["mcp-3", "mcp-gone"],
      })
    ).toEqual(["mcp:mcp-1", "mcp:mcp-3", "mcp:mcp-gone"])
  })

  it("lists no MCP integrations when MCP is off for the surface", () => {
    expect(
      indexKeys({
        mcpIntegrations: [runrevealIntegration],
        selectedMcpIntegrations: ["mcp-1"],
        mcpEnabled: false,
      })
    ).toEqual([])
  })
})

describe("ChatToolsPicker", () => {
  it("opens the tool picker with links to set up more tools", () => {
    render(
      <ChatToolsPicker
        registryActions={[registryAction("tools.acme.ready")]}
        selectedTools={["tools.acme.ready"]}
        onToolsChange={jest.fn()}
        mcpIntegrations={[runrevealIntegration]}
        selectedMcpIntegrations={[]}
        onMcpChange={jest.fn()}
        surface="workspace-chat"
        mcpIntegrationsHref="/workspaces/ws/mcp-servers"
        credentialsHref="/workspaces/ws/credentials"
      />
    )

    fireEvent.click(screen.getByRole("button", { name: "Tools (1)" }))

    expect(screen.getByRole("dialog")).toBeInTheDocument()
    expect(screen.getByLabelText("Search tools")).toBeInTheDocument()
    expect(
      screen.getByRole("link", { name: "Add credentials" })
    ).toHaveAttribute("href", "/workspaces/ws/credentials")
    expect(
      screen.getByRole("link", { name: "Connect MCP server" })
    ).toHaveAttribute("href", "/workspaces/ws/mcp-servers")
    expect(
      screen.getByText(
        "cases, tables, workflows, and agent presets tools are always on"
      )
    ).toBeInTheDocument()
  })

  it("does not open while disabled", () => {
    render(
      <ChatToolsPicker
        registryActions={[]}
        selectedTools={[]}
        onToolsChange={jest.fn()}
        mcpIntegrations={[]}
        selectedMcpIntegrations={[]}
        onMcpChange={jest.fn()}
        disabled
      />
    )

    fireEvent.click(screen.getByRole("button", { name: "Tools" }))

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
  })
})
