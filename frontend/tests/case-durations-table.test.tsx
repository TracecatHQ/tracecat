/**
 * @jest-environment jsdom
 */

import { render, screen } from "@testing-library/react"
import type { CaseDurationDefinitionRead } from "@/client"
import { CaseDurationsTable } from "@/components/cases/case-durations-table"
import { TooltipProvider } from "@/components/ui/tooltip"

jest.mock("@/hooks/use-case-duration-lookups", () => ({
  useCaseDurationLookups: () => ({}),
}))

jest.mock("@/hooks/use-managed-resources", () => ({
  useManagedResources: () => ({ isManaged: () => false }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

jest.mock("@/components/managed/managed-resource-status", () => ({
  ManagedResourceStatus: () => null,
}))

jest.mock("@/components/cases/update-case-duration-dialog", () => ({
  UpdateCaseDurationDialog: () => null,
}))

const duration: CaseDurationDefinitionRead = {
  id: "duration-1",
  name: "Time to summary",
  description: null,
  start_anchor: {
    kind: "event",
    event_type: "case_created",
    selection: "first",
  },
  end_anchor: {
    kind: "change",
    field: "summary",
    from_values: [""],
    to_values: null,
    selection: "first",
  },
}

it("shows an empty-string from value", () => {
  render(
    <TooltipProvider>
      <CaseDurationsTable
        durations={[duration]}
        onDeleteDuration={jest.fn()}
        onUpdateDuration={jest.fn()}
      />
    </TooltipProvider>
  )

  expect(screen.getByText('From ""')).toBeInTheDocument()
  expect(screen.queryByText(/^To /)).not.toBeInTheDocument()
})

it("shows all durations without pagination controls", () => {
  render(
    <TooltipProvider>
      <CaseDurationsTable
        durations={Array.from({ length: 11 }, (_, index) => ({
          ...duration,
          id: `duration-${index}`,
          name: `Duration ${index + 1}`,
        }))}
        onDeleteDuration={jest.fn()}
        onUpdateDuration={jest.fn()}
      />
    </TooltipProvider>
  )

  expect(screen.getByText("11 durations")).toBeInTheDocument()
  expect(screen.getByText("Duration 11")).toBeInTheDocument()
  expect(screen.queryByText("Limit")).not.toBeInTheDocument()
  expect(screen.queryByRole("button", { name: "Previous page" })).toBeNull()
  expect(screen.queryByRole("button", { name: "Next page" })).toBeNull()
})
