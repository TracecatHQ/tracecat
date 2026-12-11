/**
 * @jest-environment jsdom
 */

import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { GitCommitInfo } from "@/client"
import { GitSyncCommitPicker } from "@/components/workspace-sync/git-sync-commit-picker"

const COMMITS: GitCommitInfo[] = [
  {
    sha: "a".repeat(40),
    message: "Latest change",
    author: "Example author",
    author_email: "author@example.com",
    date: "2026-01-01T00:00:00Z",
  },
  {
    sha: "b".repeat(40),
    message: "Fix parser behavior",
    author: "Ada Lovelace",
    author_email: "ada@example.com",
    date: "2025-12-31T00:00:00Z",
  },
  {
    sha: "c".repeat(40),
    message: "Update deployment config",
    author: "Grace Hopper",
    author_email: "grace@example.com",
    date: "2025-12-30T00:00:00Z",
  },
]

describe("GitSyncCommitPicker", () => {
  it("keeps a selected commit visible after it leaves the list", () => {
    render(
      <GitSyncCommitPicker
        commits={COMMITS}
        commitSha={"d".repeat(40)}
        isLoading={false}
        hasError={false}
        onSelectCommit={jest.fn()}
      />
    )

    expect(
      screen.getByRole("button", { name: "Commit ddddddd" })
    ).toHaveTextContent("dddddddNot in recent commits")
    expect(screen.queryByText("Pick a commit")).not.toBeInTheDocument()
  })

  it("keeps a selected commit visible when the list comes back empty", () => {
    render(
      <GitSyncCommitPicker
        commits={[]}
        commitSha={"b".repeat(40)}
        isLoading={false}
        hasError={false}
        onSelectCommit={jest.fn()}
      />
    )

    expect(
      screen.getByRole("button", { name: "Commit bbbbbbb" })
    ).toBeInTheDocument()
    expect(screen.queryByText("No commits yet.")).not.toBeInTheDocument()
  })

  it("opens a named dialog from the commit trigger", async () => {
    const user = userEvent.setup()
    render(
      <GitSyncCommitPicker
        commits={COMMITS}
        commitSha={COMMITS[0].sha}
        isLoading={false}
        hasError={false}
        onSelectCommit={jest.fn()}
      />
    )

    const trigger = screen.getByRole("button", {
      name: "Commit aaaaaaa: Latest change",
    })
    expect(trigger).toHaveAttribute("aria-haspopup", "dialog")
    expect(trigger).not.toHaveAttribute("role", "combobox")
    expect(trigger).not.toHaveAttribute("aria-expanded")

    await user.click(trigger)

    expect(
      await screen.findByRole("dialog", { name: "Pick a commit" })
    ).toBeInTheDocument()
  })

  it("filters commits by author name", async () => {
    const user = userEvent.setup()
    render(
      <GitSyncCommitPicker
        commits={COMMITS}
        commitSha={COMMITS[0].sha}
        isLoading={false}
        hasError={false}
        onSelectCommit={jest.fn()}
      />
    )
    await user.click(
      screen.getByRole("button", { name: "Commit aaaaaaa: Latest change" })
    )
    const dialog = await screen.findByRole("dialog", { name: "Pick a commit" })
    await user.type(
      within(dialog).getByRole("combobox", { name: "Search commits" }),
      "Ada Lovelace"
    )

    expect(
      within(dialog).getByRole("option", { name: /Fix parser behavior/ })
    ).toBeInTheDocument()
    expect(
      within(dialog).queryByRole("option", { name: /Latest change/ })
    ).not.toBeInTheDocument()
  })

  it("filters commits by a short SHA", async () => {
    const user = userEvent.setup()
    render(
      <GitSyncCommitPicker
        commits={COMMITS}
        commitSha={COMMITS[0].sha}
        isLoading={false}
        hasError={false}
        onSelectCommit={jest.fn()}
      />
    )
    await user.click(
      screen.getByRole("button", { name: "Commit aaaaaaa: Latest change" })
    )
    const dialog = await screen.findByRole("dialog", { name: "Pick a commit" })
    await user.type(
      within(dialog).getByRole("combobox", { name: "Search commits" }),
      "bbbbbbb"
    )

    expect(
      within(dialog).getByRole("option", { name: /Fix parser behavior/ })
    ).toBeInTheDocument()
    expect(
      within(dialog).queryByRole("option", { name: /Latest change/ })
    ).not.toBeInTheDocument()
  })

  it("selects a commit and closes the dialog", async () => {
    const user = userEvent.setup()
    const onSelectCommit = jest.fn()
    render(
      <GitSyncCommitPicker
        commits={COMMITS}
        commitSha={COMMITS[0].sha}
        isLoading={false}
        hasError={false}
        onSelectCommit={onSelectCommit}
      />
    )
    await user.click(
      screen.getByRole("button", { name: "Commit aaaaaaa: Latest change" })
    )
    const dialog = await screen.findByRole("dialog", { name: "Pick a commit" })
    await user.click(
      within(dialog).getByRole("option", { name: /Fix parser behavior/ })
    )

    expect(onSelectCommit).toHaveBeenCalledTimes(1)
    expect(onSelectCommit).toHaveBeenCalledWith(COMMITS[1].sha)
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Pick a commit" })
      ).not.toBeInTheDocument()
    )
  })

  it("shows a check on the selected commit row", async () => {
    const user = userEvent.setup()
    render(
      <GitSyncCommitPicker
        commits={COMMITS}
        commitSha={COMMITS[1].sha}
        isLoading={false}
        hasError={false}
        onSelectCommit={jest.fn()}
      />
    )
    await user.click(
      screen.getByRole("button", {
        name: "Commit bbbbbbb: Fix parser behavior",
      })
    )
    const dialog = await screen.findByRole("dialog", { name: "Pick a commit" })
    const selectedRow = within(dialog).getByRole("option", {
      name: /Fix parser behavior/,
    })

    expect(selectedRow.querySelector("svg")).toHaveClass("opacity-100")
  })

  it("closes on Escape without selecting a commit", async () => {
    const user = userEvent.setup()
    const onSelectCommit = jest.fn()
    render(
      <GitSyncCommitPicker
        commits={COMMITS}
        commitSha={COMMITS[0].sha}
        isLoading={false}
        hasError={false}
        onSelectCommit={onSelectCommit}
      />
    )
    const trigger = screen.getByRole("button", {
      name: "Commit aaaaaaa: Latest change",
    })
    await user.click(trigger)
    await screen.findByRole("dialog", { name: "Pick a commit" })
    await user.keyboard("{Escape}")

    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Pick a commit" })
      ).not.toBeInTheDocument()
    )
    expect(onSelectCommit).not.toHaveBeenCalled()
  })
})
