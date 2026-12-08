import { fireEvent, render, screen, within } from "@testing-library/react"
import type { ReactNode } from "react"
import type { CaseEventRead, ResponseRunEventRead } from "@/client"
import { CaseFeed } from "@/components/cases/cases-feed"
import { useAllResponseActions } from "@/hooks/use-response-actions"
import { useCaseEvents } from "@/lib/hooks"

jest.mock("@/lib/hooks", () => ({ useCaseEvents: jest.fn() }))
jest.mock("@/hooks/use-response-actions", () => ({
  useAllResponseActions: jest.fn(),
}))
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

const dispatch = {
  type: "response_action_run",
  response_action_id: "response-action",
  execution_id: "wf_response/exec_never_started",
  actor: { actor_type: "system" },
  created_at: "2026-01-01T12:00:00Z",
} satisfies ResponseRunEventRead

function renderFeed(events: CaseEventRead[]) {
  jest.mocked(useAllResponseActions).mockReturnValue({
    responseActions: [
      {
        id: dispatch.response_action_id,
        title: "Quarantine device",
        ref: "quarantine_device",
        kind: "workflow",
        available: true,
        created_at: dispatch.created_at,
        updated_at: dispatch.created_at,
      },
    ],
    isLoading: false,
    error: null,
  })
  jest.mocked(useCaseEvents).mockReturnValue({
    caseEvents: { users: [], events },
    caseEventsIsLoading: false,
    caseEventsError: null,
  })
  render(<CaseFeed caseId="case" workspaceId="workspace" caseFields={[]} />)
}

it("shows no execution link for the dispatch or outcome of a run that never started", () => {
  const completedDispatch = {
    ...dispatch,
    execution_id: "wf_response/exec_started",
  }
  renderFeed([
    dispatch,
    { ...dispatch, outcome: "failed" },
    completedDispatch,
    { ...completedDispatch, run_id: "temporal-run", outcome: "failed" },
  ])
  for (const trigger of screen.getAllByRole("button", {
    name: /Quarantine device response run failed/,
  })) {
    fireEvent.click(trigger)
  }

  const links = screen.getAllByRole("link", { name: "response run" })
  expect(links).toHaveLength(2)
  for (const link of links) {
    expect(link).toHaveAttribute("href", "/runs/wf_response/exec_started")
  }
})

it.each([
  ["2026-01-01T12:00:00Z", "failure returned first at the same timestamp"],
  ["2026-01-01T11:59:59Z", "failure timestamp earlier than dispatch"],
])("shows the recorded failure at %s (%s)", (created_at) => {
  renderFeed([{ ...dispatch, created_at, outcome: "failed" }, dispatch])

  expect(
    screen.getByRole("button", {
      name: /Quarantine device response run failed/,
    })
  ).toHaveAttribute("aria-expanded", "false")
})

it("groups follow-ups at the latest event while keeping pre-checks and orphaned runs separate", () => {
  const postCheck = {
    ...dispatch,
    type: "response_action_post_check",
    execution_id: "post-check",
    source_execution_id: dispatch.execution_id,
    source_run_id: "source-run",
  } as const
  const revert = {
    ...postCheck,
    type: "response_action_revert",
    execution_id: "revert",
    attempt: 2,
  } as const
  renderFeed([
    { ...revert, outcome: "failed", created_at: "2026-01-02T14:00:00Z" },
    {
      type: "case_viewed",
      actor: dispatch.actor,
      created_at: "2026-01-02T13:00:00Z",
    },
    { ...revert, created_at: "2026-01-02T12:00:00Z" },
    { ...postCheck, outcome: "succeeded" },
    dispatch,
    { ...dispatch, outcome: "succeeded" },
    postCheck,
    {
      ...postCheck,
      execution_id: "orphaned-check",
      source_execution_id: "not-loaded",
    },
    {
      ...dispatch,
      type: "response_action_pre_check",
      execution_id: "pre-check",
    },
  ])

  const group = screen.getByRole("button", {
    name: /Quarantine device response run revert run · failed/,
  })
  expect(group).toHaveAttribute("aria-expanded", "false")
  expect(
    screen.queryByRole("link", { name: "revert run" })
  ).not.toBeInTheDocument()
  expect(
    screen.getAllByRole("button", { name: /Quarantine device/ })
  ).toHaveLength(3)
  expect(
    screen.getByRole("button", {
      name: /Quarantine device pre-response check dispatched/,
    })
  ).toBeInTheDocument()
  expect(
    screen.getByRole("button", {
      name: /Quarantine device post-response check dispatched/,
    })
  ).toBeInTheDocument()
  const viewed = screen.getByText(/viewed the case/)
  expect(
    viewed.compareDocumentPosition(group) & Node.DOCUMENT_POSITION_FOLLOWING
  ).toBeTruthy()

  fireEvent.click(group)
  const details = within(
    document.getElementById(group.getAttribute("aria-controls") ?? "")!
  )
  expect(details.getAllByRole("link", { name: "response run" })).toHaveLength(2)
  expect(
    details.getAllByRole("link", { name: "post-response check" })
  ).toHaveLength(2)
  expect(details.getAllByRole("link", { name: "revert run" })).toHaveLength(2)
  expect(details.getAllByText(/attempt 2/)).toHaveLength(2)
})
