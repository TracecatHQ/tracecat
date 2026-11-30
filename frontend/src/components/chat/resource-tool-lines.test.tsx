import { fireEvent, render, screen } from "@testing-library/react"
import type { UIMessage } from "ai"
import type { ReactNode } from "react"
import {
  ApprovalComposerContext,
  ApprovalRequestPart,
} from "@/components/chat/approval-request-part"
import { MessageParts } from "@/components/chat/message-part"
import type { ApprovalCard, ResourceToolLabel } from "@/lib/chat"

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

const LONG_TABLE = "security_alerts_triage_for_q4_2026"
const TABLE_SEARCH =
  "resource.table.security_alerts_triage_for_q_1a2b3c4d.search_rows"
const TABLE_INSERT =
  "resource.table.security_alerts_triage_for_q_1a2b3c4d.insert_row"
const CASE_GET = "resource.case.case_0042_5e6f7a8b.get"
const CASE_UPDATE = "resource.case.case_0042_5e6f7a8b.update"
const CASE_COMMENT = "resource.case.case_0042_5e6f7a8b.add_comment"

function label(
  kind: string,
  operation: string,
  displayName: string
): ResourceToolLabel {
  return { kind, operation, display_name: displayName }
}

type ToolCall = {
  name: string
  state: "input-available" | "output-available"
  input: Record<string, unknown>
  resource?: ResourceToolLabel
}

function renderTools(calls: ToolCall[]) {
  const message: UIMessage = {
    id: "a1",
    role: "assistant",
    parts: calls.map(({ name, state, input, resource }, i) => ({
      type: `tool-${name}` as const,
      toolCallId: `call-${i}`,
      state,
      input,
      output: state === "output-available" ? [] : undefined,
      ...(resource
        ? { callProviderMetadata: { tracecat: { resource } } }
        : undefined),
    })) as UIMessage["parts"],
  }
  render(<MessageParts message={message} status="ready" isLastMessage />)
}

function renderWaitingApproval(approval: ApprovalCard) {
  render(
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
  )
}

describe("resource tool lines", () => {
  it("names a table by its label, with the table icon", () => {
    renderTools([
      {
        name: TABLE_SEARCH,
        state: "output-available",
        input: { search_term: "ssh" },
        resource: label("table", "search_rows", LONG_TABLE),
      },
      {
        name: TABLE_INSERT,
        state: "input-available",
        input: { row_data: { title: "x" } },
        resource: label("table", "insert_row", LONG_TABLE),
      },
    ])

    expect(
      screen.getByText(`Searched ${LONG_TABLE} for “ssh”`)
    ).toBeInTheDocument()
    expect(
      screen.getByText(`Adding a row to ${LONG_TABLE}`)
    ).toBeInTheDocument()
    expect(screen.getAllByTestId("icon-core.table")).toHaveLength(1)
  })

  it("names a case by its number, with the case icon", () => {
    renderTools([
      {
        name: CASE_GET,
        state: "output-available",
        input: {},
        resource: label("case", "get", "CASE-0042"),
      },
      {
        name: CASE_UPDATE,
        state: "input-available",
        input: { status: "closed", severity: "high", append: false },
        resource: label("case", "update", "CASE-0042"),
      },
    ])

    expect(screen.getByText("Read CASE-0042")).toBeInTheDocument()
    expect(
      screen.getByText("Updating CASE-0042: status, severity")
    ).toBeInTheDocument()
    expect(screen.getAllByTestId("icon-core.cases")).toHaveLength(1)
  })

  it("asks approval to act on a table by its label", () => {
    renderWaitingApproval({
      tool_call_id: "approval-1",
      tool_name: TABLE_SEARCH,
      args: {},
      resource: label("table", "search_rows", LONG_TABLE),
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
      resource: label("case", "add_comment", "CASE-0042"),
    })

    expect(
      screen.getByText("Waiting for approval to comment on CASE-0042")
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

  it("leaves generic actions and unknown operations as they were", () => {
    renderTools([
      { name: "core.cases.get_case", state: "output-available", input: {} },
      {
        name: "resource.table.alerts_q4_1a2b3c4d.drop_table",
        state: "output-available",
        input: {},
      },
    ])

    expect(screen.getByText("Ran core.cases.get_case")).toBeInTheDocument()
    expect(
      screen.getByText("Ran resource.table.alerts_q4_1a2b3c4d.drop_table")
    ).toBeInTheDocument()
  })
})
