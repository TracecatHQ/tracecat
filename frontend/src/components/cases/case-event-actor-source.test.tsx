import { render, screen } from "@testing-library/react"
import type { CaseEventRead, UserRead } from "@/client"
import {
  CaseEventActorSource,
  getCaseEventPerson,
} from "@/components/cases/case-event-actor-source"
import { SYSTEM_USER, User } from "@/lib/auth"

jest.mock("@/hooks/use-case-chat-session", () => ({
  useCaseChatSession: () => ({ openChatSession: jest.fn() }),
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

function makeEvent(actor: CaseEventRead["actor"], userId?: string) {
  return {
    type: "priority_changed",
    old: "medium",
    new: "high",
    created_at: "2026-12-02T00:00:00Z",
    user_id: userId ?? null,
    actor,
  } as CaseEventRead
}

describe("getCaseEventPerson", () => {
  it("names the person an agent acted on behalf of", () => {
    const event = makeEvent(
      {
        actor_type: "agent",
        on_behalf_of_user_id: ALICE_ID,
        agent_session_id: "session-1",
      },
      ALICE_ID
    )
    expect(getCaseEventPerson(event, USERS).id).toBe(ALICE_ID)
  })

  it("names Tracecat when no person stood behind the change", () => {
    // A scheduled run keeps its creator's user_id but has no on-behalf-of user.
    const event = makeEvent({ actor_type: "workflow" }, ALICE_ID)
    expect(getCaseEventPerson(event, USERS)).toBe(SYSTEM_USER)
  })

  it("falls back to user_id for events without an actor", () => {
    const event = makeEvent(undefined, ALICE_ID)
    expect(getCaseEventPerson(event, USERS).id).toBe(ALICE_ID)
  })
})

describe("CaseEventActorSource", () => {
  it.each([
    [{ actor_type: "agent", agent_session_id: "session-1" }, "via agent"],
    [{ actor_type: "workflow", wf_exec_id: "wf_abc/exec_def" }, "via workflow"],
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
