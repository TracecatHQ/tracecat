import { fireEvent, render, screen } from "@testing-library/react"
import type { UIMessage } from "ai"
import type { ReactNode } from "react"
import type { AgentPresetResourceToolRead } from "@/client"
import {
  ApprovalComposerContext,
  ApprovalRequestPart,
} from "@/components/chat/approval-request-part"
import { MessageParts } from "@/components/chat/message-part"
import {
  getResourceToolNames,
  type ResourceToolNames,
  ResourceToolNamesContext,
} from "@/components/chat/resource-tool-display"
import type { ApprovalCard } from "@/lib/chat"

jest.mock("@/hooks/use-agent-channel-bots", () => ({
  useChannelThreadChannel: jest.fn(),
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => true,
}))

jest.mock("@/components/editor/codemirror/code-editor", () => ({
  CodeEditor: () => null,
}))

jest.mock("@/components/ai-elements/code-block", () => ({
  CodeBlock: ({ code }: { code: string }) => <pre>{code}</pre>,
  CodeBlockCopyButton: () => null,
}))

jest.mock("@/components/ai-elements/response", () => ({
  Response: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
}))

jest.mock("@/components/icons", () => ({
  getIcon: (key: string) => <span data-testid={`icon-${key}`} />,
}))

jest.mock("@/hooks/use-subagent-stream", () => ({
  useSubagentTranscript: () => ({
    messages: [],
    isLive: false,
    isLoading: false,
    isError: false,
    isRecoveryPaused: false,
    retryRecovery: jest.fn(),
  }),
}))

const LONG_TABLE = "Security Alerts: Triage for Q4 2026"
const TABLE_SEARCH =
  "resource.table.security_alerts_triage_for_q_1a2b3c4d.search_rows"
const TABLE_INSERT =
  "resource.table.security_alerts_triage_for_q_1a2b3c4d.insert_row"
const CASE_GET = "resource.case.case_0042_5e6f7a8b.get"
const CASE_UPDATE = "resource.case.case_0042_5e6f7a8b.update"
const CASE_COMMENT = "resource.case.case_0042_5e6f7a8b.add_comment"

function tool(name: string): AgentPresetResourceToolRead {
  return {
    name,
    operation: "",
    access: "read",
    action: "",
    requires_approval: false,
    rule_names: [name],
  }
}

/** Names as the chat pane reads them from the preset. */
const PRESET_NAMES = getResourceToolNames({
  resource_bindings: [
    {
      kind: "table",
      resource_id: "t1",
      access: "write",
      name: LONG_TABLE,
      tools: [tool(TABLE_SEARCH), tool(TABLE_INSERT)],
    },
  ],
  skill_resource_bindings: [
    {
      kind: "case",
      resource_id: "c1",
      access: "write",
      name: "CASE-0042",
      tools: [tool(CASE_GET), tool(CASE_UPDATE), tool(CASE_COMMENT)],
      skill_id: "s1",
      skill_name: "triage",
    },
  ],
})

type ToolCall = {
  name: string
  state: "input-available" | "output-available"
  input: Record<string, unknown>
}

function renderTools(calls: ToolCall[], names?: ResourceToolNames) {
  const message: UIMessage = {
    id: "a1",
    role: "assistant",
    parts: calls.map(({ name, state, input }, i) => ({
      type: `tool-${name}` as const,
      toolCallId: `call-${i}`,
      state,
      input,
      output: state === "output-available" ? [] : undefined,
    })) as UIMessage["parts"],
  }
  const parts = <MessageParts message={message} status="ready" isLastMessage />
  render(
    names ? (
      <ResourceToolNamesContext.Provider value={names}>
        {parts}
      </ResourceToolNamesContext.Provider>
    ) : (
      parts
    )
  )
}

function renderWaitingApproval(approval: ApprovalCard) {
  render(
    <ResourceToolNamesContext.Provider value={PRESET_NAMES}>
      <ApprovalComposerContext.Provider
        value={{
          composerIds: new Set([approval.tool_call_id]),
          sentIds: new Set(),
          deniedIds: new Set(),
        }}
      >
        <ApprovalRequestPart
          approvals={[approval]}
          onSubmit={jest.fn().mockResolvedValue([])}
        />
      </ApprovalComposerContext.Provider>
    </ResourceToolNamesContext.Provider>
  )
}

describe("resource tool lines", () => {
  it("names a table by its preset name, with the table icon", () => {
    renderTools(
      [
        {
          name: TABLE_SEARCH,
          state: "output-available",
          input: { search_term: "ssh" },
        },
        {
          name: TABLE_INSERT,
          state: "input-available",
          input: { row_data: { title: "x" } },
        },
      ],
      PRESET_NAMES
    )

    expect(
      screen.getByText(`Searched ${LONG_TABLE} for “ssh”`)
    ).toBeInTheDocument()
    expect(
      screen.getByText(`Adding a row to ${LONG_TABLE}`)
    ).toBeInTheDocument()
    expect(screen.getAllByTestId("icon-core.table")).toHaveLength(1)
  })

  it("names a case by its number, with the case icon", () => {
    renderTools(
      [
        {
          name: CASE_GET,
          state: "output-available",
          input: {},
        },
        {
          name: CASE_UPDATE,
          state: "input-available",
          input: { status: "closed", severity: "high", append: false },
        },
      ],
      PRESET_NAMES
    )

    expect(screen.getByText("Read CASE-0042")).toBeInTheDocument()
    expect(
      screen.getByText("Updating CASE-0042: status, severity")
    ).toBeInTheDocument()
    expect(screen.getAllByTestId("icon-core.cases")).toHaveLength(1)
  })

  it("asks approval to act on a table by its preset name", () => {
    renderWaitingApproval({
      tool_call_id: "approval-1",
      tool_name: TABLE_SEARCH,
      args: {},
    })

    expect(
      screen.getByText(`Waiting for approval to search ${LONG_TABLE}`)
    ).toBeInTheDocument()
  })

  it("asks approval to act on a case by its number", () => {
    renderWaitingApproval({
      tool_call_id: "approval-2",
      tool_name: CASE_COMMENT,
      args: { content: "Escalating" },
    })

    expect(
      screen.getByText("Waiting for approval to comment on CASE-0042")
    ).toBeInTheDocument()
  })

  it("falls back to the slug without a preset name", () => {
    renderTools([{ name: TABLE_SEARCH, state: "output-available", input: {} }])

    expect(
      screen.getByText("Searched security_alerts_triage_for_q")
    ).toBeInTheDocument()
  })

  it("falls back to the names in the tool name, which stay visible once opened", () => {
    renderTools([
      {
        name: "resource.table.alerts_q4_1a2b3c4d.lookup_rows",
        state: "output-available",
        input: { column: "host", value: "web-1" },
      },
      {
        name: "resource.case.case_0042_5e6f7a8b.list_comments",
        state: "output-available",
        input: {},
      },
    ])

    fireEvent.click(screen.getByText("Looked up alerts_q4 where host = web-1"))
    expect(screen.getByText("Read comments on CASE-0042")).toBeInTheDocument()
    expect(
      screen.getByText("resource.table.alerts_q4_1a2b3c4d.lookup_rows")
    ).toBeInTheDocument()
  })

  it("leaves generic actions, malformed names and unknown operations as they were", () => {
    renderTools([
      { name: "core.cases.get_case", state: "output-available", input: {} },
      {
        name: "resource.table.alerts_q4.search_rows",
        state: "output-available",
        input: {},
      },
      {
        name: "resource.table.alerts_q4_1a2b3c4d.drop_table",
        state: "output-available",
        input: {},
      },
    ])

    expect(screen.getByText("Ran core.cases.get_case")).toBeInTheDocument()
    expect(
      screen.getByText("Ran resource.table.alerts_q4.search_rows")
    ).toBeInTheDocument()
    expect(
      screen.getByText("Ran resource.table.alerts_q4_1a2b3c4d.drop_table")
    ).toBeInTheDocument()
  })
})
