import { fireEvent, render, screen } from "@testing-library/react"
import type { UIMessage } from "ai"
import type { ReactNode } from "react"
import { AgentTurn, groupThread } from "@/components/chat/agent-turn"
import {
  type ChatVerbosity,
  ChatVerbosityContext,
} from "@/hooks/use-chat-verbosity"
import { transformMessages } from "@/lib/chat"

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => true,
}))

jest.mock("@/components/ai-elements/code-block", () => ({
  CodeBlock: ({ code }: { code: string }) => <pre>{code}</pre>,
  CodeBlockCopyButton: () => null,
}))

jest.mock("@/components/ai-elements/response", () => ({
  Response: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
}))

jest.mock("@/components/icons", () => ({
  getIcon: () => <span data-testid="tool-icon" />,
}))

const ANSWER = "The workspace has no tables."

function at(seconds: number) {
  return {
    created_at: new Date(Date.UTC(2026, 0, 1, 0, 0, seconds)).toISOString(),
  }
}

const PROMPT: UIMessage = {
  id: "prompt",
  role: "user",
  metadata: at(0),
  parts: [{ type: "text", text: "List the tables" }],
}
const THOUGHT: UIMessage = {
  id: "thought",
  role: "assistant",
  metadata: at(3),
  parts: [{ type: "reasoning", text: "Use the tables tool.", state: "done" }],
}
const TOOL_CALL: UIMessage = {
  id: "tool",
  role: "assistant",
  metadata: at(5),
  parts: [
    {
      type: "dynamic-tool",
      toolName: "core__table__list_tables",
      toolCallId: "call-1",
      state: "output-available",
      input: {},
      output: [],
    },
  ],
}
const ANSWER_MESSAGE: UIMessage = {
  id: "answer",
  role: "assistant",
  metadata: at(16),
  parts: [{ type: "text", text: ANSWER }],
}

function renderTurn(
  thread: UIMessage[],
  {
    verbosity = "default",
    isLive = false,
  }: { verbosity?: ChatVerbosity; isLive?: boolean } = {}
) {
  const [, turn] = groupThread(thread)
  if (turn?.kind !== "turn") {
    throw new Error("Expected an agent turn after the prompt")
  }
  render(
    <ChatVerbosityContext.Provider value={verbosity}>
      <AgentTurn
        messages={turn.messages}
        startedAt={turn.startedAt}
        isLive={isLive}
        status={isLive ? "streaming" : "ready"}
        lastMessageId={thread.at(-1)?.id}
      />
    </ChatVerbosityContext.Provider>
  )
}

describe("AgentTurn", () => {
  it("folds a finished turn's steps into one worked line", () => {
    renderTurn([PROMPT, THOUGHT, TOOL_CALL, ANSWER_MESSAGE])

    expect(screen.getByText("Worked for 16s")).toBeInTheDocument()
    expect(screen.getByText(ANSWER)).toBeInTheDocument()
    expect(
      screen.queryByText("Ran core.table.list_tables")
    ).not.toBeInTheDocument()

    fireEvent.click(screen.getByText("Worked for 16s"))

    expect(screen.getByText("Ran core.table.list_tables")).toBeInTheDocument()
    expect(screen.getByText("Thought for 3 seconds")).toBeInTheDocument()
  })

  it("keeps a turn watched live open until the next prompt", () => {
    const thread = [PROMPT, THOUGHT, TOOL_CALL, ANSWER_MESSAGE]
    const [, turn] = groupThread(thread)
    if (turn?.kind !== "turn") {
      throw new Error("Expected an agent turn after the prompt")
    }
    const renderAt = (isLive: boolean, isSuperseded: boolean) => (
      <ChatVerbosityContext.Provider value="default">
        <AgentTurn
          messages={turn.messages}
          startedAt={turn.startedAt}
          isLive={isLive}
          isSuperseded={isSuperseded}
          status={isLive ? "streaming" : "ready"}
          lastMessageId={thread.at(-1)?.id}
        />
      </ChatVerbosityContext.Provider>
    )
    const { rerender } = render(renderAt(true, false))
    rerender(renderAt(false, false))

    expect(screen.getByText("Worked for 16s")).toBeInTheDocument()
    expect(screen.getByText("Ran core.table.list_tables")).toBeInTheDocument()

    rerender(renderAt(false, true))

    expect(
      screen.queryByText("Ran core.table.list_tables")
    ).not.toBeInTheDocument()
  })

  it("times a turn that ends with an untimed marker", () => {
    const cancelled: UIMessage = {
      id: "cancelled",
      role: "assistant",
      parts: [{ type: "data-cancelled", data: {} }],
    }
    renderTurn([PROMPT, THOUGHT, TOOL_CALL, ANSWER_MESSAGE, cancelled])

    expect(screen.getByText("Worked for 16s")).toBeInTheDocument()
  })

  it("times a thought from the tool result before it", () => {
    const slowTool: UIMessage = {
      ...TOOL_CALL,
      parts: [
        {
          type: "dynamic-tool",
          toolName: "core__table__list_tables",
          toolCallId: "call-1",
          state: "output-available",
          input: {},
          output: [],
          callProviderMetadata: {
            tracecat: { completed_at: at(35).created_at },
          },
        },
      ],
    }
    const nextThought: UIMessage = {
      id: "thought-2",
      role: "assistant",
      metadata: at(36),
      parts: [{ type: "reasoning", text: "No tables yet.", state: "done" }],
    }
    const answer: UIMessage = { ...ANSWER_MESSAGE, metadata: at(38) }
    renderTurn([PROMPT, THOUGHT, slowTool, nextThought, answer])

    fireEvent.click(screen.getByText("Worked for 38s"))

    expect(screen.getByText("Thought for 1 second")).toBeInTheDocument()
  })

  it("ends a turn at its tool's result when nothing timed follows", () => {
    const slowTool: UIMessage = {
      ...TOOL_CALL,
      parts: [
        {
          type: "dynamic-tool",
          toolName: "core__table__list_tables",
          toolCallId: "call-1",
          state: "output-available",
          input: {},
          output: [],
          callProviderMetadata: {
            tracecat: { completed_at: at(35).created_at },
          },
        },
      ],
    }
    const cancelled: UIMessage = {
      id: "cancelled",
      role: "assistant",
      parts: [{ type: "data-cancelled", data: {} }],
    }
    renderTurn([PROMPT, THOUGHT, slowTool, cancelled])

    expect(screen.getByText("Worked for 35s")).toBeInTheDocument()
  })

  it("keeps an approval continuation in the turn it answers", () => {
    const opened: UIMessage = {
      id: "opened",
      role: "assistant",
      parts: [
        {
          type: "dynamic-tool",
          toolName: "core__table__list_tables",
          toolCallId: "call-1",
          state: "input-available",
          input: {},
        },
        {
          type: "data-approval-request",
          data: [
            { tool_call_id: "call-1", tool_name: "core.table.list_tables" },
          ],
        },
      ],
    }
    const submitted: UIMessage = {
      id: "submitted",
      role: "user",
      parts: [
        {
          type: "data-continue",
          data: { kind: "continue", source: "chat", decisions: [] },
        },
      ],
    }
    const continued: UIMessage = {
      id: "continued",
      role: "assistant",
      parts: [
        {
          type: "dynamic-tool",
          toolName: "core__table__list_tables",
          toolCallId: "call-1",
          state: "output-available",
          input: {},
          output: [],
        },
        { type: "text", text: ANSWER },
      ],
    }
    const blocks = groupThread(
      transformMessages([PROMPT, opened, submitted, continued])
    )

    expect(blocks.map(({ kind }) => kind)).toEqual(["prompt", "turn"])
  })

  it("shows a turn that only thought as its thought", () => {
    renderTurn([PROMPT, THOUGHT, ANSWER_MESSAGE])

    expect(screen.queryByText(/^Worked/)).not.toBeInTheDocument()
    expect(screen.getByText("Thought for 3 seconds")).toBeInTheDocument()
  })

  it("draws every step while the turn streams", () => {
    renderTurn([PROMPT, THOUGHT, TOOL_CALL], { isLive: true })

    expect(screen.queryByText(/^Worked/)).not.toBeInTheDocument()
    expect(screen.getByText("Ran core.table.list_tables")).toBeInTheDocument()
  })

  it("keeps the whole transcript inline at verbose", () => {
    renderTurn([PROMPT, THOUGHT, TOOL_CALL, ANSWER_MESSAGE], {
      verbosity: "verbose",
    })

    expect(screen.queryByText(/^Worked/)).not.toBeInTheDocument()
    expect(screen.getByText("Ran core.table.list_tables")).toBeInTheDocument()
    expect(screen.getByText("Use the tables tool.")).toBeInTheDocument()
    expect(screen.getByText(ANSWER)).toBeInTheDocument()
  })

  it("keeps a turn with an approval card unfolded", () => {
    const approval: UIMessage = {
      id: "approval",
      role: "assistant",
      metadata: at(6),
      parts: [
        {
          type: "data-approval-request",
          data: [
            { tool_call_id: "call-1", tool_name: "core.table.list_tables" },
          ],
        },
      ],
    }
    renderTurn([PROMPT, THOUGHT, TOOL_CALL, approval, TOOL_CALL])

    expect(screen.queryByText(/^Worked/)).not.toBeInTheDocument()
  })

  it("ends the thinking line when the thought finishes mid-turn", () => {
    // A live turn streams the thought and the next tool call as one message.
    function thought(state: "streaming" | "done"): UIMessage {
      return {
        id: "live",
        role: "assistant",
        parts: [
          { type: "reasoning", text: "Use the tables tool.", state },
          ...TOOL_CALL.parts,
        ],
      }
    }
    function tree(message: UIMessage) {
      return (
        <ChatVerbosityContext.Provider value="default">
          <AgentTurn
            messages={[message]}
            startedAt={null}
            isLive
            status="streaming"
            lastMessageId={message.id}
          />
        </ChatVerbosityContext.Provider>
      )
    }
    const { rerender } = render(tree(thought("streaming")))
    expect(screen.getByText("Thinking...")).toBeInTheDocument()

    rerender(tree(thought("done")))
    expect(screen.queryByText("Thinking...")).not.toBeInTheDocument()
    expect(screen.getByText(/^Thought/)).toBeInTheDocument()
  })

  it("says worked without a time when history has none", () => {
    const strip = ({ metadata: _, ...message }: UIMessage): UIMessage => message
    renderTurn([PROMPT, THOUGHT, TOOL_CALL, ANSWER_MESSAGE].map(strip))

    expect(screen.getByText("Worked")).toBeInTheDocument()
  })

  it("names the sender of a message that joined the turn", () => {
    const joined: UIMessage = {
      id: "live",
      role: "assistant",
      parts: [
        {
          type: "data-user-message",
          data: {
            id: "steer-1",
            text: "check db-2",
            author: {
              id: "user-1",
              email: "alice@example.com",
              first_name: "Alice",
            },
          },
        },
      ],
    }
    render(
      <AgentTurn
        messages={[joined]}
        startedAt={null}
        isLive
        status="streaming"
        showAuthor
        currentUserId="user-2"
      />
    )

    expect(screen.getByRole("img", { name: "Alice" })).toBeInTheDocument()
  })

  it("folds repeated calls to one tool into a single line", () => {
    function call(id: string, toolName: string): UIMessage {
      return {
        id,
        role: "assistant",
        metadata: at(5),
        parts: [
          {
            type: "dynamic-tool",
            toolName,
            toolCallId: id,
            state: "output-available",
            input: {},
            output: [],
          },
        ],
      }
    }
    renderTurn(
      [
        PROMPT,
        call("call-a", "tools__acme__call_api"),
        call("call-b", "tools__acme__call_api"),
        call("call-c", "tools__acme__call_api"),
        call("call-d", "core__table__list_tables"),
      ],
      { isLive: true }
    )

    expect(screen.getAllByTestId("tool-run")).toHaveLength(1)
    expect(screen.getByText("Ran tools.acme.call_api")).toBeInTheDocument()
    expect(screen.getByText("×3")).toBeInTheDocument()
    expect(screen.getByText("Ran core.table.list_tables")).toBeInTheDocument()

    fireEvent.click(screen.getByText("Ran tools.acme.call_api"))

    expect(screen.getAllByText("Ran tools.acme.call_api")).toHaveLength(4)
  })

  it("folds repeated calls across reasoning between them", () => {
    function call(id: string): UIMessage {
      return {
        id,
        role: "assistant",
        metadata: at(5),
        parts: [
          { type: "reasoning", text: `Thinking before ${id}` },
          {
            type: "dynamic-tool",
            toolName: "tools__acme__call_api",
            toolCallId: id,
            state: "output-available",
            input: {},
            output: [],
          },
        ],
      }
    }
    renderTurn([PROMPT, call("call-a"), call("call-b")], { isLive: true })

    expect(screen.getAllByTestId("tool-run")).toHaveLength(1)
    expect(screen.getByText("×2")).toBeInTheDocument()
  })

  it("keeps calls waiting on approval out of a run", () => {
    function call(
      id: string,
      state: "output-available" | "approval-requested"
    ): UIMessage {
      return {
        id,
        role: "assistant",
        metadata: at(5),
        parts: [
          state === "approval-requested"
            ? {
                type: "dynamic-tool",
                toolName: "tools__acme__call_api",
                toolCallId: id,
                state,
                input: {},
                approval: { id: `approval-${id}` },
              }
            : {
                type: "dynamic-tool",
                toolName: "tools__acme__call_api",
                toolCallId: id,
                state,
                input: {},
                output: [],
              },
        ],
      }
    }
    renderTurn(
      [
        PROMPT,
        call("call-a", "output-available"),
        call("call-b", "approval-requested"),
        call("call-c", "approval-requested"),
      ],
      { isLive: true }
    )

    expect(screen.queryByTestId("tool-run")).not.toBeInTheDocument()
  })
})
