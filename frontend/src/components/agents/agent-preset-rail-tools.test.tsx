import { fireEvent, render, screen, within } from "@testing-library/react"
import type { ReactNode } from "react"
import { FormProvider, useForm, useWatch } from "react-hook-form"
import type {
  AgentPresetChannelToolGroup,
  RegistryActionReadMinimal,
} from "@/client"
import { channelGroupKey } from "@/components/agents/agent-preset-rail-channel-tools"
import {
  AgentPresetRailToolGroup,
  AgentPresetRailTools,
} from "@/components/agents/agent-preset-rail-tools"
import { TooltipProvider } from "@/components/ui/tooltip"
import type { PresetToolFields } from "@/lib/agent-preset-tools"

jest.mock("@/components/tools/tool-picker-dialog", () => ({
  ToolPickerDialog: () => null,
}))

const POST = "internal.slack.post_message"
const LIST = "internal.slack.list_channels"

const SLACK_TOOLS: AgentPresetChannelToolGroup = {
  provider: "slack",
  title: "Slack",
  label: "as @Tracecat",
  supersedes: ["tools.slack"],
  tools: [
    {
      name: LIST,
      title: "List channels",
      description: "List channels.",
      requires_approval: false,
    },
    {
      name: POST,
      title: "Post message",
      description: "Post a message.",
      requires_approval: false,
    },
  ],
}

function registryAction(action: string): RegistryActionReadMinimal {
  return {
    id: action,
    name: action.split(".").at(-1) ?? action,
    description: `${action} description`,
    namespace: action.split(".").slice(0, -1).join("."),
    type: "udf",
    origin: "tracecat",
    action,
  }
}

const REGISTRY = [
  registryAction("tools.slack.post_message"),
  registryAction("core.http_request"),
]

let approvals: PresetToolFields["toolApprovals"] = []

function Approvals() {
  approvals = useWatch({ name: "toolApprovals" })
  return null
}

function Form({
  children,
  toolApprovals = [],
}: {
  children: ReactNode
  toolApprovals?: PresetToolFields["toolApprovals"]
}) {
  const form = useForm({
    defaultValues: {
      actions: ["tools.slack.post_message", "core.http_request"],
      mcpIntegrations: [],
      namespaces: [],
      toolApprovals,
      toolTunnels: {},
    },
  })
  return (
    <TooltipProvider>
      <FormProvider {...form}>
        {children}
        <Approvals />
      </FormProvider>
    </TooltipProvider>
  )
}

function renderTools(
  channelTools: AgentPresetChannelToolGroup[],
  onOpenGroup = jest.fn(),
  toolApprovals: PresetToolFields["toolApprovals"] = [],
  skillActions?: string[],
  failedChannelPlugins?: string[],
  inactiveSkillActions?: Record<string, string>
) {
  render(
    <Form toolApprovals={toolApprovals}>
      <AgentPresetRailTools
        registryActions={REGISTRY}
        mcpIntegrations={[]}
        registryLoading={false}
        mcpLoading={false}
        toolsLoadError={false}
        isSaving={false}
        skillActions={skillActions}
        inactiveSkillActions={inactiveSkillActions}
        channelTools={channelTools}
        failedChannelPlugins={failedChannelPlugins}
        onOpenGroup={onOpenGroup}
      />
    </Form>
  )
  return onOpenGroup
}

describe("AgentPresetRailTools channel tools", () => {
  it("names a plugin whose channel tools failed to load", () => {
    renderTools([], undefined, [], undefined, ["channels"])

    expect(screen.getByText("From channels")).toBeInTheDocument()
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn't load channel tools from channels."
    )
  })

  it("hides From channels and keeps tools.slack usable when not connected", () => {
    renderTools([])

    expect(screen.queryByText("From channels")).toBeNull()
    expect(screen.queryByTestId("superseded-info")).toBeNull()
    expect(
      screen.getByRole("button", { name: /tools\.slack/ })
    ).not.toHaveAttribute("aria-describedby")
  })

  it("lists the connection's tools and greys the superseded group", () => {
    const onOpenGroup = renderTools([SLACK_TOOLS])

    expect(screen.getByText("From channels")).toBeInTheDocument()
    const group = screen.getByRole("button", { name: /as @Tracecat/ })
    expect(within(group).getByText("2 tools")).toBeInTheDocument()
    fireEvent.click(group)
    expect(onOpenGroup).toHaveBeenCalledWith(
      channelGroupKey("slack"),
      "Slack · as @Tracecat"
    )

    // The secret-based group stays selected, greyed, and says why.
    const superseded = screen.getByRole("button", { name: /tools\.slack/ })
    expect(superseded).toHaveAccessibleDescription(
      "Not used while this agent is connected to Slack. It uses From channels instead."
    )
    expect(within(superseded).getByText("1 of 1")).toBeInTheDocument()
    expect(
      within(superseded).getByTestId("superseded-info")
    ).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: /^Core core/ })
    ).not.toHaveAttribute("aria-describedby")
  })
})

describe("AgentPresetRailTools approval count", () => {
  const rules = [{ tool: "tools.slack.post_message", allow: true }]

  it("counts a superseded group's asks only while not connected", () => {
    renderTools([], jest.fn(), rules)
    expect(screen.getByText("1 needs approval")).toBeInTheDocument()
  })

  it("drops a superseded group's asks while connected", () => {
    renderTools([SLACK_TOOLS], jest.fn(), rules)
    expect(screen.queryByText(/needs? approval/)).toBeNull()
  })

  it("counts channel tools from their rule or requires_approval default", () => {
    const tools: AgentPresetChannelToolGroup = {
      ...SLACK_TOOLS,
      tools: SLACK_TOOLS.tools.map((tool) =>
        tool.name === LIST ? { ...tool, requires_approval: true } : tool
      ),
    }
    renderTools([tools], jest.fn(), [{ tool: POST, allow: true }])
    expect(screen.getByText("2 need approval")).toBeInTheDocument()
    const group = screen.getByRole("button", { name: /as @Tracecat/ })
    expect(within(group).getByTitle("2 need approval")).toBeInTheDocument()
  })
})

describe("AgentPresetRailTools channel tool defaults", () => {
  it("treats a requires_approval channel tool as Ask when toggled from the rail", () => {
    const tools: AgentPresetChannelToolGroup = {
      ...SLACK_TOOLS,
      tools: SLACK_TOOLS.tools.map((tool) =>
        tool.name === POST ? { ...tool, requires_approval: true } : tool
      ),
    }
    renderTools([tools], jest.fn(), [], [POST])

    const toggle = screen.getByRole("button", {
      name: `Require approval for ${POST}`,
    })
    expect(toggle).toHaveAttribute("aria-pressed", "true")
    // Ask -> Auto differs from the default, so an explicit rule is stored.
    fireEvent.click(toggle)
    expect(approvals).toEqual([{ tool: POST, allow: false }])
    fireEvent.click(toggle)
    expect(approvals).toEqual([])
  })
})

describe("AgentPresetRailToolGroup channel drill-in", () => {
  function renderGroup(toolApprovals: PresetToolFields["toolApprovals"] = []) {
    render(
      <Form toolApprovals={toolApprovals}>
        <AgentPresetRailToolGroup
          groupKey={channelGroupKey("slack")}
          registryActions={REGISTRY}
          mcpIntegrations={[]}
          registryLoading={false}
          mcpLoading={false}
          toolsLoadError={false}
          isSaving={false}
          channelTools={[SLACK_TOOLS]}
        />
      </Form>
    )
  }

  it("writes Ask and Auto choices to tool_approvals, with no add or remove", () => {
    renderGroup()

    expect(screen.queryByRole("button", { name: /Remove/ })).toBeNull()
    expect(screen.queryByRole("button", { name: "Add tools" })).toBeNull()
    expect(
      screen.getByText("Only in conversations started in Slack.")
    ).toBeInTheDocument()

    fireEvent.click(
      screen.getByRole("button", { name: `Require approval for ${POST}` })
    )
    expect(approvals).toEqual([{ tool: POST, allow: true }])

    fireEvent.click(screen.getByRole("button", { name: "Needs approval" }))
    expect(approvals).toEqual([
      { tool: POST, allow: true },
      { tool: LIST, allow: true },
    ])

    // Back to the plugin's default: no rule is stored.
    fireEvent.click(screen.getByRole("button", { name: "Auto" }))
    expect(approvals).toEqual([])
  })

  it("stores no rule when a choice matches requires_approval", () => {
    render(
      <Form>
        <AgentPresetRailToolGroup
          groupKey={channelGroupKey("slack")}
          registryActions={REGISTRY}
          mcpIntegrations={[]}
          registryLoading={false}
          mcpLoading={false}
          toolsLoadError={false}
          isSaving={false}
          channelTools={[
            {
              ...SLACK_TOOLS,
              tools: SLACK_TOOLS.tools.map((tool) => ({
                ...tool,
                requires_approval: true,
              })),
            },
          ]}
        />
      </Form>
    )

    const post = screen.getByRole("button", {
      name: `Require approval for ${POST}`,
    })
    expect(post).toHaveAttribute("aria-pressed", "true")
    fireEvent.click(post)
    expect(approvals).toEqual([{ tool: POST, allow: false }])
    fireEvent.click(screen.getByRole("button", { name: "Needs approval" }))
    expect(approvals).toEqual([])
  })

  it("shows a saved rule as Needs approval", () => {
    renderGroup([{ tool: LIST, allow: true }])

    const row = screen.getByText("List channels").closest("div") as HTMLElement
    expect(within(row).getByText("Needs approval")).toBeInTheDocument()
  })
})

describe("AgentPresetRailTools inactive builtin skill tools", () => {
  it("keeps inactive skill tools listed with a needs <vendor> tag while active tools stay unmarked", () => {
    renderTools(
      [],
      undefined,
      [],
      [
        "tools.okta.get_user",
        "tools.jira.create_issue",
        "tools.jira.get_issue",
      ],
      undefined,
      {
        "tools.jira.create_issue": "Jira",
        "tools.jira.get_issue": "Jira",
      }
    )

    const oktaRow = screen
      .getAllByText("tools.okta.get_user")[0]
      .closest("div") as HTMLElement
    expect(within(oktaRow).queryByText(/needs /i)).toBeNull()

    const jiraCreateRow = screen
      .getAllByText("tools.jira.create_issue")[0]
      .closest("div") as HTMLElement
    expect(within(jiraCreateRow).getByText("needs Jira")).toBeInTheDocument()

    const jiraGetRow = screen
      .getAllByText("tools.jira.get_issue")[0]
      .closest("div") as HTMLElement
    expect(within(jiraGetRow).getByText("needs Jira")).toBeInTheDocument()
  })
})
