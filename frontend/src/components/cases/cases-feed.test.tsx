import { render, screen } from "@testing-library/react"
import type { ReactNode } from "react"
import type { ResponseRunEventRead } from "@/client"
import { CaseFeed } from "@/components/cases/cases-feed"
import { useCaseEvents } from "@/lib/hooks"

jest.mock("@/lib/hooks", () => ({ useCaseEvents: jest.fn() }))
jest.mock("@/components/audit/change-actor", () => ({
  ...jest.requireActual("@/components/audit/change-actor"),
  WorkflowLink: ({
    wfExecId,
    children,
  }: {
    wfExecId: string | null
    children: ReactNode
  }) => (wfExecId ? <a href={`/runs/${wfExecId}`}>{children}</a> : children),
}))

it("shows no execution link for the dispatch or outcome of a run that never started", () => {
  const dispatch: ResponseRunEventRead = {
    type: "response_action_run",
    response_action_id: "response-action",
    execution_id: "wf_response/exec_never_started",
    actor: { actor_type: "system" },
    created_at: "2026-01-01T12:00:00Z",
  }
  const completedDispatch = {
    ...dispatch,
    execution_id: "wf_response/exec_started",
  }
  jest.mocked(useCaseEvents).mockReturnValue({
    caseEvents: {
      users: [],
      events: [
        dispatch,
        { ...dispatch, outcome: "failed" },
        completedDispatch,
        { ...completedDispatch, run_id: "temporal-run", outcome: "failed" },
      ],
    },
    caseEventsIsLoading: false,
    caseEventsError: null,
  } as ReturnType<typeof useCaseEvents>)

  render(<CaseFeed caseId="case" workspaceId="workspace" caseFields={[]} />)

  const links = screen.getAllByRole("link", { name: "response run" })
  expect(links).toHaveLength(2)
  for (const link of links) {
    expect(link).toHaveAttribute("href", "/runs/wf_response/exec_started")
  }
})
