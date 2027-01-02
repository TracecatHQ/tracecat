import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import type { CaseRead } from "@/client"
import { CasePanelDescription } from "@/components/cases/case-panel-description"

jest.mock("@/components/cases/case-description-editor", () => ({
  CaseDescriptionEditor: ({
    initialContent,
    onChange,
    onBlur,
  }: {
    initialContent?: string
    onChange: (content: string) => void
    onBlur: () => void
  }) => (
    <textarea
      aria-label="Description"
      defaultValue={initialContent}
      onChange={(event) => onChange(event.target.value)}
      onBlur={onBlur}
    />
  ),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-test",
}))

function caseRead(overrides: Partial<CaseRead> = {}): CaseRead {
  return {
    id: "case-test",
    description: "Saved description",
    verdict: null,
    ...overrides,
  } as CaseRead
}

describe("CasePanelDescription", () => {
  it("keeps a draft when another case field changes", async () => {
    const updateCase = jest.fn().mockResolvedValue(undefined)
    const { rerender } = render(
      <CasePanelDescription caseData={caseRead()} updateCase={updateCase} />
    )
    const editor = screen.getByLabelText("Description")
    fireEvent.change(editor, { target: { value: "Draft description" } })

    rerender(
      <CasePanelDescription
        caseData={caseRead({ verdict: "benign" })}
        updateCase={updateCase}
      />
    )
    fireEvent.blur(editor)

    await waitFor(() =>
      expect(updateCase).toHaveBeenCalledWith({
        description: "Draft description",
      })
    )
  })
})
