import { fireEvent, render, screen, within } from "@testing-library/react"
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
      assessments: [
        {
          id: "obs-1",
          fact_id: "fact-1",
          hypothesis_id: "hyp-1",
          stance: "supports",
          level: "high",
          reasoning: "",
          counted: true,
          fact: {
            id: "fact-1",
            statement: "Encoded command line seen",
            citation: { type: "payload_path", ref: "$.process.command_line" },
            cited: true,
          },
        },
        {
          id: "obs-2",
          fact_id: "fact-2",
          hypothesis_id: "hyp-1",
          stance: "supports",
          level: "medium",
          reasoning: "",
          counted: false,
          fact: {
            id: "fact-2",
            statement: "Same command line again",
            citation: { type: "payload_path", ref: "$.process.command_line" },
            cited: true,
          },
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
      assessments: [],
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
  it("lists the hypotheses as a tree and shows the first one", () => {
    setTriage(TRIAGE)
    renderPanel()
    const nav = within(screen.getByRole("navigation", { name: "Hypotheses" }))
    const parent = nav.getByRole("button", { name: /Malicious script/ })
    const child = nav.getByRole("button", { name: /Scheduled admin task/ })
    expect(parent.parentElement).toHaveAttribute("data-depth", "0")
    expect(child.parentElement).toHaveAttribute("data-depth", "1")
    expect(parent).toHaveAttribute("aria-current", "true")
    expect(screen.getByText("Agent")).toBeInTheDocument()
    expect(screen.getAllByText("Execution").length).toBeGreaterThan(0)
    expect(screen.getAllByText("T1059").length).toBeGreaterThan(0)
    expect(screen.getByText("Encoded command line")).toBeInTheDocument()
    expect(screen.queryByText("Analyst")).not.toBeInTheDocument()

    fireEvent.click(child)
    expect(child).toHaveAttribute("aria-current", "true")
    expect(screen.getByText("Analyst")).toBeInTheDocument()
    expect(screen.queryByText("T1059")).not.toBeInTheDocument()
  })

  it("leaves the triage status and verdict to the case sidebar", () => {
    setTriage(TRIAGE)
    renderPanel()
    expect(screen.queryByText("True positive")).not.toBeInTheDocument()
    expect(screen.queryByLabelText("Posterior")).not.toBeInTheDocument()
    expect(screen.queryByRole("status")).not.toBeInTheDocument()
  })

  it("shows each query with its result, cited rows and their observations", () => {
    const query = {
      id: "query-1",
      hypothesis_id: "hyp-1",
      title: "Find encoded PowerShell",
      sql: "SELECT host, command_line\nFROM process_events\nWHERE command_line LIKE '%-enc%'",
      columns: ["host", "command_line"],
      rows: [
        ["ws-0142", "powershell -enc AAAA"],
        ["ws-0007", "<img src=x onerror=alert(1)>"],
      ],
      row_count: 40,
      truncated: true,
      error: null,
      duration_ms: 12,
      created_at: "2026-01-01T00:00:00Z",
      cited_row_indexes: [0],
    }
    const failed = {
      ...query,
      id: "query-2",
      title: "Check parent process",
      rows: [],
      row_count: 0,
      truncated: false,
      error: "relation does not exist",
      cited_row_indexes: [],
    }
    const [first, second] = TRIAGE.hypotheses
    setTriage({
      ...TRIAGE,
      queries: [],
      hypotheses: [
        {
          ...first,
          queries: [query, failed],
          assessments: [
            {
              ...first.assessments[0],
              fact: {
                ...first.assessments[0].fact,
                query_id: "query-1",
                query_row_index: 0,
              },
            },
            first.assessments[1],
          ],
        },
        second,
      ],
    })
    const { container } = renderPanel()

    const nav = within(screen.getByRole("navigation", { name: "Hypotheses" }))
    expect(
      nav.getByRole("link", { name: "Find encoded PowerShell" })
    ).toHaveAttribute("href", "#triage-query-query-1")
    expect(nav.getByRole("link", { name: "Observations" })).toBeInTheDocument()

    const cell = within(
      screen.getByRole("region", { name: "Find encoded PowerShell" })
    )
    expect(cell.getByText("FROM process_events")).toBeInTheDocument()
    expect(cell.getByText("Showing 2 of 40 rows")).toBeInTheDocument()
    expect(cell.getByText("1 cited")).toBeInTheDocument()
    expect(cell.getByText("ws-0142").closest("tr")).toHaveAttribute(
      "data-cited",
      "true"
    )
    expect(cell.getByText("ws-0007").closest("tr")).toHaveAttribute(
      "data-cited",
      "false"
    )
    // Result cells are telemetry: markup in them stays text.
    expect(cell.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument()
    expect(container.querySelector("img")).toBeNull()
    expect(cell.getByText("Encoded command line seen")).toBeInTheDocument()
    expect(cell.getByText("Row 1")).toBeInTheDocument()

    const failedCell = within(
      screen.getByRole("region", { name: "Check parent process" })
    )
    expect(failedCell.getByRole("alert")).toHaveTextContent(
      "relation does not exist"
    )
    expect(failedCell.queryByRole("table")).not.toBeInTheDocument()

    const rest = within(screen.getByRole("region", { name: "Observations" }))
    expect(rest.getByText("Same command line again")).toBeInTheDocument()
  })

  it("lists queries the agent did not attach to a hypothesis", () => {
    setTriage({
      ...TRIAGE,
      queries: [
        {
          id: "query-9",
          hypothesis_id: null,
          title: "Count logins",
          sql: "SELECT 1",
          columns: ["n"],
          rows: [[1]],
          row_count: 1,
          truncated: false,
          error: null,
          duration_ms: 3,
          created_at: "2026-01-01T00:00:00Z",
          cited_row_indexes: [],
        },
      ],
    })
    renderPanel()
    fireEvent.click(screen.getByRole("button", { name: /Other queries/ }))
    const cell = within(screen.getByRole("region", { name: "Count logins" }))
    expect(cell.getByText("1 result")).toBeInTheDocument()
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

  it("hides result columns that are empty in every row until asked", () => {
    setTriage({
      ...TRIAGE,
      hypotheses: [
        {
          ...TRIAGE.hypotheses[0],
          queries: [
            {
              id: "query-1",
              hypothesis_id: "hyp-1",
              title: "Wide query",
              sql: "SELECT * FROM process_events",
              columns: ["host", "parent", "signer"],
              rows: [
                ["ws-0142", null, ""],
                ["ws-0007", null, null],
              ],
              row_count: 2,
              truncated: false,
              error: null,
              duration_ms: 3,
              created_at: "2026-01-01T00:00:00Z",
              cited_row_indexes: [],
            },
          ],
        },
      ],
    })
    renderPanel()
    const cell = within(screen.getByRole("region", { name: "Wide query" }))
    expect(cell.getAllByRole("columnheader")).toHaveLength(1)
    fireEvent.click(
      cell.getByRole("button", { name: "2 empty columns hidden" })
    )
    expect(cell.getAllByRole("columnheader")).toHaveLength(3)
  })

  it("says a failed run and keeps the add action after the list", () => {
    setTriage({ ...TRIAGE, status: "failed", error: "Agent preset is gone" })
    renderPanel()
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Triage failed: Agent preset is gone"
    )
    expect(
      screen.queryByRole("heading", { name: "Hypotheses" })
    ).not.toBeInTheDocument()
    const nav = screen.getByRole("navigation", { name: "Hypotheses" })
    expect(nav.lastElementChild).toHaveTextContent("Add hypothesis")
  })

  it("says a failed run that left no hypotheses", () => {
    setTriage({
      ...TRIAGE,
      status: "failed",
      error: "Agent preset is gone",
      hypotheses: [],
      queries: [],
    })
    renderPanel()
    expect(
      screen.getByText("Triage failed: Agent preset is gone")
    ).toBeInTheDocument()
  })
})
