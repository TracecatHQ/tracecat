import { fireEvent, render, screen, within } from "@testing-library/react"
import { CaseHypothesesPanel } from "@/components/cases/case-hypotheses-panel"
import { useCaseTriage } from "@/hooks/use-case-triage"

jest.mock("@/hooks/use-case-triage", () => ({
  useCaseTriage: jest.fn(),
  useCreateCaseHypothesis: () => ({
    createHypothesis: jest.fn(),
    isCreating: false,
  }),
  useMitreCatalog: () => ({ mitreCatalog: undefined }),
}))

const mockTriage = jest.mocked(useCaseTriage)

function call(overrides: Record<string, unknown>) {
  return {
    id: "call-1",
    agent_session_id: "session-1",
    seq: 1,
    tool_name: "tools.virustotal.lookup_domain",
    tool_kind: "registry_action",
    display_name: "Look up domain",
    integration: "VirusTotal",
    status: "completed",
    error: null,
    started_at: "2026-01-01T10:00:00Z",
    completed_at: "2026-01-01T10:00:01Z",
    duration_ms: 420,
    input: {
      path: "domain",
      label: "Domain",
      value: "evil.example",
      truncated: false,
      source: "fallback",
    },
    arguments_truncated: false,
    result_kind: "object",
    result_preview: "data",
    result_size: 1,
    result_columns: [],
    result_truncated: false,
    cited: true,
    ...overrides,
  }
}

const VT_CALL = call({})
const SCHEMA_CALL = call({
  id: "call-2",
  seq: 2,
  tool_name: "internal.triage.describe_telemetry",
  tool_kind: "internal",
  display_name: "Describe telemetry",
  integration: null,
  input: null,
  result_preview: "3 columns",
  cited: false,
})

const TRIAGE = {
  case_id: "case-1",
  status: "completed",
  trigger: "case_created",
  run_count: 1,
  p_malicious_bps: 9480,
  confidence_bps: 9480,
  triage_verdict: "true_positive",
  summary: "The host reached a known bad domain.",
  auto_closed: false,
  error: null,
  hypotheses: [
    {
      id: "hyp-1",
      title: "C2 beacon",
      statement: "",
      explanation: "The host queried a known C2 domain.",
      kind: "malicious",
      status: "supported",
      source: "agent",
      mitre_tactic: "command_and_control",
      mitre_technique: "T1071",
      tool_calls: [
        {
          tool_call: VT_CALL,
          stance: "supports",
          input: {
            path: "domain",
            label: "IOC",
            value: "evil.example",
            truncated: false,
            source: "model",
          },
          result_summary: "61 engines flag the domain.",
          highlights: [
            {
              path: "data.attributes.last_analysis_stats.malicious",
              value: 61,
            },
          ],
        },
      ],
    },
    {
      id: "hyp-2",
      title: "Scanner noise",
      statement: "",
      explanation: "No scanner in the asset list.",
      kind: "benign",
      status: "refuted",
      source: "analyst",
      mitre_tactic: null,
      mitre_technique: null,
      tool_calls: [],
    },
  ],
  tool_calls: [VT_CALL, SCHEMA_CALL],
}

function setTriage(caseTriage: object | null) {
  mockTriage.mockReturnValue({
    caseTriage,
    caseTriageIsLoading: false,
    caseTriageError: null,
  } as ReturnType<typeof useCaseTriage>)
}

function renderPanel() {
  render(<CaseHypothesesPanel caseId="case-1" workspaceId="workspace-1" />)
}

describe("CaseHypothesesPanel", () => {
  it("shows a cited call as its stored input and result summary", () => {
    setTriage(TRIAGE)
    renderPanel()

    const detail = screen.getByRole("region", { name: "C2 beacon" })
    expect(within(detail).getByText("Look up domain")).toBeInTheDocument()
    expect(within(detail).getByText("VirusTotal")).toBeInTheDocument()
    expect(within(detail).getByText("IOC")).toBeInTheDocument()
    expect(within(detail).getByText("evil.example")).toBeInTheDocument()
    expect(within(detail).getByText("Supports")).toBeInTheDocument()
    expect(
      within(detail).getByText("61 engines flag the domain.")
    ).toBeInTheDocument()
    expect(within(detail).getByText("61")).toBeInTheDocument()
    expect(
      screen.getByText("The host reached a known bad domain.")
    ).toBeInTheDocument()
  })

  it("says when a hypothesis cites no tool call", () => {
    setTriage(TRIAGE)
    renderPanel()

    fireEvent.click(screen.getByRole("button", { name: /Scanner noise/ }))

    const detail = screen.getByRole("region", { name: "Scanner noise" })
    expect(
      within(detail).getByText("No tool call is cited for this hypothesis.")
    ).toBeInTheDocument()
    expect(within(detail).getByText("Added by an analyst")).toBeInTheDocument()
  })

  it("lists the calls no hypothesis cites", () => {
    setTriage(TRIAGE)
    renderPanel()

    fireEvent.click(screen.getByRole("button", { name: /Other tool calls/ }))

    const others = screen.getByRole("region", { name: "Other tool calls" })
    expect(within(others).getByText("Describe telemetry")).toBeInTheDocument()
    expect(within(others).queryByText("Look up domain")).not.toBeInTheDocument()
  })

  it("shows an empty state for a case that was never triaged", () => {
    setTriage(null)
    renderPanel()

    expect(screen.getByText("No hypotheses yet")).toBeInTheDocument()
    expect(
      screen.getByText("This case has not been triaged.")
    ).toBeInTheDocument()
  })

  it("says why a failed run has no hypotheses", () => {
    setTriage({
      ...TRIAGE,
      status: "failed",
      error: "No final answer",
      hypotheses: [],
      tool_calls: [],
    })
    renderPanel()

    expect(
      screen.getByText("Triage failed: No final answer")
    ).toBeInTheDocument()
  })
})
