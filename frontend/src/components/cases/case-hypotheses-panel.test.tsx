import { render, screen } from "@testing-library/react"
import { CaseHypothesesPanel } from "@/components/cases/case-hypotheses-panel"
import { useCaseTriage } from "@/hooks/use-case-triage"

jest.mock("@/hooks/use-case-triage", () => ({
  useCaseTriage: jest.fn(),
  useCreateCaseHypothesis: () => ({
    createHypothesis: jest.fn(),
    isCreating: false,
  }),
}))
jest.mock("@/hooks/use-hypothesis-cards", () => ({
  useHypothesisCards: () => ({
    cardsPage: {
      items: [{ id: "card-1", title: "Encoded command line", enabled: true }],
    },
  }),
  useMitreCatalog: () => ({ mitreCatalog: undefined }),
}))

const mockTriage = jest.mocked(useCaseTriage)

const TRIAGE = {
  case_id: "case-1",
  status: "completed",
  trigger: "case_created",
  run_count: 1,
  prior_bps: 1000,
  posterior_bps: 9480,
  confidence_bps: 9480,
  engine_verdict: "true_positive",
  auto_closed: false,
  error: null,
  hypotheses: [
    {
      id: "hyp-1",
      parent_id: null,
      card_id: "card-1",
      depth: 0,
      title: "Malicious script execution",
      statement: "A script ran an encoded payload.",
      kind: "malicious",
      status: "supported",
      source: "agent",
      mitre_tactic: "execution",
      mitre_technique: "T1059",
      observations: [
        {
          id: "obs-1",
          summary: "Encoded command line seen",
          direction: "supports_malicious",
          level: "high",
          citation: { type: "payload_path", ref: "$.process.command_line" },
          cited: true,
          counted: true,
        },
        {
          id: "obs-2",
          summary: "Same command line again",
          direction: "supports_malicious",
          level: "medium",
          citation: { type: "payload_path", ref: "$.process.command_line" },
          cited: true,
          counted: false,
        },
      ],
    },
    {
      id: "hyp-2",
      parent_id: "hyp-1",
      card_id: null,
      depth: 1,
      title: "Scheduled admin task",
      statement: "",
      kind: "benign",
      status: "refuted",
      source: "analyst",
      mitre_tactic: null,
      mitre_technique: null,
      observations: [],
    },
  ],
}

function setTriage(caseTriage: unknown) {
  mockTriage.mockReturnValue({
    caseTriage,
    caseTriageIsLoading: false,
    caseTriageError: null,
  } as ReturnType<typeof useCaseTriage>)
}

function renderPanel() {
  return render(<CaseHypothesesPanel caseId="case-1" workspaceId="ws-1" />)
}

describe("CaseHypothesesPanel", () => {
  it("shows the verdict, confidence, and prior to posterior", () => {
    setTriage(TRIAGE)
    renderPanel()
    expect(screen.getByText("True positive")).toBeInTheDocument()
    expect(screen.getByText("94.8% confidence")).toBeInTheDocument()
    expect(screen.getByLabelText("Prior")).toHaveTextContent("10%")
    expect(screen.getByLabelText("Posterior")).toHaveTextContent("94.8%")
    expect(screen.getByRole("status")).toHaveTextContent("Completed")
  })

  it("indents the tree and labels each hypothesis", () => {
    setTriage(TRIAGE)
    renderPanel()
    const parent = screen.getByText("Malicious script execution").closest("li")
    const child = screen.getByText("Scheduled admin task").closest("li")
    expect(parent).toHaveAttribute("data-depth", "0")
    expect(child).toHaveAttribute("data-depth", "1")
    expect(screen.getByText("Agent")).toBeInTheDocument()
    expect(screen.getByText("Analyst")).toBeInTheDocument()
    expect(screen.getByText("Execution")).toBeInTheDocument()
    expect(screen.getByText("T1059")).toBeInTheDocument()
    expect(screen.getByText("Encoded command line")).toBeInTheDocument()
  })

  it("mutes an observation that did not count and says why", () => {
    setTriage(TRIAGE)
    renderPanel()
    const counted = screen.getByText("Encoded command line seen").closest("li")
    const uncounted = screen.getByText("Same command line again").closest("li")
    expect(counted).toHaveAttribute("data-counted", "true")
    expect(uncounted).toHaveAttribute("data-counted", "false")
    expect(uncounted).toHaveClass("opacity-60")
    expect(
      screen.getByText("Not counted: same citation already counted")
    ).toBeInTheDocument()
  })

  it("says triage is re-running while a later run is active", () => {
    setTriage({ ...TRIAGE, status: "running", run_count: 2 })
    renderPanel()
    expect(screen.getByRole("status")).toHaveTextContent("Triage is re-running")
  })

  it("offers the form on a case that was never triaged", () => {
    setTriage(null)
    renderPanel()
    expect(
      screen.getByText("This case has not been triaged.")
    ).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Add hypothesis" })
    ).toBeInTheDocument()
  })
})
