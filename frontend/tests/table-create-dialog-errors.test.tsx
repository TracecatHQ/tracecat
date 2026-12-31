/** @jest-environment jsdom */

import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ReactNode } from "react"
import { ApiError } from "@/client"
import { CreateTableDialog } from "@/components/tables/table-create-dialog"

const mockCreateTable = jest.fn()
const mockOnOpenChange = jest.fn()

jest.mock("@/components/ui/dialog", () => ({
  Dialog: ({ open, children }: { open: boolean; children: ReactNode }) =>
    open ? <div>{children}</div> : null,
  DialogBody: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  DialogContent: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  DialogDescription: ({ children }: { children: ReactNode }) => (
    <p>{children}</p>
  ),
  DialogFooter: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  DialogHeader: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  DialogTitle: ({ children }: { children: ReactNode }) => <h2>{children}</h2>,
}))

jest.mock("@/components/tables/protected-columns-alert", () => ({
  ProtectedColumnsAlert: () => null,
}))

jest.mock("@/lib/hooks", () => ({
  useCreateTable: () => ({
    createTable: mockCreateTable,
    createTableIsPending: false,
  }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-test",
}))

function createApiError(detail: unknown): ApiError {
  return new ApiError(
    { method: "POST", url: "/tables" },
    {
      url: "/tables",
      ok: false,
      status: 400,
      statusText: "Bad Request",
      body: { detail },
    },
    "Bad Request"
  )
}

async function submitTable() {
  const user = userEvent.setup()
  render(<CreateTableDialog open={true} onOpenChange={mockOnOpenChange} />)

  await user.type(screen.getByPlaceholderText("Enter table name..."), "sample")
  await user.type(
    screen.getByPlaceholderText("Enter column name..."),
    "sample_column"
  )
  await user.click(screen.getByRole("button", { name: "Create table" }))

  await waitFor(() => {
    expect(mockCreateTable).toHaveBeenCalledTimes(1)
  })
}

beforeEach(() => {
  jest.clearAllMocks()
})

test("shows a reserved-prefix create error under the table name", async () => {
  const message =
    "Table name 'tc_qa_reserved' uses the reserved 'tc_' prefix for built-in resources"
  mockCreateTable.mockRejectedValueOnce(
    createApiError({
      message,
      code: "reserved_builtin_prefix",
    })
  )

  await submitTable()

  expect(await screen.findByText(message)).toBeInTheDocument()
})

test("shows a generic 400 detail as a root error", async () => {
  const message = "Unable to create the table"
  mockCreateTable.mockRejectedValueOnce(createApiError(message))

  await submitTable()

  expect(await screen.findByText(message)).toBeInTheDocument()
})
