import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import type { CaseRead } from "@/client"
import { CasePanelSummary } from "@/components/cases/case-panel-summary"

const CASE_FIXTURE = {
  summary: "Suspicious login activity",
} as CaseRead

describe("CasePanelSummary", () => {
  it("allows shift-enter in the compact summary textarea", () => {
    const updateCase = jest.fn().mockResolvedValue(undefined)

    render(
      <CasePanelSummary
        caseData={CASE_FIXTURE}
        updateCase={updateCase}
        compact
      />
    )

    fireEvent.keyDown(screen.getByRole("textbox"), {
      key: "Enter",
      shiftKey: true,
    })

    expect(updateCase).not.toHaveBeenCalled()
  })

  it("submits compact summary edits on enter", async () => {
    const updateCase = jest.fn().mockResolvedValue(undefined)

    render(
      <CasePanelSummary
        caseData={CASE_FIXTURE}
        updateCase={updateCase}
        compact
      />
    )

    const textbox = screen.getByRole("textbox")
    fireEvent.change(textbox, {
      target: { value: "Confirmed phishing attempt" },
    })
    fireEvent.keyDown(textbox, { key: "Enter" })

    await waitFor(() => {
      expect(updateCase).toHaveBeenCalledWith({
        summary: "Confirmed phishing attempt",
      })
    })
  })

  it.each([false, true])(
    "does not call updateCase on blur or enter when summary is unchanged (compact=%s)",
    (compact) => {
      const updateCase = jest.fn().mockResolvedValue(undefined)

      render(
        <CasePanelSummary
          caseData={CASE_FIXTURE}
          updateCase={updateCase}
          compact={compact}
        />
      )

      const textbox = screen.getByRole("textbox")
      fireEvent.focus(textbox)
      fireEvent.blur(textbox)
      fireEvent.keyDown(textbox, { key: "Enter" })

      expect(updateCase).not.toHaveBeenCalled()
    }
  )

  it.each([false, true])(
    "calls updateCase on blur when summary changed (compact=%s)",
    async (compact) => {
      const updateCase = jest.fn().mockResolvedValue(undefined)

      render(
        <CasePanelSummary
          caseData={CASE_FIXTURE}
          updateCase={updateCase}
          compact={compact}
        />
      )

      const textbox = screen.getByRole("textbox")
      fireEvent.change(textbox, { target: { value: "Updated summary" } })
      fireEvent.blur(textbox)

      await waitFor(() => {
        expect(updateCase).toHaveBeenCalledWith({
          summary: "Updated summary",
        })
      })
    }
  )
})
