import { fireEvent, render, screen } from "@testing-library/react"
import type {
  AgentPresetResourceBindingRead,
  AgentPresetResourceToolRead,
  AgentPresetSkillResourceBindingRead,
} from "@/client"
import {
  AgentPresetResourcesPanel,
  dropDetachedSkillRules,
  type ToolApprovalRule,
} from "@/components/agents/agent-preset-resources-panel"

jest.mock("@/components/agents/resource-binding-controls", () => ({
  ...jest.requireActual("@/components/agents/resource-binding-controls"),
  ResourceAccessSelect: ({
    value,
    label,
    onChange,
  }: {
    value: string
    label: string
    onChange: (access: string) => void
  }) => (
    <select
      aria-label={`Access to ${label}`}
      value={value}
      onChange={(event) => onChange(event.target.value)}
    >
      <option value="read">Read</option>
      <option value="write">Read and write</option>
    </select>
  ),
  RESOURCE_KIND_UI: {
    table: {
      title: "Tables",
      addLabel: "Add table",
      icon: () => null,
      Picker: () => null,
    },
    case: {
      title: "Cases",
      addLabel: "Add case",
      icon: () => null,
      Picker: () => null,
    },
  },
}))

const TABLE_ID = "00000000-0000-4000-8000-000000000001"
const SKILL_TABLE_ID = "00000000-0000-4000-8000-000000000002"

const OLD_UPDATE = "resource.table.old_alerts_1a2b3c4d.update_row"
const OLD_INSERT = "resource.table.old_alerts_1a2b3c4d.insert_row"

function tool(
  operation: string,
  access: "read" | "write",
  requiresApproval = false,
  olderNames: string[] = []
): AgentPresetResourceToolRead {
  const name = `resource.table.alerts_1a2b3c4d.${operation}`
  return {
    name,
    operation,
    access,
    action: `core.table.${operation}`,
    requires_approval: requiresApproval,
    rule_names: [name, ...olderNames],
  }
}

const TOOLS = [
  tool("search_rows", "read"),
  tool("lookup_rows", "read"),
  tool("insert_row", "write", true, [OLD_INSERT]),
  tool("update_row", "write", false, [OLD_UPDATE]),
]

const SAVED: AgentPresetResourceBindingRead[] = [
  {
    kind: "table",
    resource_id: TABLE_ID,
    access: "write",
    name: "alerts",
    tools: TOOLS,
  },
]

const FROM_SKILL: AgentPresetSkillResourceBindingRead[] = [
  {
    kind: "table",
    resource_id: SKILL_TABLE_ID,
    access: "read",
    name: "assets",
    tools: [
      {
        name: "resource.table.assets_5e6f7a8b.search_rows",
        operation: "search_rows",
        access: "read",
        action: "core.table.search_rows",
        requires_approval: false,
        rule_names: ["resource.table.assets_5e6f7a8b.search_rows"],
      },
    ],
    skill_id: "skill-1",
    skill_name: "asset-skill",
  },
]

function renderPanel(
  toolApprovals: ToolApprovalRule[],
  onToolApprovalsChange = jest.fn(),
  skillBindings: AgentPresetSkillResourceBindingRead[] = FROM_SKILL
) {
  render(
    <AgentPresetResourcesPanel
      workspaceId="ws"
      value={[
        {
          kind: "table",
          resourceId: TABLE_ID,
          access: "write",
          name: "alerts",
        },
      ]}
      onChange={jest.fn()}
      isSaving={false}
      savedBindings={SAVED}
      skillBindings={skillBindings}
      toolApprovals={toolApprovals}
      onToolApprovalsChange={onToolApprovalsChange}
    />
  )
  return onToolApprovalsChange
}

function approval(name: string) {
  return screen.getByRole("button", { name: `Require approval for ${name}` })
}

describe("AgentPresetResourcesPanel approvals", () => {
  it("reflects own rule, then action rule, then registry default", () => {
    renderPanel([
      { tool: "core.table.search_rows", allow: true },
      { tool: TOOLS[2].name, allow: false },
    ])
    fireEvent.click(
      screen.getByRole("button", { name: "Show tools for alerts" })
    )

    // Action rule.
    expect(approval(TOOLS[0].name)).toHaveAttribute("aria-pressed", "true")
    // No rule: registry default.
    expect(approval(TOOLS[1].name)).toHaveAttribute("aria-pressed", "false")
    // Own rule beats the registry default.
    expect(approval(TOOLS[2].name)).toHaveAttribute("aria-pressed", "false")
  })

  it("writes the exact resource tool name", () => {
    const onChange = renderPanel([
      { tool: "core.table.search_rows", allow: true },
    ])
    fireEvent.click(
      screen.getByRole("button", { name: "Show tools for alerts" })
    )
    fireEvent.click(approval(TOOLS[3].name))

    expect(onChange).toHaveBeenCalledWith([
      { tool: "core.table.search_rows", allow: true },
      { tool: TOOLS[3].name, allow: true },
    ])
  })

  it("keeps a rule saved under the table's old name", () => {
    const onChange = renderPanel([{ tool: OLD_UPDATE, allow: true }])
    fireEvent.click(
      screen.getByRole("button", { name: "Show tools for alerts" })
    )

    expect(approval(TOOLS[3].name)).toHaveAttribute("aria-pressed", "true")
    // A same-hash rule for another operation does not leak.
    expect(approval(TOOLS[0].name)).toHaveAttribute("aria-pressed", "false")

    fireEvent.click(approval(TOOLS[3].name))
    expect(onChange).toHaveBeenCalledWith([
      { tool: TOOLS[3].name, allow: false },
    ])
  })

  it("drops a removed table's rules, under any name", () => {
    const onChange = renderPanel([
      { tool: "core.table.search_rows", allow: true },
      { tool: TOOLS[0].name, allow: true },
      { tool: OLD_INSERT, allow: false },
    ])
    fireEvent.click(screen.getByRole("button", { name: "Remove alerts" }))

    expect(onChange).toHaveBeenCalledWith([
      { tool: "core.table.search_rows", allow: true },
    ])
  })

  it("drops write tool rules when access drops to read", () => {
    const onChange = renderPanel([
      { tool: TOOLS[0].name, allow: true },
      { tool: TOOLS[2].name, allow: false },
    ])
    fireEvent.change(
      screen.getByRole("combobox", { name: "Access to alerts" }),
      {
        target: { value: "read" },
      }
    )

    expect(onChange).toHaveBeenCalledWith([
      { tool: TOOLS[0].name, allow: true },
    ])
  })

  it("lists skill resources read-only inside their kind group", () => {
    const onChange = renderPanel([])
    expect(screen.queryByText("From skills")).toBeNull()
    expect(
      screen.getByRole("heading", { name: "Tables 2" })
    ).toBeInTheDocument()
    expect(screen.getByText("via skill asset-skill · Read")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Remove assets" })).toBeNull()
    expect(
      screen.queryByRole("combobox", { name: "Access to assets" })
    ).toBeNull()

    fireEvent.click(
      screen.getByRole("button", { name: "Show tools for assets" })
    )
    fireEvent.click(approval("resource.table.assets_5e6f7a8b.search_rows"))
    expect(onChange).toHaveBeenCalledWith([
      { tool: "resource.table.assets_5e6f7a8b.search_rows", allow: true },
    ])
  })

  it("shows a resource bound directly and via a skill once, editable", () => {
    renderPanel([], jest.fn(), [
      {
        ...FROM_SKILL[0],
        resource_id: TABLE_ID,
        name: "alerts",
        tools: [TOOLS[0]],
      },
    ])
    expect(
      screen.getByRole("heading", { name: "Tables 1" })
    ).toBeInTheDocument()
    expect(screen.getAllByText("alerts")).toHaveLength(1)
    expect(screen.getByText("via skill asset-skill")).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Remove alerts" })
    ).toBeInTheDocument()
  })

  it("drops a detached skill's rules unless another source still generates them", () => {
    const assetsTool = FROM_SKILL[0].tools[0].name
    const alertsSearch = TOOLS[0].name
    const rules = [
      { tool: assetsTool, allow: true },
      { tool: alertsSearch, allow: true },
      { tool: "core.http_request", allow: true },
    ]
    const detached = [
      ...FROM_SKILL,
      { ...FROM_SKILL[0], resource_id: TABLE_ID, tools: [TOOLS[0]] },
    ]
    const bound = [
      {
        kind: "table" as const,
        resourceId: TABLE_ID,
        access: "read" as const,
        name: "alerts",
      },
    ]

    expect(dropDetachedSkillRules(rules, detached, [], bound, SAVED)).toEqual([
      { tool: alertsSearch, allow: true },
      { tool: "core.http_request", allow: true },
    ])
    expect(
      dropDetachedSkillRules(rules, detached, FROM_SKILL, [], SAVED)
    ).toEqual([
      { tool: assetsTool, allow: true },
      { tool: "core.http_request", allow: true },
    ])
  })
})
