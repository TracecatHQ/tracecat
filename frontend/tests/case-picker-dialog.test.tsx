/**
 * @jest-environment jsdom
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import type { CaseReadMinimal } from "@/client"
import { CasePickerDialog } from "@/components/cases/case-sub-cases"
import { TooltipProvider } from "@/components/ui/tooltip"
import { useCaseSearchInfinite } from "@/hooks/use-case-search-infinite"

jest.mock("@/hooks/use-case-search-infinite", () => ({
  useCaseSearchInfinite: jest.fn(),
}))

jest.mock("@/lib/hooks", () => ({
  useBatchChangeCaseParent: jest.fn(),
}))

jest.mock("@/components/ui/use-toast", () => ({
  useToast: () => ({ toast: jest.fn() }),
}))

const mockUseCaseSearchInfinite = useCaseSearchInfinite as jest.MockedFunction<
  typeof useCaseSearchInfinite
>

function makeCase(id: string, shortId: string, summary: string) {
  return {
    id,
    short_id: shortId,
    summary,
    status: "new",
    priority: "low",
    num_sub_cases: 0,
    parent: null,
  } as unknown as CaseReadMinimal
}

const cases = [
  makeCase("case-1", "CASE-0001", "First case"),
  makeCase("case-2", "CASE-0002", "Second case"),
  makeCase("case-3", "CASE-0003", "Third case"),
]

describe("CasePickerDialog", () => {
  beforeEach(() => {
    mockUseCaseSearchInfinite.mockReturnValue({
      items: cases,
      isLoading: false,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: jest.fn(),
    } as unknown as ReturnType<typeof useCaseSearchInfinite>)
  })

  it("marks cases with arrow keys and Enter, then adds every marked case", async () => {
    const onConfirm = jest.fn().mockResolvedValue({ close: true })
    render(
      <TooltipProvider>
        <CasePickerDialog
          open
          onOpenChange={jest.fn()}
          workspaceId="ws-1"
          title="Add sub-cases"
          placeholder="Add sub-cases to CASE-0009..."
          hierarchy="all"
          multiple
          confirmLabel={(items) =>
            items.length > 0 ? `Add ${items.length}` : "Add"
          }
          onConfirm={onConfirm}
        />
      </TooltipProvider>
    )

    const input = screen.getByPlaceholderText("Add sub-cases to CASE-0009...")
    fireEvent.keyDown(input, { key: "Enter" })
    fireEvent.keyDown(input, { key: "ArrowDown" })
    fireEvent.keyDown(input, { key: "ArrowDown" })
    fireEvent.keyDown(input, { key: "Enter" })

    fireEvent.click(screen.getByRole("button", { name: "Add 2" }))

    await waitFor(() =>
      expect(onConfirm).toHaveBeenCalledWith([cases[0], cases[2]])
    )
  })

  it("highlights the first result when new results replace the highlighted row", async () => {
    const onConfirm = jest.fn().mockResolvedValue({ close: true })
    const picker = () => (
      <TooltipProvider>
        <CasePickerDialog
          open
          onOpenChange={jest.fn()}
          workspaceId="ws-1"
          title="Add sub-cases"
          placeholder="Search..."
          hierarchy="all"
          multiple
          confirmLabel={(items) => `Add ${items.length}`}
          onConfirm={onConfirm}
        />
      </TooltipProvider>
    )
    const { rerender } = render(picker())
    const input = screen.getByPlaceholderText("Search...")
    fireEvent.keyDown(input, { key: "ArrowDown" })

    const result = makeCase("case-9", "CASE-0009", "Search result")
    mockUseCaseSearchInfinite.mockReturnValue({
      items: [result],
      isLoading: false,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: jest.fn(),
    } as unknown as ReturnType<typeof useCaseSearchInfinite>)
    rerender(picker())
    fireEvent.keyDown(input, { key: "Enter" })

    fireEvent.click(screen.getByRole("button", { name: "Add 1" }))
    await waitFor(() => expect(onConfirm).toHaveBeenCalledWith([result]))
  })

  it("highlights the first enabled case by default", async () => {
    const onConfirm = jest.fn().mockResolvedValue({ close: true })
    render(
      <TooltipProvider>
        <CasePickerDialog
          open
          onOpenChange={jest.fn()}
          workspaceId="ws-1"
          title="Add sub-cases"
          placeholder="Search..."
          hierarchy="all"
          multiple
          isDisabled={(item) => item.id === cases[0].id}
          confirmLabel={(items) => `Add ${items.length}`}
          onConfirm={onConfirm}
        />
      </TooltipProvider>
    )

    fireEvent.keyDown(screen.getByPlaceholderText("Search..."), {
      key: "Enter",
    })
    fireEvent.click(screen.getByRole("button", { name: "Add 1" }))

    await waitFor(() => expect(onConfirm).toHaveBeenCalledWith([cases[1]]))
  })

  it("points aria-activedescendant at the default highlighted case", () => {
    render(
      <TooltipProvider>
        <CasePickerDialog
          open
          onOpenChange={jest.fn()}
          workspaceId="ws-1"
          title="Add sub-cases"
          placeholder="Search..."
          hierarchy="all"
          multiple
          confirmLabel={(items) => `Add ${items.length}`}
          onConfirm={jest.fn()}
        />
      </TooltipProvider>
    )

    const firstRow = screen.getByText(cases[0].summary).closest("[cmdk-item]")
    expect(firstRow?.id).toBeTruthy()
    expect(screen.getByPlaceholderText("Search...")).toHaveAttribute(
      "aria-activedescendant",
      firstRow?.id
    )
  })
})
