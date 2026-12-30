import { render, screen, within } from "@testing-library/react"
import {
  dayPoints,
  evalRange,
  funnelStages,
  percentDelta,
  pointsDelta,
} from "@/components/evals/evals-charts"
import { EvalsView } from "@/components/evals/evals-view"
import {
  useCaseTriageEvalMetrics,
  useCaseTriageEvals,
  useCaseTriageFunnel,
} from "@/hooks/use-case-triage"

jest.mock("@/hooks/use-case-triage", () => ({
  useCaseTriageEvalMetrics: jest.fn(),
  useCaseTriageEvals: jest.fn(),
  useCaseTriageFunnel: jest.fn(),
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
const mockFunnel = jest.mocked(useCaseTriageFunnel)

const TOTALS = {
  triaged: 12,
  reviewed: 10,
  overridden: 1,
  agent_verdict: 9,
  agent_verdict_upheld: 8,
  agent_verdict_overridden: 1,
  no_agent_verdict: 3,
  accuracy_bps: 9640,
  precision_bps: 9480,
  recall_bps: 9000,
  override_rate_bps: 833,
  auto_close_rate_bps: 5000,
  mean_confidence_bps: 9012,
  agent_verdict_rate_bps: 7500,
  agent_verdict_override_rate_bps: 1111,
  median_time_to_verdict_seconds: 102,
}

const EMPTY_TOTALS = {
  ...TOTALS,
  triaged: 0,
  reviewed: 0,
  overridden: 0,
  agent_verdict: 0,
  agent_verdict_upheld: 0,
  agent_verdict_overridden: 0,
  no_agent_verdict: 0,
  accuracy_bps: null,
  precision_bps: null,
  recall_bps: null,
  override_rate_bps: null,
  auto_close_rate_bps: null,
  mean_confidence_bps: null,
  agent_verdict_rate_bps: null,
  agent_verdict_override_rate_bps: null,
  median_time_to_verdict_seconds: null,
}

function setMetrics(metrics: object) {
  mockMetrics.mockReturnValue({ metrics } as ReturnType<
    typeof useCaseTriageEvalMetrics
  >)
}

function setFunnel(funnel: object) {
  mockFunnel.mockReturnValue({ funnel } as ReturnType<
    typeof useCaseTriageFunnel
  >)
}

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
  time_to_verdict_seconds: 102,
}

beforeEach(() => {
  jest.clearAllMocks()
  setMetrics({
    ...TOTALS,
    previous: {
      ...TOTALS,
      accuracy_bps: 8810,
      precision_bps: 8400,
      median_time_to_verdict_seconds: 204,
    },
    series: [{ ...TOTALS, day: "2026-01-01" }],
  })
  setFunnel({
    cases: 20,
    triaged: 12,
    verdict_by_agent: 9,
    auto_closed: 6,
    verdict_upheld: 5,
  })
  mockEvals.mockReturnValue({
    evalsPage: { items: [ROW], next_cursor: null },
    evalsIsLoading: false,
    evalsIsFetching: false,
    evalsError: null,
  } as unknown as ReturnType<typeof useCaseTriageEvals>)
})

describe("EvalsView", () => {
  it("shows exactly four widgets with values and deltas against the previous period", () => {
    render(<EvalsView />)
    const metrics = screen.getByLabelText("Eval metrics")
    expect(within(metrics).getAllByRole("region")).toHaveLength(4)
    const accuracy = within(screen.getByRole("region", { name: "Accuracy" }))
    expect(accuracy.getByText("96.4%")).toBeInTheDocument()
    expect(accuracy.getByText("+8.3 pts")).toBeInTheDocument()
    const precision = within(
      screen.getByRole("region", { name: "Precision and recall" })
    )
    expect(precision.getByText("94.8%")).toBeInTheDocument()
    expect(precision.getByText("90%")).toBeInTheDocument()
    expect(precision.getByText("+10.8 pts")).toBeInTheDocument()
    const verdict = within(
      screen.getByRole("region", { name: "Verdict set by agent" })
    )
    expect(verdict.getByText("75%")).toBeInTheDocument()
    expect(verdict.getByText("11% overridden")).toBeInTheDocument()
    const time = within(
      screen.getByRole("region", { name: "Median time to verdict" })
    )
    expect(time.getByText("1m 42s")).toBeInTheDocument()
    expect(time.getByText("-50%")).toBeInTheDocument()
    expect(screen.queryByText(/vs manual/)).not.toBeInTheDocument()
  })

  it("shows one empty state per widget instead of dashes without data", () => {
    setMetrics({ ...EMPTY_TOTALS, previous: EMPTY_TOTALS, series: [] })
    setFunnel({
      cases: 0,
      triaged: 0,
      verdict_by_agent: 0,
      auto_closed: 0,
      verdict_upheld: 0,
    })
    render(<EvalsView />)
    const metrics = within(screen.getByLabelText("Eval metrics"))
    expect(metrics.getAllByText("No data yet")).toHaveLength(4)
    expect(metrics.queryByText("-")).not.toBeInTheDocument()
    expect(
      screen.getByText("No cases were created in this range.")
    ).toBeInTheDocument()
  })

  it("shows the funnel stages with their drop-off", () => {
    render(<EvalsView />)
    const funnel = within(screen.getByLabelText("Triage funnel"))
    for (const stage of [
      "Cases created",
      "Triaged",
      "Verdict set by agent",
      "Auto-closed",
      "Verdict upheld",
    ]) {
      expect(funnel.getByText(stage)).toBeInTheDocument()
    }
    expect(funnel.getByText("-8 not triaged")).toBeInTheDocument()
    expect(funnel.getByText("-3 left for review")).toBeInTheDocument()
    expect(funnel.getByText("-3 not auto-closed")).toBeInTheDocument()
    expect(funnel.getByText("-1 overridden")).toBeInTheDocument()
    expect(funnel.getByText("60%")).toBeInTheDocument()
  })

  it("asks every endpoint for the same range", () => {
    render(<EvalsView />)
    const range = mockMetrics.mock.calls[0]?.[0].range
    expect(range?.start).toBeDefined()
    expect(mockFunnel.mock.calls[0]?.[0].range).toEqual(range)
    expect(mockEvals.mock.calls[0]?.[0].range).toEqual(range)
  })

  it("links each triaged case and highlights an override", () => {
    render(<EvalsView />)
    expect(screen.getByRole("link", { name: /CASE-0001/ })).toHaveAttribute(
      "href",
      `/workspaces/ws-1/cases/${ROW.case_id}?tab=hypotheses`
    )
    const table = within(screen.getByRole("table"))
    expect(table.getByText("94.8%")).toBeInTheDocument()
    expect(table.getByText("1m 42s")).toBeInTheDocument()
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

describe("eval chart helpers", () => {
  it("covers whole UTC days ending today", () => {
    expect(evalRange(7, new Date("2026-01-10T15:30:00Z"))).toEqual({
      start: "2026-01-04T00:00:00.000Z",
      end: "2026-01-11T00:00:00.000Z",
    })
  })

  it("spreads buckets over every day of the range", () => {
    const range = evalRange(3, new Date("2026-01-10T15:30:00Z"))
    const points = dayPoints([{ ...TOTALS, day: "2026-01-09" }], range)
    expect(points.map((point) => point.day)).toEqual([
      "2026-01-08",
      "2026-01-09",
      "2026-01-10",
    ])
    expect(points[0]).toMatchObject({
      accuracy: null,
      upheld: 0,
      seconds: null,
    })
    expect(points[1]).toMatchObject({
      accuracy: 9640,
      upheld: 8,
      overridden: 1,
      none: 3,
      seconds: 102,
    })
  })

  it("hides a delta when either period has no value", () => {
    expect(pointsDelta(9000, null)).toBeNull()
    expect(pointsDelta(null, 9000)).toBeNull()
    expect(pointsDelta(9000, 9000)).toBe("0 pts")
    expect(percentDelta(100, 0)).toBeNull()
    expect(percentDelta(36, 100)).toBe("-64%")
  })

  it("orders the funnel stages from widest to narrowest", () => {
    const stages = funnelStages({
      cases: 5,
      triaged: 4,
      verdict_by_agent: 3,
      auto_closed: 2,
      verdict_upheld: 1,
    })
    expect(stages.map((stage) => stage.count)).toEqual([5, 4, 3, 2, 1])
  })
})
