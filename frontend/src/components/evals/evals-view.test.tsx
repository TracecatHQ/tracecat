import { render, screen, within } from "@testing-library/react"
import {
  dayPoints,
  dayTicks,
  EVAL_DEFINITIONS,
  escalationDetail,
  evalRange,
  funnelBandPath,
  funnelStages,
  percentDelta,
  pointsDelta,
  stageDrop,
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
  agent_verdict_changed: 2,
  no_agent_verdict: 3,
  accuracy_bps: 9640,
  precision_bps: 9480,
  recall_bps: 9000,
  escalated: 7,
  escalated_malicious: 6,
  escalated_benign: 1,
  escalation_recall_bps: 10000,
  escalation_precision_bps: 8571,
  escalated_benign_bps: 2500,
  override_rate_bps: 833,
  auto_close_rate_bps: 5000,
  mean_confidence_bps: 9012,
  agent_verdict_rate_bps: 7500,
  agent_verdict_override_rate_bps: 1111,
  brier_score_bps: 400,
  median_time_to_verdict_seconds: 102,
  confirmed: 5,
  needs_review: 3,
  needs_review_rate_bps: 2500,
  needs_review_malicious: 1,
  needs_review_benign: 1,
  closed_benign: 4,
  median_time_to_human_verdict_seconds: 600,
  median_time_to_human_verdict_needs_review_seconds: 900,
  median_time_to_human_verdict_other_seconds: 300,
}

const EMPTY_TOTALS = {
  ...TOTALS,
  triaged: 0,
  reviewed: 0,
  overridden: 0,
  agent_verdict: 0,
  agent_verdict_upheld: 0,
  agent_verdict_overridden: 0,
  agent_verdict_changed: 0,
  no_agent_verdict: 0,
  accuracy_bps: null,
  precision_bps: null,
  recall_bps: null,
  escalated: 0,
  escalated_malicious: 0,
  escalated_benign: 0,
  escalation_recall_bps: null,
  escalation_precision_bps: null,
  escalated_benign_bps: null,
  override_rate_bps: null,
  auto_close_rate_bps: null,
  mean_confidence_bps: null,
  agent_verdict_rate_bps: null,
  agent_verdict_override_rate_bps: null,
  brier_score_bps: null,
  median_time_to_verdict_seconds: null,
  confirmed: 0,
  needs_review: 0,
  needs_review_rate_bps: null,
  needs_review_malicious: 0,
  needs_review_benign: 0,
  closed_benign: 0,
  median_time_to_human_verdict_seconds: null,
  median_time_to_human_verdict_needs_review_seconds: null,
  median_time_to_human_verdict_other_seconds: null,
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
  triage_status: "completed",
  triage_error: null,
  triage_verdict: "unknown",
  triage_class: "benign",
  needs_review: true,
  p_malicious_bps: 520,
  confidence_bps: 9480,
  final_verdict: "true_positive",
  overridden: true,
  overridden_by: "user-1",
  overridden_at: "2026-01-02T10:00:00Z",
  auto_closed: false,
  hypothesis_count: 3,
  tool_call_count: 5,
  completed_at: "2026-01-01T10:00:00Z",
  time_to_verdict_seconds: 102,
  time_to_human_verdict_seconds: 720,
  human_decided_by: "user-1",
  human_decided_at: "2026-01-02T10:00:00Z",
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
    needs_review: 3,
    auto_closed: 6,
    verdict_upheld: 5,
  })
  mockEvalRows([ROW])
})

function mockEvalRows(rows: unknown[]) {
  mockEvals.mockReturnValue({
    evalsPage: { items: rows, next_cursor: null },
    evalsIsLoading: false,
    evalsIsFetching: false,
    evalsError: null,
  } as unknown as ReturnType<typeof useCaseTriageEvals>)
}

describe("EvalsView", () => {
  it("shows exactly five widgets with values and deltas against the previous period", () => {
    render(<EvalsView />)
    const metrics = screen.getByLabelText("Eval metrics")
    expect(within(metrics).getAllByRole("region")).toHaveLength(5)
    const accuracy = within(screen.getByRole("region", { name: "Accuracy" }))
    expect(accuracy.getByText("96.4%")).toBeInTheDocument()
    expect(accuracy.getByText("+8.3 pts")).toBeInTheDocument()
    const recall = within(screen.getByRole("region", { name: "Recall" }))
    expect(recall.getByText("90%")).toBeInTheDocument()
    expect(
      screen.queryByRole("region", { name: "Precision" })
    ).not.toBeInTheDocument()
    const override = within(
      screen.getByRole("region", { name: "Override rate" })
    )
    expect(override.getByText("11.1%")).toBeInTheDocument()
    expect(override.getByText("1 overridden")).toBeInTheDocument()
    expect(override.getByText("2 changed by analyst")).toBeInTheDocument()
    for (const title of [
      "Accuracy",
      "Recall",
      "Escalation recall",
      "Override rate",
      "Median time to verdict",
      "Triage funnel",
    ]) {
      expect(
        screen.getByRole("button", { name: `What ${title} means` })
      ).toBeInTheDocument()
    }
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
      needs_review: 0,
      auto_closed: 0,
      verdict_upheld: 0,
    })
    render(<EvalsView />)
    const metrics = within(screen.getByLabelText("Eval metrics"))
    expect(metrics.getAllByText("No data yet")).toHaveLength(5)
    expect(metrics.queryByText("-")).not.toBeInTheDocument()
    expect(
      screen.getByText("No cases were created in this range.")
    ).toBeInTheDocument()
  })

  it("shows escalation recall with its delta, precision and benign escalated", () => {
    setMetrics({
      ...TOTALS,
      escalation_recall_bps: 9500,
      previous: { ...TOTALS, escalation_recall_bps: 9000 },
      series: [{ ...TOTALS, day: "2026-01-01" }],
    })
    render(<EvalsView />)
    const widget = within(
      screen.getByRole("region", { name: "Escalation recall" })
    )
    expect(widget.getByText("95%")).toBeInTheDocument()
    expect(widget.getByText("+5 pts")).toBeInTheDocument()
    expect(widget.getByText("Precision 86%")).toBeInTheDocument()
    expect(widget.getByText("1 benign (25%)")).toBeInTheDocument()
  })

  it("shows the empty state for escalation recall alone when it has no value", () => {
    setMetrics({
      ...TOTALS,
      escalation_recall_bps: null,
      escalation_precision_bps: null,
      escalated_benign_bps: null,
      previous: TOTALS,
      series: [{ ...TOTALS, escalation_recall_bps: null, day: "2026-01-01" }],
    })
    render(<EvalsView />)
    const widget = within(
      screen.getByRole("region", { name: "Escalation recall" })
    )
    expect(widget.getByText("No data yet")).toBeInTheDocument()
    expect(widget.queryByText(/pts/)).not.toBeInTheDocument()
    expect(widget.queryByText(/Precision/)).not.toBeInTheDocument()
    expect(
      within(screen.getByLabelText("Eval metrics")).getAllByText("No data yet")
    ).toHaveLength(1)
  })

  it("counts confirmed, needs review and closed benign cases and the analyst time", () => {
    render(<EvalsView />)
    const cards = within(screen.getByLabelText("Review metrics"))
    const card = (name: string) => cards.getByRole("region", { name })
    expect(card("Confirmed")).toHaveTextContent("5")
    expect(card("Needs review")).toHaveTextContent("325% of triaged")
    expect(card("Needs review, decided")).toHaveTextContent(
      "21 malicious1 benign"
    )
    expect(card("Closed benign")).toHaveTextContent("4")
    expect(card("Median analyst time")).toHaveTextContent(
      "10m 0sReview 15m 0sOther 5m 0s"
    )
  })

  it("counts needs review beside the funnel, not as a stage", () => {
    render(<EvalsView />)
    const funnel = screen.getByLabelText("Triage funnel")
    expect(funnel).toHaveTextContent("Needs review3 of 12 triaged")
    expect(within(funnel).getAllByRole("listitem")).toHaveLength(5)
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
    expect(funnel.getByText("-40%")).toBeInTheDocument()
    expect(funnel.getByText("-25%")).toBeInTheDocument()
    expect(funnel.getByText("-33%")).toBeInTheDocument()
    expect(funnel.getByText("-17%")).toBeInTheDocument()
    expect(screen.getByLabelText("Triage funnel")).not.toHaveTextContent(
      /not triaged|left for review|overridden/
    )
  })

  it("sends the search and filters to the list, not to the widgets", () => {
    render(<EvalsView />)
    expect(mockEvals.mock.calls[0]?.[0].filters).toEqual({
      search: "",
      triageVerdict: [],
      needsReview: null,
      finalVerdict: [],
      outcome: [],
      severity: [],
      triageStatus: [],
      autoClosed: null,
    })
    expect(mockMetrics.mock.calls[0]?.[0]).not.toHaveProperty("filters")
    expect(mockFunnel.mock.calls[0]?.[0]).not.toHaveProperty("filters")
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
    expect(table.getByText("12m 0s")).toBeInTheDocument()
    expect(table.getByText("Benign")).toBeInTheDocument()
    expect(table.getByText("Unknown")).toBeInTheDocument()
    expect(table.queryByText("Needs review")).not.toBeInTheDocument()
    expect(table.getByTitle(/^Reviewed by Test Analyst on/)).toBeInTheDocument()
    expect(table.getByText("True positive")).toBeInTheDocument()
    expect(screen.getByText(/Changed by Test Analyst/)).toBeInTheDocument()
  })

  it("asks for review until a person has decided", () => {
    mockEvalRows([{ ...ROW, human_decided_by: null, human_decided_at: null }])
    render(<EvalsView />)
    const table = within(screen.getByRole("table"))
    expect(table.getByText("Needs review")).toBeInTheDocument()
    expect(table.queryByTitle(/^Reviewed by/)).not.toBeInTheDocument()
  })

  it("shows a failed run without its verdict, confidence or timing", () => {
    mockEvalRows([
      {
        ...ROW,
        triage_status: "failed",
        triage_error: "model provider rejected the API key",
      },
    ])
    render(<EvalsView />)
    const table = within(screen.getByRole("table"))
    expect(table.getByText("Triage failed")).toHaveAttribute(
      "title",
      "model provider rejected the API key"
    )
    // The status comes from the row: the table makes one request.
    expect(mockEvals).toHaveBeenCalledTimes(1)
    expect(table.queryByText("94.8%")).not.toBeInTheDocument()
    expect(table.queryByText("1m 42s")).not.toBeInTheDocument()
  })

  it("shows the severity as an icon in the case cell", () => {
    render(<EvalsView />)
    expect(
      within(screen.getByRole("link", { name: /CASE-0001/ })).getByLabelText(
        /severity$/
      )
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("columnheader", { name: "Severity" })
    ).not.toBeInTheDocument()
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
      escalationRecall: 10000,
      upheld: 8,
      overridden: 1,
      none: 3,
      seconds: 102,
    })
  })

  it("leaves out escalation figures that have no value", () => {
    expect(escalationDetail(TOTALS)).toEqual([
      "Precision 86%",
      "1 benign (25%)",
    ])
    expect(
      escalationDetail({ ...TOTALS, escalation_precision_bps: null })
    ).toEqual(["1 benign (25%)"])
    expect(escalationDetail({ ...TOTALS, escalated_benign_bps: null })).toEqual(
      ["Precision 86%"]
    )
    expect(escalationDetail(EMPTY_TOTALS)).toEqual([])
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
      needs_review: 1,
      auto_closed: 2,
      verdict_upheld: 1,
    })
    expect(stages.map((stage) => stage.count)).toEqual([5, 4, 3, 2, 1])
  })

  it("labels the first, middle and last day", () => {
    expect(dayTicks([])).toEqual([])
    expect(
      dayTicks([
        { day: "2026-01-08" },
        { day: "2026-01-09" },
        { day: "2026-01-10" },
      ])
    ).toEqual(["2026-01-08", "2026-01-09", "2026-01-10"])
  })

  it("gives the change of a stage against the one before it", () => {
    expect(stageDrop(3, 100)).toBe("-97%")
    expect(stageDrop(100, 100)).toBeNull()
    expect(stageDrop(0, 0)).toBeNull()
  })

  it("draws one closed band that narrows with the counts", () => {
    expect(funnelBandPath([])).toBe("")
    const path = funnelBandPath([100, 50, 0])
    expect(path.startsWith("M0,0.00")).toBe(true)
    expect(path.endsWith("Z")).toBe(true)
    // Two S-curves per edge, and the empty stage keeps a thin visible line.
    expect(path.match(/C/g)).toHaveLength(4)
    expect(path).toContain("L1000,49.00")
    expect(path).toContain("L1000,51.00")
  })

  it("defines every metric with its denominator", () => {
    expect(EVAL_DEFINITIONS.accuracy).toMatch(/reviewed cases/)
    expect(EVAL_DEFINITIONS.recall).toMatch(/final verdict is true positive/)
    expect(EVAL_DEFINITIONS.escalationRecall).toMatch(
      /finally judged malicious that the agent picked as malicious/
    )
    expect(EVAL_DEFINITIONS.overrideRate).toMatch(/verdict of the other class/)
    expect(EVAL_DEFINITIONS.time).toMatch(/first triage run/)
    expect(EVAL_DEFINITIONS.funnel).toMatch(/Verdict upheld/)
  })
})
