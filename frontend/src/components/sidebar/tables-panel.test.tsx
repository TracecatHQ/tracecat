import { fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { TableFolderRead, TableRead, TableReadMinimal } from "@/client"
import {
  type TablesFolderFilter,
  TablesPanel,
  type TablesSortDirection,
  type TablesSortField,
} from "@/components/sidebar/tables-panel"
import { SidebarProvider } from "@/components/ui/sidebar"

let pathname = "/workspaces/workspace-1/tables"
let mockFolders: TableFolderRead[] = []
const mockDeleteFolder = jest.fn()
let listTablesResult: {
  tables: TableReadMinimal[] | undefined
  tablesIsLoading: boolean
  tablesError: Error | null
} = {
  tables: [],
  tablesIsLoading: false,
  tablesError: null,
}
let tableDetailsById: Record<
  string,
  {
    table: TableRead | undefined
    tableIsLoading: boolean
    tableError: Error | null
    refetchTable: jest.Mock
  }
> = {}

jest.mock("@/hooks/use-table-folders", () => ({
  useTableFolders: () => ({
    folders: mockFolders,
    deleteFolder: mockDeleteFolder,
  }),
}))

jest.mock("@/components/tables/table-folder-dialogs", () => ({
  TableFolderRenameDialog: ({
    folder,
    onOpenChange,
  }: {
    folder: { name: string }
    onOpenChange: (open: boolean) => void
  }) => (
    <div data-testid="folder-rename-dialog">
      {folder.name}
      <button type="button" onClick={() => onOpenChange(false)}>
        Close rename dialog
      </button>
    </div>
  ),
  TableFolderMoveDialog: ({
    folder,
    onOpenChange,
  }: {
    folder: { name: string }
    onOpenChange: (open: boolean) => void
  }) => (
    <div data-testid="folder-move-dialog">
      {folder.name}
      <button type="button" onClick={() => onOpenChange(false)}>
        Close move dialog
      </button>
    </div>
  ),
  TableMoveDialog: ({ table }: { table: { name: string } }) => (
    <div data-testid="table-move-dialog">{table.name}</div>
  ),
}))

jest.mock("@/components/folder-not-empty-dialog", () => ({
  FolderNotEmptyDialog: ({
    open,
    folderName,
    onOpenChange,
  }: {
    open: boolean
    folderName: string
    onOpenChange: (open: boolean) => void
  }) =>
    open ? (
      <div data-testid="folder-not-empty-dialog">
        {folderName}
        <button type="button" onClick={() => onOpenChange(false)}>
          Close not-empty dialog
        </button>
      </div>
    ) : null,
}))

jest.mock("next/navigation", () => ({
  usePathname: () => pathname,
}))

jest.mock("@/lib/hooks", () => ({
  useListTables: () => listTablesResult,
  useGetTable: ({ tableId }: { tableId: string }) =>
    tableDetailsById[tableId] ?? {
      table: undefined,
      tableIsLoading: false,
      tableError: null,
      refetchTable: jest.fn(),
    },
}))

beforeAll(() => {
  window.matchMedia = jest.fn().mockReturnValue({
    matches: false,
    addEventListener: jest.fn(),
    removeEventListener: jest.fn(),
  })
})

beforeEach(() => {
  pathname = "/workspaces/workspace-1/tables"
  mockFolders = []
  mockDeleteFolder.mockReset()
  mockDeleteFolder.mockResolvedValue(undefined)
  listTablesResult = {
    tables: [
      {
        id: "tbl-2",
        name: "indicators",
        folder_id: null,
        column_count: 3,
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      },
      {
        id: "tbl-1",
        name: "allowlist",
        folder_id: null,
        column_count: 1,
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      },
    ],
    tablesIsLoading: false,
    tablesError: null,
  }
  tableDetailsById = {
    "tbl-2": {
      table: {
        id: "tbl-2",
        name: "indicators",
        columns: [
          { id: "col-1", name: "ip_address", type: "TEXT" },
          { id: "col-2", name: "confidence", type: "INTEGER" },
          { id: "col-3", name: "metadata", type: "JSONB" },
        ],
      },
      tableIsLoading: false,
      tableError: null,
      refetchTable: jest.fn(),
    },
  }
})

function renderPanel(props?: {
  sortField?: TablesSortField
  sortDirection?: TablesSortDirection
  folderFilter?: TablesFolderFilter
}) {
  return render(
    <SidebarProvider>
      <TablesPanel
        workspaceId="workspace-1"
        basePath="/workspaces/workspace-1"
        {...props}
      />
    </SidebarProvider>
  )
}

function makeFolder(id: string, name: string, path: string): TableFolderRead {
  return {
    id,
    name,
    path,
    workspace_id: "workspace-1",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  }
}

function setFolderTreeFixtures() {
  mockFolders = [
    makeFolder("folder-intel", "intel", "/intel/"),
    makeFolder("folder-feeds", "feeds", "/intel/feeds/"),
  ]
  listTablesResult = {
    tables: [
      {
        id: "tbl-iocs",
        name: "iocs",
        folder_id: "folder-intel",
        column_count: 2,
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      },
      {
        id: "tbl-allowlist",
        name: "allowlist",
        folder_id: null,
        column_count: 1,
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      },
    ],
    tablesIsLoading: false,
    tablesError: null,
  }
}

describe("TablesPanel", () => {
  it("renders tables sorted by name, collapsed by default, with column counts", () => {
    renderPanel()

    const links = screen.getAllByRole("link")
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "/workspaces/workspace-1/tables/tbl-1",
      "/workspaces/workspace-1/tables/tbl-2",
    ])
    expect(screen.getByText("1 col")).toBeInTheDocument()
    expect(screen.getByText("3 cols")).toBeInTheDocument()
    expect(screen.queryByText("ip_address")).toBeNull()
  })

  it("expands a table accordion to show its columns and SQL types", () => {
    renderPanel()

    const toggle = screen.getByRole("button", {
      name: "Toggle indicators columns",
    })
    expect(toggle).toHaveAttribute("aria-expanded", "false")

    fireEvent.click(toggle)

    expect(toggle).toHaveAttribute("aria-expanded", "true")
    expect(screen.getByText("ip_address")).toBeInTheDocument()
    expect(screen.getByText("Text")).toBeInTheDocument()
    expect(screen.getByText("confidence")).toBeInTheDocument()
    expect(screen.getByText("Integer")).toBeInTheDocument()
    expect(screen.getByText("metadata")).toBeInTheDocument()
    expect(screen.getByText("JSON")).toBeInTheDocument()

    fireEvent.click(toggle)
    expect(toggle).toHaveAttribute("aria-expanded", "false")
    expect(screen.queryByText("ip_address")).toBeNull()
  })

  it("highlights the active table route", () => {
    pathname = "/workspaces/workspace-1/tables/tbl-2"

    renderPanel()

    expect(screen.getByRole("link", { name: /indicators/ })).toHaveAttribute(
      "data-active",
      "true"
    )
    expect(screen.getByRole("link", { name: /allowlist/ })).toHaveAttribute(
      "data-active",
      "false"
    )
  })

  it("shows empty state when there are no tables", () => {
    listTablesResult = {
      tables: [],
      tablesIsLoading: false,
      tablesError: null,
    }

    renderPanel()

    expect(screen.getByText("No tables yet.")).toBeInTheDocument()
  })

  it("filters tables by search query and clears search", () => {
    renderPanel()

    const searchInput = screen.getByRole("textbox", { name: "Search tables" })
    fireEvent.change(searchInput, { target: { value: "ind" } })

    expect(screen.getAllByRole("link")).toHaveLength(1)
    expect(screen.getByRole("link", { name: /indicators/ })).toBeInTheDocument()

    fireEvent.change(searchInput, { target: { value: "nonexistent" } })
    expect(
      screen.getByText("No tables match these filters.")
    ).toBeInTheDocument()

    fireEvent.click(screen.getByRole("button", { name: "Clear table search" }))
    expect(screen.getAllByRole("link")).toHaveLength(2)
  })

  it("supports sort direction and folder filtering", () => {
    mockFolders = [makeFolder("folder-1", "folder-1", "/folder-1/")]
    listTablesResult = {
      tables: [
        {
          id: "tbl-2",
          name: "indicators",
          folder_id: "folder-1",
          column_count: 3,
          created_at: "2026-01-02T00:00:00Z",
          updated_at: "2026-01-02T00:00:00Z",
        },
        {
          id: "tbl-1",
          name: "allowlist",
          folder_id: null,
          column_count: 1,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        },
      ],
      tablesIsLoading: false,
      tablesError: null,
    }

    const { unmount } = renderPanel({
      sortField: "name",
      sortDirection: "desc",
    })
    fireEvent.click(
      screen.getByRole("button", { name: "Toggle folder-1 folder" })
    )
    expect(
      screen.getAllByRole("link").map((link) => link.getAttribute("href"))
    ).toEqual([
      "/workspaces/workspace-1/tables/tbl-2",
      "/workspaces/workspace-1/tables/tbl-1",
    ])
    unmount()

    renderPanel({ folderFilter: "folder-1" })
    expect(
      screen.getAllByRole("link").map((link) => link.getAttribute("href"))
    ).toEqual(["/workspaces/workspace-1/tables/tbl-2"])
  })

  it("renders folders before root tables and expands nested folders", () => {
    setFolderTreeFixtures()
    renderPanel()

    const intelToggle = screen.getByRole("button", {
      name: "Toggle intel folder",
    })
    const allowlist = screen.getByRole("link", { name: /allowlist/ })
    expect(intelToggle.compareDocumentPosition(allowlist)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING
    )
    expect(screen.getByText("1 table")).toBeInTheDocument()
    expect(screen.queryByRole("link", { name: /iocs/ })).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Toggle feeds folder" })
    ).not.toBeInTheDocument()

    fireEvent.click(intelToggle)

    expect(screen.getByRole("link", { name: /iocs/ })).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Toggle feeds folder" })
    ).toBeInTheDocument()
  })

  it("expands folders containing the active table route", () => {
    mockFolders = [
      makeFolder("folder-intel", "intel", "/intel/"),
      makeFolder("folder-feeds", "feeds", "/intel/feeds/"),
    ]
    listTablesResult = {
      tables: [
        {
          id: "tbl-nested",
          name: "nested_table",
          folder_id: "folder-feeds",
          column_count: 1,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        },
      ],
      tablesIsLoading: false,
      tablesError: null,
    }
    pathname = "/workspaces/workspace-1/tables/tbl-nested"

    renderPanel()

    expect(
      screen.getByRole("button", { name: "Toggle intel folder" })
    ).toHaveAttribute("aria-expanded", "true")
    expect(
      screen.getByRole("button", { name: "Toggle feeds folder" })
    ).toHaveAttribute("aria-expanded", "true")
    expect(screen.getByRole("link", { name: /nested_table/ })).toHaveAttribute(
      "data-active",
      "true"
    )
  })

  it("shows a flat table list while searching", () => {
    setFolderTreeFixtures()
    renderPanel()

    fireEvent.change(screen.getByRole("textbox", { name: "Search tables" }), {
      target: { value: "ioc" },
    })

    expect(screen.getByRole("link", { name: /iocs/ })).toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: /allowlist/ })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Toggle intel folder" })
    ).not.toBeInTheDocument()
  })

  it("manages folders from the row menu", async () => {
    setFolderTreeFixtures()
    renderPanel()
    const user = userEvent.setup()

    fireEvent.click(screen.getByRole("button", { name: "Toggle intel folder" }))
    await user.click(
      screen.getByRole("button", { name: "Open intel folder menu" })
    )

    expect(
      screen.getByRole("menuitem", { name: "Copy folder ID" })
    ).toBeInTheDocument()
    expect(
      screen.getByRole("menuitem", { name: "Rename folder" })
    ).toBeInTheDocument()
    expect(
      screen.getByRole("menuitem", { name: "Move folder" })
    ).toBeInTheDocument()
    await user.click(screen.getByRole("menuitem", { name: "Delete folder" }))

    expect(screen.getByTestId("folder-not-empty-dialog")).toHaveTextContent(
      "intel"
    )
    expect(mockDeleteFolder).not.toHaveBeenCalled()
    await user.click(
      screen.getByRole("button", { name: "Close not-empty dialog" })
    )

    await user.click(
      screen.getByRole("button", { name: "Open intel folder menu" })
    )
    await user.click(screen.getByRole("menuitem", { name: "Move folder" }))
    expect(screen.getByTestId("folder-move-dialog")).toHaveTextContent("intel")
    await user.click(screen.getByRole("button", { name: "Close move dialog" }))

    await user.click(
      screen.getByRole("button", { name: "Open intel folder menu" })
    )
    await user.click(screen.getByRole("menuitem", { name: "Rename folder" }))
    expect(screen.getByTestId("folder-rename-dialog")).toHaveTextContent(
      "intel"
    )
    await user.click(
      screen.getByRole("button", { name: "Close rename dialog" })
    )

    await user.click(
      screen.getByRole("button", { name: "Open feeds folder menu" })
    )
    await user.click(screen.getByRole("menuitem", { name: "Delete folder" }))
    expect(mockDeleteFolder).toHaveBeenCalledWith({ folderId: "folder-feeds" })
  })
})
