/**
 * @jest-environment jsdom
 */

import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { CaseReadMinimal } from "@/client"
import { CaseSidePanel } from "@/components/cases/case-side-panel"

jest.mock("@/components/cases/case-panel-view", () => ({
  CasePanelView: ({
    caseId,
    enableShortcuts,
  }: {
    caseId: string
    enableShortcuts?: boolean
  }) => (
    <div data-enable-shortcuts={String(Boolean(enableShortcuts))}>
      <p>Viewing {caseId}</p>
      <div role="tablist" aria-orientation="horizontal">
        <button type="button" role="tab" aria-selected="true">
          Overview
        </button>
        <button type="button" role="tab" aria-selected="false">
          Tasks
        </button>
      </div>
      <button type="button">Body control</button>
      <input aria-label="Summary" />
    </div>
  ),
}))

const cases = ["case-1", "case-2", "case-3"].map(
  (id) => ({ id }) as CaseReadMinimal
)

function renderPanel(caseId = "case-2") {
  const onCaseChange = jest.fn()
  render(
    <CaseSidePanel
      caseId={caseId}
      cases={cases}
      workspaceId="workspace-1"
      onCaseChange={onCaseChange}
      onClose={jest.fn()}
    />
  )
  return onCaseChange
}

describe("CaseSidePanel arrow navigation", () => {
  it("switches cases when focus is outside the panel", async () => {
    const user = userEvent.setup()
    const onCaseChange = renderPanel()
    await screen.findByText("Viewing case-2")

    await user.keyboard("{ArrowDown}")
    expect(onCaseChange).toHaveBeenLastCalledWith("case-3")
  })

  it("switches cases when a control inside the panel has focus", async () => {
    const user = userEvent.setup()
    const onCaseChange = renderPanel()

    screen.getByRole("button", { name: "Body control" }).focus()
    await user.keyboard("{ArrowUp}")
    expect(onCaseChange).toHaveBeenLastCalledWith("case-1")
  })

  it("switches cases from a tab while keeping left/right for the tablist", async () => {
    const user = userEvent.setup()
    const onCaseChange = renderPanel()

    screen.getByRole("tab", { name: "Tasks" }).focus()
    await user.keyboard("{ArrowDown}")
    expect(onCaseChange).toHaveBeenCalledTimes(1)
    expect(onCaseChange).toHaveBeenLastCalledWith("case-3")

    await user.keyboard("{ArrowRight}")
    expect(onCaseChange).toHaveBeenCalledTimes(1)
  })

  it("leaves arrow keys alone while typing", async () => {
    const user = userEvent.setup()
    const onCaseChange = renderPanel()

    await user.click(screen.getByRole("textbox", { name: "Summary" }))
    await user.keyboard("{ArrowDown}{ArrowUp}")
    expect(onCaseChange).not.toHaveBeenCalled()
  })

  it("enables tab digit shortcuts and lets digit keys reach window from inside the drawer", async () => {
    const user = userEvent.setup()
    renderPanel()
    const view = await screen.findByText("Viewing case-2")
    expect(view.parentElement).toHaveAttribute("data-enable-shortcuts", "true")

    const received: string[] = []
    const onKeyDown = (event: KeyboardEvent) => received.push(event.key)
    window.addEventListener("keydown", onKeyDown)
    try {
      screen.getByRole("button", { name: "Body control" }).focus()
      await user.keyboard("0")
      await user.keyboard("2")
    } finally {
      window.removeEventListener("keydown", onKeyDown)
    }
    expect(received).toEqual(["0", "2"])
  })
})

describe("CaseSidePanel header actions", () => {
  it("links to the full case page in a new tab", () => {
    renderPanel("case-2")

    const link = screen.getByRole("link", { name: "Open in new tab" })
    expect(link).toHaveAttribute("href", "/workspaces/workspace-1/cases/case-2")
    expect(link).toHaveAttribute("target", "_blank")
    expect(link).toHaveAttribute("rel", "noopener noreferrer")
  })
})
