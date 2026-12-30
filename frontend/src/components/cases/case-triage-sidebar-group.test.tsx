import { render, screen } from "@testing-library/react"
import { CaseTriageSidebarGroup } from "@/components/cases/case-triage-sidebar-group"
import { useCaseTriage } from "@/hooks/use-case-triage"

jest.mock("@/hooks/use-case-triage", () => ({
  useCaseTriage: jest.fn(),
}))

const mockTriage = jest.mocked(useCaseTriage)

const TRIAGE = {
  case_id: "case-1",
  status: "completed",
  trigger: "case_created",
  run_count: 2,
  prior_bps: 1000,
  posterior_bps: 9480,
  confidence_bps: 9480,
  engine_verdict: "true_positive",
  auto_closed: false,
  error: null,
  time_to_verdict_seconds: 102,
  hypotheses: [],
}

function renderGroup(caseTriage: unknown, compact = false) {
  mockTriage.mockReturnValue({
    caseTriage,
    caseTriageIsLoading: false,
    caseTriageError: null,
  } as ReturnType<typeof useCaseTriage>)
  return render(
    <CaseTriageSidebarGroup
      caseId="case-1"
      workspaceId="ws-1"
      compact={compact}
    />
  )
}

describe("CaseTriageSidebarGroup", () => {
  it("shows the status, verdict, confidence, prior, posterior, runs and time", () => {
    renderGroup(TRIAGE)
    expect(screen.getByRole("status")).toHaveTextContent("Completed")
    expect(screen.getByText("True positive")).toBeInTheDocument()
    expect(screen.getByText("Confidence").parentElement).toHaveTextContent(
      "94.8%"
    )
    expect(screen.getByLabelText("Prior")).toHaveTextContent("10%")
    expect(screen.getByLabelText("Posterior")).toHaveTextContent("94.8%")
    expect(screen.getByText("Runs").parentElement).toHaveTextContent("2")
    expect(screen.getByText("Time to verdict").parentElement).toHaveTextContent(
      "1m 42s"
    )
    expect(screen.queryByText("Auto-closed")).not.toBeInTheDocument()
  })

  it("says triage is re-running while a later run is active", () => {
    renderGroup({ ...TRIAGE, status: "running" })
    expect(screen.getByRole("status")).toHaveTextContent("Triage is re-running")
  })

  it("shows the error of a failed run", () => {
    renderGroup({ ...TRIAGE, status: "failed", error: "Agent preset is gone" })
    expect(screen.getByRole("alert")).toHaveTextContent("Agent preset is gone")
    expect(screen.queryByText("Agent verdict")).not.toBeInTheDocument()
    expect(screen.queryByText("True positive")).not.toBeInTheDocument()
    expect(screen.queryByText("Confidence")).not.toBeInTheDocument()
    expect(screen.queryByText("Time to verdict")).not.toBeInTheDocument()
    expect(screen.queryByLabelText("Posterior")).not.toBeInTheDocument()
  })

  it("puts the same values on one line when compact", () => {
    renderGroup(TRIAGE, true)
    expect(screen.getByRole("status")).toHaveTextContent("Completed")
    expect(screen.getByText("94.8% confidence")).toBeInTheDocument()
    expect(screen.getByLabelText("Prior")).toHaveTextContent("10%")
    expect(screen.getByText("2 runs")).toBeInTheDocument()
    expect(screen.getByText("1m 42s to verdict")).toBeInTheDocument()
    expect(screen.queryByText("Runs")).not.toBeInTheDocument()
  })

  it("renders nothing for a case that was never queued", () => {
    const { container } = renderGroup(null)
    expect(container.querySelector("[aria-label=Triage]")).toBeNull()
  })
})
