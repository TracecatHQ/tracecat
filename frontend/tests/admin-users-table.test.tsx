/**
 * @jest-environment jsdom
 */

import { act, fireEvent, render, screen } from "@testing-library/react"
import type { AdminUserRead } from "@/client"
import { AdminUsersTable } from "@/components/admin/admin-users-table"

const users = Array.from(
  { length: 11 },
  (_, index): AdminUserRead => ({
    id: `user-${index}`,
    email: `user-${index.toString().padStart(2, "0")}@example.com`,
    first_name: "Example",
    last_name: "Person",
    role: index === 0 ? "admin" : "basic",
    is_active: index === 0,
    is_superuser: index === 0,
    is_verified: true,
    last_login_at: index === 0 ? "2024-01-01T00:00:00Z" : null,
  })
).reverse()

jest.mock("@/hooks/use-admin", () => ({
  useAdminUsers: () => ({ users }),
}))

jest.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ user: { id: "user-0" } }),
}))

describe("AdminUsersTable", () => {
  it("shows identity badges and opens details without table headers", () => {
    render(<AdminUsersTable />)

    expect(screen.queryByRole("columnheader")).not.toBeInTheDocument()
    const row = screen.getByRole("button", { name: /user-00@example\.com/ })
    expect(row).toHaveTextContent(/Example Person.*admin.*Superuser.*Active/)
    expect(row).toHaveTextContent(/Last login/)
    expect(row).toHaveAttribute("aria-expanded", "false")

    fireEvent.click(row)

    expect(row).toHaveAttribute("aria-expanded", "true")
    expect(screen.getByText("Created")).toBeInTheDocument()
    expect(screen.getByText("Not available")).toBeInTheDocument()
    expect(
      screen.getByText(new Date("2024-01-01T00:00:00Z").toLocaleString())
    ).toBeInTheDocument()

    fireEvent.keyDown(screen.getAllByRole("button", { name: "Open menu" })[0], {
      key: "Enter",
    })
    expect(
      screen.getByRole("menuitem", { name: "Cannot delete last superuser" })
    ).toHaveAttribute("aria-disabled", "true")
  })

  it("keeps email sorting, search, item counts, and pagination controls", async () => {
    render(<AdminUsersTable />)

    expect(screen.getByText("11 users")).toBeInTheDocument()
    const limit = screen.getByRole("combobox")
    expect(limit).toHaveTextContent("Limit10")
    expect(screen.getByText("user-00@example.com")).toBeInTheDocument()
    expect(screen.queryByText("user-10@example.com")).not.toBeInTheDocument()

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Next page" }))
    })
    expect(screen.getByText("user-10@example.com")).toBeInTheDocument()
    expect(screen.queryByText("user-00@example.com")).not.toBeInTheDocument()

    await act(async () => {
      fireEvent.change(screen.getByPlaceholderText("Search users..."), {
        target: { value: "USER-00" },
      })
    })
    expect(screen.getByText("1 user")).toBeInTheDocument()
    expect(screen.getByText("user-00@example.com")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled()

    await act(async () => {
      fireEvent.change(screen.getByPlaceholderText("Search users..."), {
        target: { value: "" },
      })
      fireEvent.keyDown(limit, { key: "ArrowDown" })
    })
    await act(async () => {
      fireEvent.click(screen.getByRole("option", { name: "20" }))
    })
    expect(limit).toHaveTextContent("Limit20")
    expect(screen.getByText("user-00@example.com")).toBeInTheDocument()
    expect(screen.getByText("user-10@example.com")).toBeInTheDocument()
  })

  it("offers the same user actions from the row's right-click menu", () => {
    render(<AdminUsersTable />)

    fireEvent.contextMenu(
      screen.getByRole("button", { name: /user-01@example\.com/ })
    )
    expect(
      screen.getByRole("menuitem", { name: "Copy user ID" })
    ).toBeInTheDocument()
    expect(
      screen.getByRole("menuitem", { name: "Promote to superuser" })
    ).toBeInTheDocument()
    expect(
      screen.getByRole("menuitem", { name: "Reset security keys" })
    ).toBeInTheDocument()
    expect(screen.getByRole("menuitem", { name: "Delete" })).toBeInTheDocument()
  })
})
