import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import { AddHypothesisDialog } from "@/components/cases/add-hypothesis-dialog"
import { toast } from "@/components/ui/use-toast"

const mockCreateHypothesis = jest.fn()

jest.mock("@/hooks/use-case-triage", () => ({
  useCreateCaseHypothesis: () => ({
    createHypothesis: mockCreateHypothesis,
    isCreating: false,
  }),
}))
jest.mock("@/hooks/use-hypothesis-cards", () => ({
  useMitreCatalog: () => ({ mitreCatalog: undefined }),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))
jest.mock("@/components/ui/use-toast", () => ({ toast: jest.fn() }))

const mockToast = jest.mocked(toast)

async function addHypothesis(onOpenChange: (open: boolean) => void) {
  render(
    <AddHypothesisDialog
      open
      onOpenChange={onOpenChange}
      caseId="case-1"
      workspaceId="workspace-1"
      hypotheses={[]}
      cards={[]}
    />
  )
  fireEvent.change(screen.getByLabelText("Title"), {
    target: { value: "Credential stuffing" },
  })
  fireEvent.click(screen.getByRole("button", { name: "Add hypothesis" }))
  await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false))
}

describe("AddHypothesisDialog", () => {
  beforeEach(() => {
    jest.clearAllMocks()
  })

  it("says triage is re-running when the hypothesis queued a run", async () => {
    mockCreateHypothesis.mockResolvedValue({ triage_queued: true })

    await addHypothesis(jest.fn())

    expect(mockCreateHypothesis).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Credential stuffing" })
    )
    expect(mockToast).toHaveBeenCalledWith({
      title: "Hypothesis added",
      description: "Triage is re-running with your hypothesis.",
    })
  })

  it("says triage did not run when no triage agent is set", async () => {
    mockCreateHypothesis.mockResolvedValue({ triage_queued: false })

    await addHypothesis(jest.fn())

    expect(mockToast).toHaveBeenCalledWith({
      title: "Hypothesis added",
      description: "No triage agent is set, so triage did not run.",
    })
  })
})
