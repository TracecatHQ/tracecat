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
    setTriage({ confidence_bps: 9480, engine_verdict: "true_positive" })
    render(
      <CaseTriageConfidence
        caseId="case-1"
        workspaceId="ws-1"
        verdict="true_positive"
      />
    )
    expect(screen.getByText("94.8% confidence")).toBeInTheDocument()
  })

  it("renders nothing once an analyst changed the verdict", () => {
    setTriage({ confidence_bps: 9480, engine_verdict: "true_positive" })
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
