/**
 * @jest-environment jsdom
 */

import { act, render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { type ReactElement, useState } from "react"
import type {
  GitBranchInfo,
  GitCommitInfo,
  PullResult,
  WorkspaceRead,
  WorkspaceSyncExportPreview,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { TooltipProvider } from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import { GitSyncView } from "@/components/workspace-sync/git-sync-view"
import { useGitSyncProviders } from "@/hooks/use-git-sync-providers"
import {
  useRepositoryBranches,
  useRepositoryCommits,
  useWorkflowSync,
  useWorkspaceSyncExport,
  useWorkspaceSyncExportPreview,
} from "@/hooks/use-workspace-sync"
import { useGitHubAppRepositories, useWorkspaceSettings } from "@/lib/hooks"

jest.mock("@/components/workspace-sync/sync-operation-status", () => ({
  useSyncOperationHistory: () => undefined,
  SyncOperationIndicator: () => null,
  SyncOperationStatus: () => <div data-testid="sync-operation-status" />,
}))
const mockExportWorkspace = jest.fn()
const mockPullWorkflows = jest.fn()
const mockRefetchExportPreview = jest.fn()

jest.mock("@/lib/hooks", () => ({
  useGitHubAppRepositories: jest.fn(),
  useWorkspaceSettings: jest.fn(),
}))

jest.mock("@/hooks/use-git-sync-providers", () => ({
  useGitSyncProviders: jest.fn(),
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: jest.fn(),
}))

jest.mock("@/hooks/use-workspace-sync", () => ({
  useRepositoryBranches: jest.fn(),
  useRepositoryCommits: jest.fn(),
  useWorkflowSync: jest.fn(),
  useWorkspaceSyncExport: jest.fn(),
  useWorkspaceSyncExportPreview: jest.fn(),
}))

const mockInvalidateQueries = jest.fn()
let mockImportRevision = 0
beforeEach(() => {
  mockImportRevision = 0
})

jest.mock("@/lib/query", () => ({
  useQuery: () => ({ data: mockImportRevision }),
  useInfiniteQuery: () => ({ data: undefined }),
  useQueryClient: () => ({ invalidateQueries: mockInvalidateQueries }),
}))

jest.mock("@/components/ui/sidebar", () => ({
  SidebarTrigger: () => null,
}))

jest.mock("@/components/ui/use-toast", () => ({
  toast: jest.fn(),
}))

beforeAll(() => {
  for (const name of [
    "hasPointerCapture",
    "setPointerCapture",
    "releasePointerCapture",
    "scrollIntoView",
  ] as const) {
    if (!HTMLElement.prototype[name]) {
      Object.defineProperty(HTMLElement.prototype, name, {
        value: () => false,
      })
    }
  }
})

const REPO_URL = "git+ssh://git@github.com/TracecatHQ/detections.git"
const LATEST_SHA = "1c52757aa0000000000000000000000000000000"

const COMMITS: GitCommitInfo[] = [
  {
    sha: LATEST_SHA,
    message: "Update detections",
    author: "Example Author",
    author_email: "author@example.com",
    date: new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString(),
  },
]

function setup({
  gitRepoUrl = REPO_URL,
  branches = [{ name: "main", is_default: true }],
  commits = COMMITS,
  preview,
}: {
  gitRepoUrl?: string | null
  branches?: GitBranchInfo[]
  commits?: GitCommitInfo[]
  preview?: WorkspaceSyncExportPreview
} = {}): WorkspaceRead {
  jest
    .mocked(useGitSyncProviders)
    .mockReturnValue({ kind: "known", providers: [{ id: "github" }] })
  jest.mocked(useScopeCheck).mockReturnValue(false)
  jest.mocked(useWorkspaceSettings).mockReturnValue({
    updateWorkspace: jest.fn(),
    isUpdating: false,
    deleteWorkspace: jest.fn(),
    isDeleting: false,
  } as ReturnType<typeof useWorkspaceSettings>)
  jest.mocked(useGitHubAppRepositories).mockReturnValue({
    repositories: [],
    repositoriesIsLoading: false,
    repositoriesError: null,
    refetchRepositories: jest.fn(),
  } as unknown as ReturnType<typeof useGitHubAppRepositories>)
  jest.mocked(useRepositoryBranches).mockReturnValue({
    branches,
    branchesIsLoading: false,
    branchesError: null,
  } as ReturnType<typeof useRepositoryBranches>)
  jest.mocked(useRepositoryCommits).mockReturnValue({
    commits,
    commitsIsLoading: false,
    commitsError: null,
  } as ReturnType<typeof useRepositoryCommits>)
  jest.mocked(useWorkspaceSyncExport).mockReturnValue({
    exportWorkspace: mockExportWorkspace,
    exportWorkspaceIsPending: false,
    exportWorkspaceError: null,
  } as ReturnType<typeof useWorkspaceSyncExport>)
  jest.mocked(useWorkflowSync).mockReturnValue({
    pullWorkflows: mockPullWorkflows,
    pullWorkflowsIsPending: false,
    pullWorkflowsError: null,
    previewOperation: {
      id: "pull-operation",
      direction: "pull",
      status: "ready",
      stage: "awaiting_confirmation",
      created_at: "2026-10-22T00:00:00Z",
      expires_at: "2100-01-01T00:00:00Z",
      inputs: {
        id: "pull-operation",
        direction: "pull",
        pull: { commit_sha: LATEST_SHA },
      },
    },
  } as ReturnType<typeof useWorkflowSync>)
  jest
    .mocked(useWorkspaceSyncExportPreview)
    .mockImplementation(function usePreview(_id, options) {
      const key = JSON.stringify([
        options.isCreatingBranch ? null : options.push?.branch,
        options.push?.resources,
        options.push?.include_schedules,
        options.push?.package_include,
        options.compareRef,
        options.provider,
      ])
      const [preparedKey, setPreparedKey] = useState<string>()
      return {
        preview: preparedKey === key ? preview : undefined,
        previewOperationId: preparedKey === key ? "push-operation" : undefined,
        previewDiffCount: preview?.resource_diffs?.length ?? 0,
        previewIsLoading: false,
        previewError: null,
        refetchPreview: () => {
          Promise.resolve(mockRefetchExportPreview()).then((result) => {
            if (!result?.error) setPreparedKey(key)
          })
        },
      }
    })
  return {
    id: "workspace-1",
    name: "Workspace 1",
    organization_id: "org-1",
    settings: {
      git_provider: "github",
      git_repo_url: gitRepoUrl,
      effective_allowed_attachment_extensions: [],
      effective_allowed_attachment_mime_types: [],
    },
  }
}

async function confirmAction(user: {
  click: (element: Element) => Promise<void>
}) {
  const dialog = await screen.findByRole("alertdialog")
  const action = within(dialog)
    .getAllByRole("button")
    .find((button) => button.textContent !== "Cancel")
  if (!action) throw new Error("Confirmation dialog has no action")
  await user.click(action)
}

function renderWithTooltips(ui: ReactElement) {
  return render(<TooltipProvider>{ui}</TooltipProvider>)
}

beforeEach(() => {
  jest.clearAllMocks()
  // clearAllMocks keeps queued Once values; drop any a failed test left behind.
  mockPullWorkflows.mockReset()
  mockRefetchExportPreview.mockResolvedValue({ error: null })
})

const PUSH_PREVIEW: WorkspaceSyncExportPreview = {
  resource_counts: { workflow: 2 },
  files: [
    "workflows/phishing-triage/definition.yml",
    "workflows/daily-sweep/definition.yml",
  ],
  resources: [
    {
      resource_type: "workflow",
      source_id: "phishing-triage",
      name: "Phishing triage",
      path: "workflows/phishing-triage/definition.yml",
    },
    {
      resource_type: "workflow",
      source_id: "daily-sweep",
      name: "Daily sweep",
      path: "workflows/daily-sweep/definition.yml",
    },
  ],
  resource_diffs: [
    {
      resource_type: "workflow",
      source_id: "phishing-triage",
      source_path: "workflows/phishing-triage/definition.yml",
      change_type: "modified",
      title: "Phishing triage",
      diff: "--- a\n+++ b\n@@ -1,2 +1,2 @@\n title: Phishing triage\n-score: 0.7\n+score: 0.82",
    },
    {
      resource_type: "workflow",
      source_id: "legacy-check",
      source_path: "workflows/legacy-check/definition.yml",
      change_type: "deleted",
      title: "Legacy check",
      diff: "@@ -1 +0,0 @@\n-title: Legacy check",
    },
  ],
}

describe("GitSyncView connected", () => {
  it("puts the tabs and repo status in the header and the target in the footer", () => {
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )

    expect(screen.queryByRole("heading", { level: 2 })).not.toBeInTheDocument()
    expect(screen.getByRole("tab", { name: "Push" })).toHaveAttribute(
      "data-state",
      "active"
    )
    expect(screen.getByText("TracecatHQ/detections")).toBeInTheDocument()
    expect(screen.getByText("Connected")).toBeInTheDocument()

    const header = screen.getByRole("banner")
    expect(within(header).getByRole("tablist")).toBeInTheDocument()
    expect(within(header).getByText("Connected")).toBeInTheDocument()
    expect(
      screen.queryByTestId("sync-operation-status")
    ).not.toBeInTheDocument()
    expect(screen.queryByRole("alert")).not.toBeInTheDocument()

    const bar = screen.getByRole("group", { name: "Push actions" })
    expect(
      within(bar).getByRole("button", { name: /^Branch/ })
    ).toHaveTextContent(/^sync\/workspace-[0-9a-z]+new$/)
    expect(
      within(bar).getByRole("textbox", { name: "Commit message" })
    ).toHaveValue("Export workspace config")
    expect(
      within(screen.getByRole("tabpanel", { name: "Push" })).getByText(
        "No preview yet"
      )
    ).toBeInTheDocument()
  })

  it("opens the connection panel in place and returns with Back", async () => {
    const user = userEvent.setup()
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )

    await user.click(screen.getByRole("button", { name: "Edit connection" }))
    expect(
      screen.getByRole("heading", { name: "Repository connection" })
    ).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Back to changes" }))
    expect(
      screen.queryByRole("heading", { name: "Repository connection" })
    ).not.toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Edit connection" })
    ).toBeInTheDocument()
  })

  it("hides Edit without workspace update access", () => {
    renderWithTooltips(
      <GitSyncView
        workspace={setup()}
        canPush
        canPull
        canManageConnection={false}
      />
    )

    expect(
      screen.queryByRole("button", { name: "Edit connection" })
    ).not.toBeInTheDocument()
    expect(screen.getByText("TracecatHQ/detections")).toBeInTheDocument()
  })

  it("previews a push as a grouped list with inline diffs", async () => {
    const user = userEvent.setup()
    renderWithTooltips(
      <GitSyncView
        workspace={setup({ preview: PUSH_PREVIEW })}
        canPush
        canPull
        canManageConnection
      />
    )

    expect(screen.queryByText("Included in this push")).not.toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Preview" }))
    expect(mockRefetchExportPreview).toHaveBeenCalledTimes(1)
    expect(
      await screen.findByText("1 modified · 1 deleted, compared with main")
    ).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Preview again" })
    ).toBeInTheDocument()
    expect(screen.getByText("Included in this push")).toBeInTheDocument()
    expect(screen.getByText("2 files")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: /Workflows/ }))
    expect(screen.getByRole("img", { name: "Modified" })).toBeInTheDocument()
    expect(screen.getByRole("img", { name: "Deleted" })).toBeInTheDocument()
    expect(screen.getByText("Unchanged")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: /Phishing triage/ }))
    expect(screen.getByText("+1")).toBeInTheDocument()
    expect(screen.getByText("−1")).toBeInTheDocument()
    expect(screen.getByText("lines")).toBeInTheDocument()
    expect(screen.queryByRole("link")).not.toBeInTheDocument()

    const bar = screen.getByRole("group", { name: "Push actions" })
    expect(bar).toHaveClass(
      "sticky",
      "bottom-0",
      "bg-background",
      "px-3",
      "pt-2",
      "pb-4"
    )
    expect(
      within(bar).getByRole("button", { name: "Push and open PR" })
    ).toBeEnabled()
  })

  it.each([
    ["the default branch", REPO_URL],
    ["a pinned branch", `${REPO_URL}@release`],
  ])(
    "says why push preview is off when the repository has no commits (%s)",
    (_label, gitRepoUrl) => {
      renderWithTooltips(
        <GitSyncView
          workspace={setup({ gitRepoUrl, branches: [] })}
          canPush
          canPull
          canManageConnection
        />
      )

      expect(
        screen.getByText(/This repository has no commits yet/)
      ).toBeInTheDocument()
      expect(screen.getByRole("button", { name: "Preview" })).toBeDisabled()
    }
  )

  it("pushes and opens a pull request with a View PR toast", async () => {
    const user = userEvent.setup()
    const prUrl = "https://github.com/TracecatHQ/detections/pull/42"
    mockExportWorkspace.mockResolvedValue({
      commit: {
        status: "committed",
        sha: "a".repeat(40),
        ref: "sync/workspace-test",
        base_ref: "main",
        pr_url: prUrl,
        message: "Export workspace config",
      },
      files: ["tracecat.json"],
    })
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )

    await user.click(screen.getByRole("button", { name: "Preview" }))
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Push and open PR" })
      ).toBeEnabled()
    )
    await user.click(screen.getByRole("button", { name: "Push and open PR" }))
    await confirmAction(user)

    await waitFor(() =>
      expect(mockExportWorkspace).toHaveBeenCalledWith({
        operationId: "push-operation",
        push: {
          branch: expect.stringMatching(/^sync\/workspace-/),
          create_pr: true,
          message: "Export workspace config",
        },
      })
    )
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({ title: "PR ready" })
      )
    )
    // The push changed the remote, so branches and commits are refetched.
    for (const key of ["workflow-sync-branches", "repository_commits"]) {
      expect(mockInvalidateQueries).toHaveBeenCalledWith({
        queryKey: [key, "workspace-1"],
      })
    }
    const toastOptions = jest.mocked(toast).mock.calls[0][0]
    expect(toastOptions.action).toMatchObject({
      "aria-label": "Open pull request",
      href: prUrl,
    })
  })

  it("includes schedules in a push only when chosen", async () => {
    const user = userEvent.setup()
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )
    const bar = screen.getByRole("group", { name: "Push actions" })
    const schedules = within(bar).getByRole("button", {
      name: /Schedules excluded/,
    })
    expect(useWorkspaceSyncExportPreview).toHaveBeenLastCalledWith(
      "workspace-1",
      expect.objectContaining({
        push: expect.objectContaining({ include_schedules: false }),
      })
    )
    // The toggle sits before the push actions.
    expect(
      schedules.compareDocumentPosition(
        within(bar).getByRole("button", { name: "Push and open PR" })
      ) & Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy()

    await user.click(schedules)
    expect(
      screen.getByRole("menuitemradio", { name: /Include/ })
    ).toBeInTheDocument()
    const excludeOption = screen.getByRole("menuitemradio", {
      name: /Exclude/,
    })
    expect(excludeOption).toHaveAttribute("aria-checked", "true")
    expect(
      screen.getByText("Workflow files are pushed without their schedules.")
    ).toBeInTheDocument()
    await user.keyboard("{Escape}")

    await user.click(screen.getByRole("button", { name: "Preview" }))
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Push and open PR" })
      ).toBeEnabled()
    )
    await user.click(schedules)
    await user.click(
      screen.getByRole("menuitemradio", {
        name: /Include/,
      })
    )
    expect(
      within(bar).getByRole("button", { name: /Schedules included/ })
    ).toBeInTheDocument()
    expect(useWorkspaceSyncExportPreview).toHaveBeenLastCalledWith(
      "workspace-1",
      expect.objectContaining({
        push: expect.objectContaining({ include_schedules: true }),
      })
    )
    // The old preview excluded schedules, so it must be re-run.
    expect(
      screen.getByRole("button", { name: "Push and open PR" })
    ).toBeDisabled()
    await user.click(screen.getByRole("button", { name: "Preview" }))
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Push and open PR" })
      ).toBeEnabled()
    )
    await user.click(screen.getByRole("button", { name: "Push and open PR" }))
    expect(
      await screen.findByText(/Workflow schedules are included\.$/)
    ).toBeInTheDocument()
  })

  it("opens push confirmation with Ctrl+Enter only when push is enabled", async () => {
    const user = userEvent.setup()
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )
    const bar = screen.getByRole("group", { name: "Push actions" })
    const commitMessage = within(bar).getByRole("textbox", {
      name: "Commit message",
    })
    const pushButton = within(bar).getByRole("button", {
      name: "Push and open PR",
    })

    expect(pushButton).toBeDisabled()
    await user.click(commitMessage)
    await user.keyboard("{Control>}{Enter}{/Control}")
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Preview" }))
    await waitFor(() => expect(pushButton).toBeEnabled())
    await user.click(commitMessage)
    await user.keyboard("{Control>}{Enter}{/Control}")
    expect(
      await screen.findByRole("alertdialog", { name: "Are you sure?" })
    ).toBeInTheDocument()
  })

  it("compares later previews against a branch it just created", async () => {
    const user = userEvent.setup()
    mockExportWorkspace.mockResolvedValue({
      commit: {
        status: "committed",
        sha: "a".repeat(40),
        ref: "sync/workspace-test",
        base_ref: "main",
        pr_url: null,
        message: "Export workspace config",
      },
      files: ["tracecat.json"],
    })
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )
    expect(useWorkspaceSyncExportPreview).toHaveBeenLastCalledWith(
      "workspace-1",
      expect.objectContaining({ compareRef: "main" })
    )

    await user.click(screen.getByRole("button", { name: "Preview" }))
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Push and open PR" })
      ).toBeEnabled()
    )
    await user.click(screen.getByRole("button", { name: "Push and open PR" }))
    await confirmAction(user)
    await waitFor(() => expect(mockExportWorkspace).toHaveBeenCalled())
    const branch = jest
      .mocked(useWorkspaceSyncExportPreview)
      .mock.calls.at(-1)?.[1].push?.branch

    await waitFor(() =>
      expect(useWorkspaceSyncExportPreview).toHaveBeenLastCalledWith(
        "workspace-1",
        expect.objectContaining({ compareRef: branch })
      )
    )
  })

  it("drops a push preview that started before a reset", async () => {
    const user = userEvent.setup()
    let resolvePreview: (value: { error: null }) => void = () => {}
    renderWithTooltips(
      <GitSyncView
        workspace={setup({
          preview: PUSH_PREVIEW,
          branches: [
            { name: "main", is_default: true },
            { name: "release", is_default: false },
          ],
        })}
        canPush
        canPull
        canManageConnection
      />
    )
    mockRefetchExportPreview.mockReturnValueOnce(
      new Promise((resolve) => {
        resolvePreview = resolve
      })
    )

    await user.click(screen.getByRole("button", { name: "Preview" }))
    await user.click(screen.getByRole("button", { name: /^Branch/ }))
    await user.click(screen.getByRole("option", { name: /release/ }))
    await act(async () => {
      resolvePreview({ error: null })
    })

    expect(screen.queryByText("Included in this push")).not.toBeInTheDocument()
  })

  it("creates a named branch from the picker", async () => {
    const user = userEvent.setup()
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )

    await user.click(screen.getByRole("button", { name: /^Branch/ }))
    expect(screen.getByText("New branch from main")).toBeInTheDocument()
    const input = screen.getByLabelText("New branch from main")
    await user.clear(input)
    await user.type(input, "sync/oct-08")
    await user.click(screen.getByRole("button", { name: "Create branch" }))

    expect(screen.getByRole("button", { name: /^Branch/ })).toHaveTextContent(
      "sync/oct-08new"
    )
    expect(
      screen.getByRole("button", { name: "Push and open PR" })
    ).toBeDisabled()
    await user.click(screen.getByRole("button", { name: "Preview" }))
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Push and open PR" })
      ).toBeEnabled()
    )
  })

  it("explains an invalid branch name before creating it", async () => {
    const user = userEvent.setup()
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )

    await user.click(screen.getByRole("button", { name: /^Branch/ }))
    const input = screen.getByLabelText("New branch from main")
    await user.clear(input)
    await user.type(input, "sync..oct")

    expect(
      screen.getByText("Branch names can't contain .. or @{ or be @ alone.")
    ).toBeInTheDocument()
    expect(input).toHaveAttribute("aria-invalid", "true")
    expect(screen.getByRole("button", { name: "Create branch" })).toBeDisabled()
  })

  it("names the selected branch and commit for screen readers", async () => {
    const user = userEvent.setup()
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )

    expect(
      screen.getByRole("button", { name: /^Branch: sync\/workspace-/ })
    ).toBeInTheDocument()
    await user.click(screen.getByRole("tab", { name: "Pull" }))
    expect(
      screen.getByRole("button", {
        name: "Commit 1c52757: Update detections",
      })
    ).toBeInTheDocument()
  })

  it.each([
    ["the branch list fails", REPO_URL, undefined],
    [
      "the branch list fails with a pinned branch",
      `${REPO_URL}@release`,
      undefined,
    ],
    [
      "no listed branch is the default",
      `${REPO_URL}@release`,
      [{ name: "release", is_default: false }],
    ],
  ])("keeps push off when %s", (_case, gitRepoUrl, branches) => {
    const workspace = setup({ gitRepoUrl })
    // A pin names the base, but not the repository default.
    jest.mocked(useRepositoryBranches).mockReturnValue({
      branches,
      branchesIsLoading: false,
      branchesError: branches ? null : new Error("unreachable"),
    } as unknown as ReturnType<typeof useRepositoryBranches>)
    renderWithTooltips(
      <GitSyncView workspace={workspace} canPush canPull canManageConnection />
    )

    const bar = screen.getByRole("group", { name: "Push actions" })
    const pushButtons = within(bar)
      .getAllByRole("button")
      .filter((button) => /Push/.test(button.textContent ?? ""))
    expect(pushButtons.length).toBeGreaterThan(0)
    for (const button of pushButtons) {
      expect(button).toBeDisabled()
    }
  })

  it("restarts the pull source when the default branch changes", async () => {
    const user = userEvent.setup()
    const older = {
      ...COMMITS[0],
      sha: "2".repeat(40),
      message: "Older change",
    }
    const workspace = setup({ commits: [COMMITS[0], older] })
    const view = renderWithTooltips(
      <GitSyncView workspace={workspace} canPush canPull canManageConnection />
    )
    await user.click(screen.getByRole("tab", { name: "Pull" }))
    await user.click(screen.getByRole("button", { name: /^Commit/ }))
    await user.click(screen.getByRole("option", { name: /Older change/ }))
    expect(
      screen.getByRole("button", { name: "Commit 2222222: Older change" })
    ).toBeInTheDocument()

    // The repository default moves from main to trunk while the page is open.
    const trunkHead = {
      ...COMMITS[0],
      sha: "3".repeat(40),
      message: "Trunk head",
    }
    jest.mocked(useRepositoryBranches).mockReturnValue({
      branches: [{ name: "trunk", is_default: true }],
      branchesIsLoading: false,
      branchesError: null,
    } as ReturnType<typeof useRepositoryBranches>)
    jest.mocked(useRepositoryCommits).mockReturnValue({
      commits: [trunkHead],
      commitsIsLoading: false,
      commitsError: null,
    } as ReturnType<typeof useRepositoryCommits>)
    view.rerender(
      <TooltipProvider>
        <GitSyncView
          workspace={workspace}
          canPush
          canPull
          canManageConnection
        />
      </TooltipProvider>
    )

    expect(
      await screen.findByRole("button", {
        name: "Commit 3333333: Trunk head",
      })
    ).toBeInTheDocument()
  })

  it("blocks pushing to the default branch", async () => {
    const user = userEvent.setup()
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )

    await user.click(screen.getByRole("button", { name: /^Branch/ }))
    await user.click(screen.getByRole("option", { name: /main/ }))

    expect(screen.getByRole("button", { name: /^Branch/ })).toHaveTextContent(
      "maindefault"
    )
    expect(
      screen.getByText(
        "Pushing to main directly is off. Pick or create another branch."
      )
    ).toBeInTheDocument()
    const bar = screen.getByRole("group", { name: "Push actions" })
    expect(
      within(bar).getByRole("button", { name: "Pick another branch" })
    ).toBeDisabled()
    expect(
      within(bar).getByRole("button", { name: "Push options" })
    ).toBeDisabled()
  })

  it("blocks pushing to the repository default when another branch is pinned", async () => {
    const user = userEvent.setup()
    renderWithTooltips(
      <GitSyncView
        workspace={setup({
          gitRepoUrl: `${REPO_URL}@release`,
          branches: [
            { name: "main", is_default: true },
            { name: "release", is_default: false },
            { name: "feature", is_default: false },
          ],
        })}
        canPush
        canPull
        canManageConnection
      />
    )

    await user.click(screen.getByRole("button", { name: /^Branch/ }))
    await user.click(screen.getByRole("option", { name: /main/ }))

    expect(
      screen.getByText(
        "Pushing to main directly is off. Pick or create another branch."
      )
    ).toBeInTheDocument()
    const bar = screen.getByRole("group", { name: "Push actions" })
    expect(
      within(bar).getByRole("button", { name: "Pick another branch" })
    ).toBeDisabled()
  })

  it("pushes only, without a pull request, from the button menu", async () => {
    const user = userEvent.setup()
    mockExportWorkspace.mockResolvedValue({
      commit: {
        status: "committed",
        sha: "b".repeat(40),
        ref: "release",
        base_ref: "main",
        pr_url: null,
        message: "Export workspace config",
      },
      files: ["tracecat.json"],
    })
    renderWithTooltips(
      <GitSyncView
        workspace={setup({
          branches: [
            { name: "main", is_default: true },
            { name: "release", is_default: false },
          ],
        })}
        canPush
        canPull
        canManageConnection
      />
    )

    await user.click(screen.getByRole("button", { name: /^Branch/ }))
    await user.click(screen.getByRole("option", { name: /release/ }))

    await user.click(screen.getByRole("button", { name: "Push options" }))
    await user.click(screen.getByRole("menuitemradio", { name: /Push only/ }))

    expect(
      screen.queryByText(
        /Workspace Push can export new workflows from their current edits without publishing them/
      )
    ).not.toBeInTheDocument()
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
    const bar = screen.getByRole("group", { name: "Push actions" })
    await user.click(screen.getByRole("button", { name: "Preview" }))
    await waitFor(() =>
      expect(
        within(bar).getByRole("button", { name: "Push to release" })
      ).toBeEnabled()
    )
    await user.click(
      within(bar).getByRole("button", { name: "Push to release" })
    )
    await confirmAction(user)
    await waitFor(() =>
      expect(mockExportWorkspace).toHaveBeenCalledWith({
        operationId: "push-operation",
        push: {
          branch: "release",
          create_pr: false,
          message: "Export workspace config",
        },
      })
    )
  })

  it("keeps a loaded push preview across commit message, new branch, and mode edits", async () => {
    const user = userEvent.setup()
    mockExportWorkspace.mockResolvedValue({
      commit: {
        status: "committed",
        sha: "c".repeat(40),
        ref: "sync/custom-branch",
        base_ref: "main",
        pr_url: null,
        message: "Updated commit message",
      },
      files: ["tracecat.json"],
    })
    renderWithTooltips(
      <GitSyncView
        workspace={setup({
          preview: {
            files: ["workflows/triage.yml"],
            resource_counts: { workflows: 1 },
            resource_diffs: [
              {
                resource_type: "workflow",
                source_id: "triage",
                source_path: "workflows/triage.yml",
                change_type: "modified",
                title: "Triage",
                diff: "@@ -1 +1 @@\n-old\n+new",
              },
            ],
          },
        })}
        canPush
        canPull
        canManageConnection
      />
    )

    await user.click(screen.getByRole("button", { name: "Preview" }))
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Push and open PR" })
      ).toBeEnabled()
    )

    const messageBox = screen.getByRole("textbox", { name: "Commit message" })
    await user.clear(messageBox)
    await user.type(messageBox, "Updated commit message")
    await user.tab()
    expect(screen.getByRole("button", { name: "Preview again" })).toBeVisible()
    expect(
      screen.getByRole("button", { name: "Push and open PR" })
    ).toBeEnabled()

    await user.click(screen.getByRole("button", { name: /^Branch/ }))
    const branchInput = screen.getByLabelText("New branch from main")
    await user.clear(branchInput)
    await user.type(branchInput, "sync/custom-branch")
    await user.click(screen.getByRole("button", { name: "Create branch" }))
    expect(screen.getByRole("button", { name: "Preview again" })).toBeVisible()
    expect(
      screen.getByRole("button", { name: "Push and open PR" })
    ).toBeEnabled()

    await user.click(screen.getByRole("button", { name: "Push options" }))
    await user.click(screen.getByRole("menuitemradio", { name: /Push only/ }))
    const bar = screen.getByRole("group", { name: "Push actions" })
    const pushButton = within(bar).getByRole("button", {
      name: "Push to sync/custom-branch",
    })
    expect(pushButton).toBeEnabled()

    await user.click(pushButton)
    await confirmAction(user)
    await waitFor(() =>
      expect(mockExportWorkspace).toHaveBeenCalledWith({
        operationId: "push-operation",
        push: {
          branch: "sync/custom-branch",
          create_pr: false,
          message: "Updated commit message",
        },
      })
    )
  })

  it("resets the push preview when switching to a different existing branch", async () => {
    const user = userEvent.setup()
    renderWithTooltips(
      <GitSyncView
        workspace={setup({
          branches: [
            { name: "main", is_default: true },
            { name: "release", is_default: false },
            { name: "staging", is_default: false },
          ],
          preview: {
            files: ["workflows/triage.yml"],
            resource_counts: { workflows: 1 },
            resource_diffs: [
              {
                resource_type: "workflow",
                source_id: "triage",
                source_path: "workflows/triage.yml",
                change_type: "modified",
                title: "Triage",
                diff: "@@ -1 +1 @@\n-old\n+new",
              },
            ],
          },
        })}
        canPush
        canPull
        canManageConnection
      />
    )

    await user.click(screen.getByRole("button", { name: "Preview" }))
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Preview again" })
      ).toBeVisible()
    )

    await user.click(screen.getByRole("button", { name: /^Branch/ }))
    await user.click(screen.getByRole("option", { name: /staging/ }))
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Preview" })).toBeVisible()
    )
    expect(
      screen.queryByRole("button", { name: "Preview again" })
    ).not.toBeInTheDocument()
  })

  it("waits to open the matches dialog until Pull is on screen", async () => {
    const user = userEvent.setup()
    let resolvePreview: (result: PullResult) => void = () => {}
    mockPullWorkflows.mockReturnValueOnce(
      new Promise<PullResult>((resolve) => {
        resolvePreview = resolve
      })
    )
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )

    await user.click(screen.getByRole("tab", { name: "Pull" }))
    await user.click(screen.getByRole("button", { name: "Preview" }))
    await user.click(screen.getByRole("tab", { name: "Push" }))
    await act(async () => {
      resolvePreview({
        success: false,
        commit_sha: LATEST_SHA,
        workflows_found: 0,
        workflows_imported: 0,
        diagnostics: [],
        message: "Import failed: 1 validation error(s) found",
        resource_diffs: [],
        catalog_mapping_requirements: [
          {
            source_catalog_id: "11111111-1111-1111-1111-111111111111",
            model_provider: "custom-model-provider",
            model_name: "shared-model",
            reason: "ambiguous",
            message: "Choose the target model before applying this pull.",
            candidates: [],
            affected_presets: [],
            affected_workflows: [],
          },
        ],
      })
    })

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
    await user.click(screen.getByRole("tab", { name: "Pull" }))
    expect(
      await screen.findByRole("dialog", { name: "Match 1 reference to pull" })
    ).toBeInTheDocument()
  })

  it("gates the pull on a re-previewed model mapping", async () => {
    const user = userEvent.setup()
    const sourceCatalogId = "11111111-1111-1111-1111-111111111111"
    const targetCatalogId = "22222222-2222-2222-2222-222222222222"
    const ambiguousPreview: PullResult = {
      success: false,
      commit_sha: LATEST_SHA,
      workflows_found: 0,
      workflows_imported: 0,
      diagnostics: [],
      message: "Import failed: 1 validation error(s) found",
      resource_diffs: [],
      catalog_mapping_requirements: [
        {
          source_catalog_id: sourceCatalogId,
          model_provider: "custom-model-provider",
          model_name: "shared-model",
          reason: "ambiguous",
          message: "Choose the target model before applying this pull.",
          candidates: [
            {
              catalog_id: targetCatalogId,
              model_provider: "custom-model-provider",
              model_name: "shared-model",
              provider_name: "Provider East",
              model_display_name: null,
              endpoint_hostname: "east.models.example.com",
              origin: "custom_provider",
            },
          ],
          affected_presets: [],
          affected_workflows: [],
        },
      ],
    }
    const resolvedPreview: PullResult = {
      ...ambiguousPreview,
      success: true,
      message: "Dry run completed - 1 resource change(s) detected",
      catalog_mapping_requirements: [],
      resource_counts: { workflow: { found: 1, imported: 0 } },
      resource_diffs: [
        {
          resource_type: "workflow",
          source_id: "phishing-triage",
          source_path: "workflows/phishing-triage/definition.yml",
          change_type: "modified",
          title: "Phishing triage",
          diff: "@@ -1 +1 @@\n-old\n+new",
        },
      ],
    }
    mockPullWorkflows
      .mockResolvedValueOnce(ambiguousPreview)
      .mockResolvedValueOnce(resolvedPreview)
      // The apply result only counts; names come from the preview.
      .mockResolvedValueOnce({
        ...resolvedPreview,
        message: "Imported",
        resource_counts: { workflow: { found: 1, imported: 1 } },
        resource_diffs: [],
      })
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )

    await user.click(screen.getByRole("tab", { name: "Pull" }))
    const bar = screen.getByRole("group", { name: "Pull actions" })
    expect(bar).toHaveTextContent(/^From/)
    const pullPanel = screen.getByRole("tabpanel", { name: "Pull" })
    expect(within(pullPanel).getByText("No preview yet")).toBeInTheDocument()
    const schedules = within(bar).getByRole("button", {
      name: /Schedules excluded/,
    })
    // The toggle sits before the pull actions.
    expect(
      schedules.compareDocumentPosition(
        within(bar).getByRole("button", { name: "Pull into Workspace 1" })
      ) & Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy()
    await user.click(schedules)
    expect(
      screen.getByRole("menuitemradio", { name: /Include/ })
    ).toBeInTheDocument()
    const excludeSchedules = screen.getByRole("menuitemradio", {
      name: /Exclude/,
    })
    expect(excludeSchedules).toHaveAttribute("aria-checked", "true")
    expect(
      screen.getByText("This workspace's workflow schedules stay as they are.")
    ).toBeInTheDocument()
    await user.keyboard("{Escape}")
    const commitField = within(bar).getByRole("button", { name: /^Commit/ })
    expect(commitField).toHaveTextContent(
      "1c52757Update detections· about 2 hours agolatest"
    )
    await user.click(commitField)
    const commitDialog = await screen.findByRole("dialog", {
      name: "Pick a commit",
    })
    await user.type(
      within(commitDialog).getByRole("combobox", { name: "Search commits" }),
      "Example"
    )
    expect(
      within(commitDialog).getByRole("option", { name: /Update detections/ })
    ).toHaveTextContent(
      "EAUpdate detectionslatest1c52757·Example Author·about 2 hours ago"
    )
    await user.keyboard("{Escape}")
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Pick a commit" })
      ).not.toBeInTheDocument()
    )
    expect(bar).toHaveClass("sticky", "bottom-0")
    const applyButton = within(bar).getByRole("button", {
      name: "Pull into Workspace 1",
    })
    expect(applyButton).toBeDisabled()

    await user.click(screen.getByRole("button", { name: "Preview" }))
    // A preview that needs matches opens the dialog on its own.
    const dialog = await screen.findByRole("dialog", {
      name: "Match 1 reference to pull",
    })
    expect(
      screen.getByText(
        "Pull is blocked: 1 reference in this commit needs a match in Workspace 1."
      )
    ).toBeInTheDocument()
    expect(applyButton).toBeDisabled()
    const save = within(dialog).getByRole("button", {
      name: "Save and preview again",
    })
    expect(save).toBeDisabled()
    expect(within(dialog).getByText("0 of 1 matched")).toBeInTheDocument()

    await user.click(
      within(dialog).getByLabelText(/^Target model for shared-model/)
    )
    await user.click(
      screen.getByRole("option", {
        name: "Provider East · east.models.example.com",
      })
    )
    expect(within(dialog).getByText("1 of 1 matched")).toBeInTheDocument()
    expect(applyButton).toBeDisabled()

    await user.click(save)
    expect(
      await screen.findByText("Matches checked for shared-model.")
    ).toBeInTheDocument()
    const pullButton = await within(bar).findByRole("button", {
      name: "Pull into Workspace 1",
    })
    expect(pullButton).toBeEnabled()
    expect(screen.getByText("Included in this pull")).toBeInTheDocument()
    expect(
      screen.getByText("1 modified from 1c52757 on main")
    ).toBeInTheDocument()

    await user.click(pullButton)
    await confirmAction(user)
    await waitFor(() =>
      expect(mockPullWorkflows).toHaveBeenNthCalledWith(3, {
        commit_sha: LATEST_SHA,
        sync_schedules: false,
        catalog_mappings: [
          {
            source_catalog_id: sourceCatalogId,
            target_catalog_id: targetCatalogId,
          },
        ],
        mcp_integration_mappings: [],
        secret_store_mappings: [],
      })
    )
    expect(
      await screen.findByText("Pulled 1 into Workspace 1")
    ).toBeInTheDocument()
    expect(screen.getByText("What changed")).toBeInTheDocument()
    expect(screen.getByText("Phishing triage")).toBeInTheDocument()
    expect(screen.getByText("1 of 1")).toBeInTheDocument()
    expect(
      within(bar).getByRole("button", { name: "Preview again" })
    ).toBeInTheDocument()
  })
  it("treats secret store matches as optional and sends the choice", async () => {
    const user = userEvent.setup()
    const unmatchedStore = {
      source_store: "source-production",
      reason: "unresolved" as const,
      message: "No store with this name is authorized for this workspace.",
      candidates: [
        {
          store_id: "store-target",
          name: "target-production",
          region: "us-east-1",
        },
      ],
      affected_secrets: [
        { secret_name: "vendor_api", environment: "default", path: "a" },
        { secret_name: "vendor_app", environment: "default", path: "b" },
      ],
    }
    const preview: PullResult = {
      success: true,
      commit_sha: LATEST_SHA,
      workflows_found: 1,
      workflows_imported: 0,
      diagnostics: [],
      message: "Dry run completed",
      resource_diffs: [
        {
          resource_type: "workflow",
          source_id: "phishing-triage",
          source_path: "workflows/phishing-triage/definition.yml",
          change_type: "modified",
          title: "Phishing triage",
          diff: "@@ -1 +1 @@\n-old\n+new",
        },
      ],
      secret_store_mapping_requirements: [unmatchedStore],
    }
    mockPullWorkflows
      .mockResolvedValueOnce(preview)
      .mockResolvedValueOnce({
        ...preview,
        secret_store_mapping_requirements: [],
      })
      .mockResolvedValueOnce({
        ...preview,
        resource_counts: { workflow: { found: 1, imported: 1 } },
      })
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )

    await user.click(screen.getByRole("tab", { name: "Pull" }))
    const bar = screen.getByRole("group", { name: "Pull actions" })
    await user.click(screen.getByRole("button", { name: "Preview" }))

    // Optional: no dialog, no block, and pulling is already allowed.
    expect(
      await screen.findByText(
        "Secret stores: 0 of 1 linked. Unlinked secrets import without a store and can be linked later in Secrets."
      )
    ).toBeInTheDocument()
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
    const pullButton = within(bar).getByRole("button", {
      name: "Pull into Workspace 1",
    })
    expect(pullButton).toBeEnabled()

    await user.click(screen.getByRole("button", { name: "Choose stores" }))
    const dialog = await screen.findByRole("dialog", {
      name: "Matches for this pull",
    })
    expect(within(dialog).getByText("Optional")).toBeInTheDocument()
    expect(
      within(dialog).getByText("Used by vendor_api, vendor_app")
    ).toBeInTheDocument()
    await user.click(
      within(dialog).getByLabelText("Target store for source-production")
    )
    await user.click(
      screen.getByRole("option", { name: "target-production (us-east-1)" })
    )
    await user.click(
      within(dialog).getByRole("button", { name: "Save and preview again" })
    )
    const mapping = [
      { source_store: "source-production", target_store_id: "store-target" },
    ]
    await waitFor(() =>
      expect(mockPullWorkflows).toHaveBeenNthCalledWith(
        2,
        expect.objectContaining({
          dry_run: true,
          secret_store_mappings: mapping,
        })
      )
    )
    // The match is kept on screen even though the new preview stops listing it.
    expect(
      await screen.findByText(/Secret stores: 1 of 1 linked/)
    ).toBeInTheDocument()

    await user.click(
      within(bar).getByRole("button", { name: "Pull into Workspace 1" })
    )
    await confirmAction(user)
    await waitFor(() =>
      expect(mockPullWorkflows).toHaveBeenNthCalledWith(
        3,
        expect.objectContaining({ secret_store_mappings: mapping })
      )
    )
  })

  it("keeps a linked store listed while another stays unresolved", async () => {
    const user = userEvent.setup()
    const store = (name: string) => ({
      source_store: name,
      reason: "unresolved" as const,
      message: "No store with this name is authorized for this workspace.",
      candidates: [
        { store_id: "store-target", name: "target-production", region: null },
      ],
      affected_secrets: [
        { secret_name: `${name}_api`, environment: "default", path: name },
      ],
    })
    const preview: PullResult = {
      success: true,
      commit_sha: LATEST_SHA,
      workflows_found: 0,
      workflows_imported: 0,
      diagnostics: [],
      message: "Dry run completed",
      resource_diffs: [],
      secret_store_mapping_requirements: [store("store-a"), store("store-b")],
    }
    mockPullWorkflows.mockResolvedValueOnce(preview).mockResolvedValueOnce({
      ...preview,
      // Linking store-a resolves it, so the backend lists only store-b.
      secret_store_mapping_requirements: [store("store-b")],
    })
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )

    await user.click(screen.getByRole("tab", { name: "Pull" }))
    await user.click(screen.getByRole("button", { name: "Preview" }))
    await user.click(
      await screen.findByRole("button", { name: "Choose stores" })
    )
    const dialog = await screen.findByRole("dialog", {
      name: "Matches for this pull",
    })
    await user.click(within(dialog).getByLabelText("Target store for store-a"))
    await user.click(screen.getByRole("option", { name: "target-production" }))
    await user.click(
      within(dialog).getByRole("button", { name: "Save and preview again" })
    )

    await waitFor(() => expect(mockPullWorkflows).toHaveBeenCalledTimes(2))
    expect(
      await screen.findByText(/Secret stores: 1 of 2 linked/)
    ).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Choose stores" }))
    expect(
      await screen.findByLabelText("Target store for store-a")
    ).toHaveTextContent("target-production")
  })

  it("clears the push preview after a pull", async () => {
    const user = userEvent.setup()
    const preview: PullResult = {
      success: true,
      commit_sha: LATEST_SHA,
      workflows_found: 1,
      workflows_imported: 0,
      diagnostics: [],
      message: "Dry run completed - 1 resource change(s) detected",
      resource_diffs: [
        {
          resource_type: "workflow",
          source_id: "phishing-triage",
          source_path: "workflows/phishing-triage/definition.yml",
          change_type: "modified",
          title: "Phishing triage",
          diff: "@@ -1 +1 @@\n-old\n+new",
        },
      ],
    }
    mockPullWorkflows
      .mockResolvedValueOnce(preview)
      .mockResolvedValueOnce({ ...preview, message: "Imported" })
    renderWithTooltips(
      <GitSyncView
        workspace={setup({ preview: PUSH_PREVIEW })}
        canPush
        canPull
        canManageConnection
      />
    )

    await user.click(screen.getByRole("button", { name: "Preview" }))
    expect(await screen.findByText("Included in this push")).toBeInTheDocument()

    await user.click(screen.getByRole("tab", { name: "Pull" }))
    const pullPanel = screen.getByRole("tabpanel", { name: "Pull" })
    await user.click(within(pullPanel).getByRole("button", { name: "Preview" }))
    const bar = screen.getByRole("group", { name: "Pull actions" })
    await user.click(
      await within(bar).findByRole("button", {
        name: "Pull into Workspace 1",
      })
    )
    await confirmAction(user)
    await waitFor(() => expect(mockPullWorkflows).toHaveBeenCalledTimes(2))

    await user.click(screen.getByRole("tab", { name: "Push" }))
    await waitFor(() =>
      expect(
        screen.queryByText("Included in this push")
      ).not.toBeInTheDocument()
    )
  })

  it("sends leave unlinked as a null store", async () => {
    const user = userEvent.setup()
    const preview: PullResult = {
      success: true,
      commit_sha: LATEST_SHA,
      workflows_found: 0,
      workflows_imported: 0,
      diagnostics: [],
      message: "Dry run completed",
      resource_diffs: [],
      secret_store_mapping_requirements: [
        {
          source_store: "source-production",
          reason: "unresolved",
          message: "No store with this name is authorized for this workspace.",
          candidates: [],
          affected_secrets: [
            { secret_name: "vendor_api", environment: "default", path: "a" },
          ],
        },
      ],
    }
    mockPullWorkflows.mockResolvedValue(preview)
    renderWithTooltips(
      <GitSyncView workspace={setup()} canPush canPull canManageConnection />
    )

    await user.click(screen.getByRole("tab", { name: "Pull" }))
    await user.click(screen.getByRole("button", { name: "Preview" }))
    await user.click(
      await screen.findByRole("button", { name: "Choose stores" })
    )
    const dialog = await screen.findByRole("dialog")
    await user.click(
      within(dialog).getByLabelText("Target store for source-production")
    )
    await user.click(screen.getByRole("option", { name: "Leave unlinked" }))
    await user.click(
      within(dialog).getByRole("button", { name: "Save and preview again" })
    )

    await waitFor(() =>
      expect(mockPullWorkflows).toHaveBeenLastCalledWith(
        expect.objectContaining({
          dry_run: true,
          secret_store_mappings: [
            { source_store: "source-production", target_store_id: null },
          ],
        })
      )
    )
  })
})

it("clears an open push preview when an observed pull imports data", async () => {
  const user = userEvent.setup()
  const workspace = setup({ preview: PUSH_PREVIEW })
  const view = renderWithTooltips(
    <GitSyncView workspace={workspace} canPush canPull canManageConnection />
  )
  await user.click(screen.getByRole("button", { name: "Preview" }))
  expect(await screen.findByText("Included in this push")).toBeInTheDocument()
  mockImportRevision = 1
  view.rerender(
    <TooltipProvider>
      <GitSyncView workspace={workspace} canPush canPull canManageConnection />
    </TooltipProvider>
  )
  await waitFor(() =>
    expect(screen.queryByText("Included in this push")).not.toBeInTheDocument()
  )
})
