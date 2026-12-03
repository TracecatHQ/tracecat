import { fireEvent, render, screen } from "@testing-library/react"
import type { CaseEventRead, ChangeSetRead, UserRead } from "@/client"
import {
  CaseEventActorSource,
  getCaseEventPerson,
} from "@/components/cases/case-event-actor-source"
import { SYSTEM_USER, User } from "@/lib/auth"

const mockOpenChatSession = jest.fn()
let mockGrantedScopes = new Set(["agent:read", "workflow:read"])

jest.mock("@/hooks/use-case-chat-session", () => ({
  useCaseChatSession: () => ({ openChatSession: mockOpenChatSession }),
}))
jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => mockGrantedScopes.has(scope),
}))
jest.mock("@/lib/hooks", () => ({
  useAppInfo: () => ({ appInfo: { public_app_url: "https://app.test" } }),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

const ALICE_ID = "11111111-1111-1111-1111-111111111111"
const ALICE_READ: UserRead = {
  id: ALICE_ID,
  email: "alice@example.com",
  role: "basic",
  first_name: "Alice",
  last_name: "Analyst",
  settings: {},
}
const USERS: Record<string, User> = { [ALICE_ID]: new User(ALICE_READ) }

function makeEvent(
  actor: ChangeSetRead,
  extra: { user_id?: string; wf_exec_id?: string } = {}
) {
  return {
    type: "priority_changed",
    old: "medium",
    new: "high",
    created_at: "2026-12-02T00:00:00Z",
    user_id: extra.user_id ?? null,
    wf_exec_id: extra.wf_exec_id ?? null,
    actor,
  } as CaseEventRead
}

beforeEach(() => {
  mockOpenChatSession.mockReset()
  mockGrantedScopes = new Set(["agent:read", "workflow:read"])
})

describe("getCaseEventPerson", () => {
  it("names the person an agent acted on behalf of", () => {
    const event = makeEvent({
      actor_type: "agent",
      on_behalf_of_user_id: ALICE_ID,
      agent_session_id: "session-1",
    })
    expect(getCaseEventPerson(event, USERS).id).toBe(ALICE_ID)
  })

  it("names Tracecat when no person stood behind the change", () => {
    // A scheduled run keeps its creator's user_id but has no on-behalf-of user.
    const event = makeEvent({ actor_type: "workflow" }, { user_id: ALICE_ID })
    expect(getCaseEventPerson(event, USERS)).toBe(SYSTEM_USER)
  })
})

describe("CaseEventActorSource", () => {
  it("opens the agent session when allowed", () => {
    render(
      <CaseEventActorSource
        event={makeEvent({
          actor_type: "agent",
          agent_session_id: "session-1",
        })}
      />
    )
    fireEvent.click(screen.getByRole("button", { name: /via agent/ }))
    expect(mockOpenChatSession).toHaveBeenCalledWith("session-1")
  })

  it("shows a plain label to viewers who cannot read agent sessions", () => {
    mockGrantedScopes = new Set(["workflow:read"])
    render(
      <CaseEventActorSource
        event={makeEvent({
          actor_type: "agent",
          agent_session_id: "session-1",
        })}
      />
    )
    expect(screen.getByText("via agent")).toBeInTheDocument()
    expect(screen.queryByRole("button")).not.toBeInTheDocument()
  })

  it("links a workflow to its execution", () => {
    render(
      <CaseEventActorSource
        event={makeEvent({
          actor_type: "workflow",
          wf_exec_id: "wf_abc/exec_def",
        })}
      />
    )
    const link = screen.getByRole("link", { name: "via workflow" })
    expect(link.getAttribute("href")).toContain("wf_abc")
    expect(link.getAttribute("href")).toContain("exec_def")
  })

  it("shows a plain workflow label to viewers who cannot read runs", () => {
    mockGrantedScopes = new Set(["agent:read"])
    render(
      <CaseEventActorSource
        event={makeEvent({
          actor_type: "workflow",
          wf_exec_id: "wf_abc/exec_def",
        })}
      />
    )
    expect(screen.getByText("via workflow")).toBeInTheDocument()
    expect(screen.queryByRole("link")).not.toBeInTheDocument()
  })

  it("shows a plain label when the run is not a full execution ID", () => {
    render(
      <CaseEventActorSource
        event={makeEvent({ actor_type: "workflow", wf_exec_id: "run-uuid" })}
      />
    )
    expect(screen.getByText("via workflow")).toBeInTheDocument()
    expect(screen.queryByRole("link")).not.toBeInTheDocument()
  })

  it.each([
    [{ actor_type: "external_agent" }, "via MCP client"],
    [{ actor_type: "service_account" }, "via API key"],
  ] as const)("labels %o as %s", (actor, label) => {
    render(<CaseEventActorSource event={makeEvent(actor)} />)
    expect(screen.getByText(label)).toBeInTheDocument()
  })

  it("shows nothing for a person's own change", () => {
    const { container } = render(
      <CaseEventActorSource
        event={makeEvent({
          actor_type: "user",
          on_behalf_of_user_id: ALICE_ID,
        })}
      />
    )
    expect(container).toBeEmptyDOMElement()
  })
})
