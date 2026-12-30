import { render, screen, within } from "@testing-library/react"
import { EvalsView } from "@/components/evals/evals-view"
import {
  useCaseTriageEvalMetrics,
  useCaseTriageEvals,
} from "@/hooks/use-case-triage"

jest.mock("@/hooks/use-case-triage", () => ({
  useCaseTriageEvalMetrics: jest.fn(),
  useCaseTriageEvals: jest.fn(),
}))
jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceMembers: () => ({
    members: [
      {
        user_id: "user-1",
        first_name: "Test",
        last_name: "Analyst",
        email: "analyst@example.com",
      },
    ],
  }),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "ws-1",
}))

const mockMetrics = jest.mocked(useCaseTriageEvalMetrics)
const mockEvals = jest.mocked(useCaseTriageEvals)

const ROW = {
  case_id: "11111111-1111-4111-8111-111111111111",
  case_short_id: "CASE-0001",
  case_summary: "Suspicious sign-in",
  severity: "high",
  case_status: "closed",
  engine_verdict: "false_positive",
  confidence_bps: 9480,
  final_verdict: "true_positive",
  overridden: true,
  overridden_by: "user-1",
  overridden_at: "2026-01-02T10:00:00Z",
  auto_closed: false,
  hypothesis_count: 3,
  observation_count: 5,
  completed_at: "2026-01-01T10:00:00Z",
}

beforeEach(() => {
  jest.clearAllMocks()
  mockMetrics.mockReturnValue({
    metrics: {
      triaged: 12,
      reviewed: 0,
      overridden: 0,
      accuracy_bps: null,
      precision_bps: null,
      recall_bps: null,
      override_rate_bps: 833,
      auto_close_rate_bps: 5000,
      mean_confidence_bps: 9012,
    },
  } as ReturnType<typeof useCaseTriageEvalMetrics>)
  mockEvals.mockReturnValue({
    evalsPage: { items: [ROW], next_cursor: null },
    evalsIsLoading: false,
    evalsIsFetching: false,
    evalsError: null,
  } as unknown as ReturnType<typeof useCaseTriageEvals>)
})

describe("EvalsView", () => {
  it("shows a dash for metrics that are null", () => {
    render(<EvalsView />)
    const metrics = within(screen.getByLabelText("Eval metrics"))
    expect(metrics.getByText("12")).toBeInTheDocument()
    expect(metrics.getAllByText("-")).toHaveLength(3)
    expect(metrics.getByText("8.3%")).toBeInTheDocument()
    expect(metrics.getByText("50%")).toBeInTheDocument()
    expect(metrics.getByText("90.1%")).toBeInTheDocument()
  })

  it("links each triaged case and highlights an override", () => {
    render(<EvalsView />)
    expect(screen.getByRole("link", { name: /CASE-0001/ })).toHaveAttribute(
      "href",
      `/workspaces/ws-1/cases/${ROW.case_id}?tab=hypotheses`
    )
    expect(screen.getByText("94.8%")).toBeInTheDocument()
    expect(screen.getByText("False positive")).toBeInTheDocument()
    expect(screen.getByText("True positive")).toBeInTheDocument()
    expect(screen.getByText("Yes, by Test Analyst")).toBeInTheDocument()
  })

  it("shows an empty state without triaged cases", () => {
    mockEvals.mockReturnValue({
      evalsPage: { items: [], next_cursor: null },
      evalsIsLoading: false,
      evalsIsFetching: false,
      evalsError: null,
    } as unknown as ReturnType<typeof useCaseTriageEvals>)
    render(<EvalsView />)
    expect(screen.getByText("No triaged cases yet")).toBeInTheDocument()
  })
})
