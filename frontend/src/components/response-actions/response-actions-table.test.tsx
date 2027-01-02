import { render, screen } from "@testing-library/react"
import type { ResponseActionRead } from "@/client"
import { ResponseActionsTable } from "@/components/response-actions/response-actions-table"

jest.mock("@/hooks/use-managed-resources", () => ({
  useManagedResources: () => ({
    getManaged: () => undefined,
    getDetachedCopy: () => undefined,
  }),
}))

const responseAction = {
  id: "action-1",
  title: "Synthetic response action",
  kind: "workflow",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  revertible: false,
  task_count: 0,
  classification: null,
  workflow_id: null,
  workflow_published: true,
  available: true,
} as unknown as ResponseActionRead

it("aligns response-action headers and rows to the shared gutters", () => {
  render(
    <ResponseActionsTable
      responseActions={[responseAction]}
      workspaceId="workspace-1"
      canEdit={() => true}
      sort={{ field: "updated_at", direction: "desc" }}
      onSortChange={jest.fn()}
      onDelete={jest.fn()}
      onEdit={jest.fn()}
    />
  )

  const rows = screen.getAllByRole("row")
  expect(rows).toHaveLength(2)
  expect(rows[0]).toHaveClass("pl-[18px]", "pr-4")
  expect(rows[1]).toHaveClass("pl-[18px]", "pr-4")
})
