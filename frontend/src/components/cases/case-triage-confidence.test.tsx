import { render, screen } from "@testing-library/react"
import { CaseTriageConfidence } from "@/components/cases/case-triage-confidence"
import { useCaseTriage } from "@/hooks/use-case-triage"

jest.mock("@/hooks/use-case-triage", () => ({
  useCaseTriage: jest.fn(),
}))

const mockTriage = jest.mocked(useCaseTriage)

function setTriage(caseTriage: unknown) {
  mockTriage.mockReturnValue({ caseTriage } as ReturnType<typeof useCaseTriage>)
}

describe("CaseTriageConfidence", () => {
  it("shows the confidence of a scored case", () => {
    setTriage({ confidence_bps: 9480, triage_verdict: "true_positive" })
    render(
      <CaseTriageConfidence
        caseId="case-1"
        workspaceId="ws-1"
        verdict="true_positive"
      />
    )
    expect(screen.getByText("94.8% confidence")).toBeInTheDocument()
  })

  it("names the agent's pick, which can differ from the saved verdict", () => {
    setTriage({
      confidence_bps: 6500,
      triage_class: "malicious",
      triage_verdict: "suspicious",
    })
    render(
      <CaseTriageConfidence
        caseId="case-1"
        workspaceId="ws-1"
        verdict="suspicious"
      />
    )
    expect(screen.getByText("Agent: malicious 65%")).toBeInTheDocument()
  })

  it("shows the chance it is malicious when the verdict has no confidence", () => {
    setTriage({
      confidence_bps: null,
      p_malicious_bps: 4200,
      triage_verdict: "suspicious",
    })
    render(
      <CaseTriageConfidence
        caseId="case-1"
        workspaceId="ws-1"
        verdict="suspicious"
      />
    )
    expect(screen.getByText("Chance malicious 42%")).toBeInTheDocument()
  })

  it("renders nothing for a failed run", () => {
    setTriage({
      status: "failed",
      confidence_bps: 9000,
      triage_verdict: "unknown",
    })
    const { container } = render(
      <CaseTriageConfidence
        caseId="case-1"
        workspaceId="ws-1"
        verdict="unknown"
      />
    )
    expect(container).toBeEmptyDOMElement()
  })

  it("renders nothing once an analyst changed the verdict", () => {
    setTriage({ confidence_bps: 9480, triage_verdict: "true_positive" })
    const { container } = render(
      <CaseTriageConfidence
        caseId="case-1"
        workspaceId="ws-1"
        verdict="false_positive"
      />
    )
    expect(container).toBeEmptyDOMElement()
  })

  it("renders nothing for a case without a scored run", () => {
    setTriage(null)
    const { container } = render(
      <CaseTriageConfidence
        caseId="case-1"
        workspaceId="ws-1"
        verdict="true_positive"
      />
    )
    expect(container).toBeEmptyDOMElement()
  })
})
