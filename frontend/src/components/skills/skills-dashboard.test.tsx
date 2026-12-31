import { fireEvent, render, screen, within } from "@testing-library/react"
import type { ContentPackRead } from "@/client"
import { SkillsDashboard } from "@/components/skills/skills-dashboard"
import { QueryClient, QueryClientProvider } from "@/lib/query"

const mockHasEntitlement = jest.fn<boolean, [string]>(() => false)
const mockSearchParams = { current: new URLSearchParams() }
const mockUseSkills = jest.fn()
const mockUseSkillDirectoryItems = jest.fn()
const mockUseSkillTagCatalog = jest.fn()
const mockUseAgentPresets = jest.fn()
const mockRouterReplace = jest.fn()
const mockScopeCheck = jest.fn<boolean, [string]>(() => true)
const mockContentPack: { current: ContentPackRead | undefined } = {
  current: undefined,
}
let mockBuiltinFlagOn = true
const mockAppInfo: { current: { ee_multi_tenant: boolean } | undefined } = {
  current: undefined,
}

// No resource is managed by Tracecat in these tests.
// The builtin-content-pack flag is on; app info decides single- vs multi-tenant.
jest.mock("@/hooks/use-feature-flags", () => ({
  useFeatureFlag: () => ({
    isFeatureEnabled: (flag: string) =>
      mockBuiltinFlagOn && flag === "builtin-content-pack",
    isLoading: false,
    hasFeatureData: true,
  }),
}))

jest.mock("@/hooks/use-managed-resources", () => ({
  useManagedResources: () => ({
    managedResources: [],
    detachedCopies: [],
    isLoading: false,
    isManaged: () => false,
    getManaged: () => undefined,
    getDetachedCopy: () => undefined,
  }),
}))
jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn(), replace: mockRouterReplace }),
  usePathname: () => "/workspaces/workspace-1/skills",
  useSearchParams: () => mockSearchParams.current,
}))

jest.mock("@/hooks/use-content-pack", () => ({
  ...jest.requireActual("@/hooks/use-content-pack"),
  useContentPack: () => ({ contentPack: mockContentPack.current }),
}))

jest.mock("@/lib/hooks", () => ({
  ...jest.requireActual("@/lib/hooks"),
  useAppInfo: () => ({ appInfo: mockAppInfo.current }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => mockScopeCheck(scope),
}))

jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: (key: string) => mockHasEntitlement(key),
    isLoading: false,
    hasEntitlementData: true,
  }),
}))

jest.mock("@/hooks/use-agent-presets", () => ({
  useAgentPresets: (...args: unknown[]) => mockUseAgentPresets(...args),
}))

jest.mock("@/hooks/use-skills", () => ({
  useSkills: (...args: unknown[]) => mockUseSkills(...args),
  useDeleteSkill: () => ({
    deleteSkill: jest.fn(),
    deleteSkillPending: false,
  }),
}))

jest.mock("@/hooks/use-skill-folders", () => ({
  useSkillDirectoryItems: (...args: unknown[]) =>
    mockUseSkillDirectoryItems(...args),
  useSkillFolders: () => ({
    folders: [],
    foldersIsLoading: false,
    createFolder: jest.fn(),
    updateFolder: jest.fn(),
    moveFolder: jest.fn(),
    deleteFolder: jest.fn(),
  }),
  useMoveSkill: () => ({
    moveSkill: jest.fn(),
    moveSkillIsPending: false,
  }),
}))

jest.mock("@/hooks/use-skill-tags", () => ({
  useSkillTagCatalog: (...args: unknown[]) => mockUseSkillTagCatalog(...args),
  useSkillTagMutations: () => ({
    addSkillTag: jest.fn(),
    removeSkillTag: jest.fn(),
  }),
}))

const SKILL = {
  id: "skill-1",
  workspace_id: "workspace-1",
  name: "Example skill",
  slug: "example-skill",
  description: null,
  current_version_id: "version-1",
  folder_id: null,
  tags: [{ id: "tag-1", name: "important", ref: "important", color: "#000" }],
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
}

const BUILTIN_SKILL_PACK = {
  connections: [
    {
      id: "okta",
      name: "Okta",
      category: "identity",
      namespace: "tools.okta",
      status: "not_connected",
      auth: [],
    },
  ],
  skills: [
    {
      slug: "example-skill",
      description: "",
      category: "identity",
      connection: "okta",
      tools: [],
      active: false,
    },
  ],
  agents: [],
  workflows: [],
  install: { installed: true, skill_ids: { "example-skill": "skill-1" } },
} as unknown as ContentPackRead

function renderDashboard() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <SkillsDashboard workspaceId="workspace-1" />
    </QueryClientProvider>
  )
}

function lastOptions(mock: jest.Mock): { enabled?: boolean } | undefined {
  const call = mock.mock.calls.at(-1)
  return call?.at(-1) as { enabled?: boolean } | undefined
}

describe("SkillsDashboard entitlement split", () => {
  beforeEach(() => {
    mockBuiltinFlagOn = true
    mockContentPack.current = undefined
    mockAppInfo.current = undefined
    mockRouterReplace.mockReset()
    mockScopeCheck.mockReset()
    mockScopeCheck.mockReturnValue(true)
    mockHasEntitlement.mockReset()
    mockHasEntitlement.mockReturnValue(false)
    mockSearchParams.current = new URLSearchParams()
    mockUseSkills.mockReset()
    mockUseSkills.mockReturnValue({
      skills: [SKILL],
      skillsLoading: false,
      skillsError: null,
    })
    mockUseSkillDirectoryItems.mockReset()
    mockUseSkillDirectoryItems.mockReturnValue({
      directoryItems: [],
      directoryItemsIsLoading: false,
      directoryItemsError: null,
    })
    mockUseSkillTagCatalog.mockReset()
    mockUseSkillTagCatalog.mockReturnValue({
      skillTags: [],
      skillTagsIsLoading: false,
    })
    mockUseAgentPresets.mockReset()
    mockUseAgentPresets.mockReturnValue({
      presets: [
        { id: "agent-1", name: "Triage", skill_ids: ["skill-1"] },
        { id: "agent-empty", name: "Empty", skill_ids: [] },
      ],
      presetsIsLoading: false,
      presetsError: null,
    })
  })

  it("renders a flat list and disables organization queries when unentitled", () => {
    mockSearchParams.current = new URLSearchParams("view=folders&path=/legacy/")

    renderDashboard()

    expect(lastOptions(mockUseSkills)?.enabled).toBe(true)
    expect(lastOptions(mockUseSkillDirectoryItems)?.enabled).toBe(false)
    expect(lastOptions(mockUseSkillTagCatalog)?.enabled).toBe(false)
    expect(screen.getByText("Example skill")).toBeInTheDocument()
    expect(screen.queryByText("important")).not.toBeInTheDocument()
    expect(screen.queryByText("Folders")).not.toBeInTheDocument()
  })

  it("uses the folder directory and skill tags when entitled", () => {
    mockHasEntitlement.mockImplementation((key) => key === "agent_addons")
    mockSearchParams.current = new URLSearchParams("view=folders")
    mockUseSkillDirectoryItems.mockReturnValue({
      directoryItems: [
        {
          id: "folder-1",
          name: "Shared",
          path: "/shared/",
          workspace_id: "workspace-1",
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
          type: "folder",
          num_items: 1,
          num_skills: 1,
        },
        {
          type: "skill",
          ...SKILL,
        },
      ],
      directoryItemsIsLoading: false,
      directoryItemsError: null,
    })
    mockUseSkillTagCatalog.mockReturnValue({
      skillTags: [
        { id: "tag-1", name: "important", ref: "important", color: "#000" },
      ],
      skillTagsIsLoading: false,
    })

    renderDashboard()

    expect(lastOptions(mockUseSkills)?.enabled).toBe(false)
    expect(lastOptions(mockUseSkillDirectoryItems)?.enabled).toBe(true)
    expect(lastOptions(mockUseSkillTagCatalog)?.enabled).toBe(true)
    expect(screen.getByText("Shared")).toBeInTheDocument()
    expect(screen.getByText("important")).toBeInTheDocument()
  })

  it.each([false, true])(
    "keeps selection, links and trailing menus with readiness enabled: %s",
    (readinessEnabled) => {
      mockAppInfo.current = { ee_multi_tenant: !readinessEnabled }
      mockHasEntitlement.mockImplementation((key) => key === "agent_addons")
      mockSearchParams.current = new URLSearchParams("view=folders")
      mockUseSkillDirectoryItems.mockReturnValue({
        directoryItems: [
          {
            ...SKILL,
            id: "folder-1",
            name: "Shared",
            type: "folder",
            path: "/shared/",
            num_items: 1,
            num_skills: 1,
          },
          { ...SKILL, type: "skill" },
        ],
        directoryItemsIsLoading: false,
        directoryItemsError: null,
      })

      renderDashboard()

      const rows = within(
        screen.getByRole("list", { name: "Skills" })
      ).getAllByRole("listitem")
      expect(screen.queryByRole("columnheader")).not.toBeInTheDocument()
      const selectAll = screen.getByRole("checkbox", {
        name: "Select all visible skills",
      })
      const viewTrigger = screen.getByRole("combobox", { name: "View" })
      expect(viewTrigger).toHaveClass("px-2")
      expect(viewTrigger).not.toHaveClass("pl-0")
      expect(selectAll.closest("fieldset")).toBeNull()
      expect(selectAll.parentElement?.nextElementSibling).toHaveAttribute(
        "data-has-selection",
        "true"
      )
      fireEvent.click(selectAll)
      expect(within(rows[1]).getByRole("checkbox")).toBeChecked()
      expect(within(rows[0]).queryByRole("checkbox")).not.toBeInTheDocument()
      expect(rows).toHaveLength(2)
      expect(rows[1]).toHaveClass("pr-4")
      expect(
        within(rows[0]).getByRole("link", { name: /Shared/ })
      ).toHaveAttribute(
        "href",
        "/workspaces/workspace-1/skills?view=folders&path=%2Fshared"
      )
      expect(
        within(rows[1]).getByRole("link", { name: /Example skill/ })
      ).toHaveAttribute("href", "/workspaces/workspace-1/skills/skill-1")
      for (const row of rows) {
        expect(row.lastElementChild).toBe(
          within(row).getByRole("button", { name: "Open menu" })
        )
      }
    }
  )

  it("narrows the list to skills attached to the selected agents", () => {
    mockUseSkills.mockReturnValue({
      skills: [SKILL, { ...SKILL, id: "skill-2", name: "Unattached skill" }],
      skillsLoading: false,
      skillsError: null,
    })
    mockSearchParams.current = new URLSearchParams("agent=agent-1")

    renderDashboard()

    expect(screen.getByText("Example skill")).toBeInTheDocument()
    expect(screen.queryByText("Unattached skill")).not.toBeInTheDocument()
  })

  it("shows the filtered empty state when selected agents have no skills", () => {
    mockSearchParams.current = new URLSearchParams("agent=agent-empty")

    renderDashboard()

    expect(screen.queryByText("Example skill")).not.toBeInTheDocument()
    expect(screen.getByText("No skills found")).toBeInTheDocument()
  })

  it("searches the flat catalog in folder view so nested skills match", () => {
    mockHasEntitlement.mockImplementation((key) => key === "agent_addons")
    mockSearchParams.current = new URLSearchParams(
      "view=folders&path=/&agent=agent-1"
    )
    mockUseSkills.mockReturnValue({
      skills: [{ ...SKILL, folder_id: "folder-1" }],
      skillsLoading: false,
      skillsError: null,
    })

    renderDashboard()

    expect(lastOptions(mockUseSkills)?.enabled).toBe(true)
    expect(lastOptions(mockUseSkillDirectoryItems)?.enabled).toBe(false)
    expect(screen.getByText("Example skill")).toBeInTheDocument()
  })

  it("shows built-in readiness and opens Getting started at the missing connection", () => {
    mockAppInfo.current = { ee_multi_tenant: false }
    mockContentPack.current = BUILTIN_SKILL_PACK

    renderDashboard()

    expect(screen.getByRole("img", { name: "Inactive" })).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Connect Okta" }))
    expect(mockRouterReplace).toHaveBeenCalledWith(
      expect.stringContaining("setup=tools&connect=okta"),
      { scroll: false }
    )
  })

  it("renders skill metadata without a column header band", () => {
    mockAppInfo.current = { ee_multi_tenant: false }
    mockContentPack.current = BUILTIN_SKILL_PACK
    mockHasEntitlement.mockImplementation((key) => key === "agent_addons")
    mockSearchParams.current = new URLSearchParams("view=list")

    renderDashboard()

    const list = screen.getByRole("list", { name: "Skills" })
    const row = within(list).getByRole("listitem")
    expect(
      within(row).getByRole("link", { name: /Example skill/ })
    ).toHaveTextContent("Published")
    expect(within(row).getByText("important")).toBeInTheDocument()
    expect(
      within(row).getByRole("img", { name: "Inactive" })
    ).toBeInTheDocument()
    expect(screen.queryByRole("columnheader")).not.toBeInTheDocument()
  })

  it("keeps the missing connection reason in status accessibility text without connect scopes", () => {
    mockAppInfo.current = { ee_multi_tenant: false }
    mockContentPack.current = BUILTIN_SKILL_PACK
    mockScopeCheck.mockImplementation((scope) => scope !== "secret:update")

    renderDashboard()

    expect(
      screen.getByRole("img", { name: "Inactive · Connect Okta" })
    ).toBeInTheDocument()
    expect(screen.queryByText("Connect Okta")).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Connect Okta" })
    ).not.toBeInTheDocument()
  })

  it("shows no readiness on multi-tenant deployments", () => {
    mockAppInfo.current = { ee_multi_tenant: true }
    mockContentPack.current = BUILTIN_SKILL_PACK
    renderDashboard()
    expect(
      screen.queryByRole("img", { name: "Inactive" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("columnheader", { name: "Readiness" })
    ).not.toBeInTheDocument()
  })

  it("hides readiness columns when the built-in pack flag is off", () => {
    mockBuiltinFlagOn = false
    mockAppInfo.current = { ee_multi_tenant: false }
    mockContentPack.current = BUILTIN_SKILL_PACK

    renderDashboard()

    expect(
      screen.queryByRole("img", { name: "Inactive" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("columnheader", { name: "Readiness" })
    ).not.toBeInTheDocument()
  })
})
