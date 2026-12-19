import { fireEvent, render, screen } from "@testing-library/react"
import type { TableRead, TableReadMinimal } from "@/client"
import {
  type TablesFolderFilter,
  TablesPanel,
  type TablesSortDirection,
  type TablesSortField,
} from "@/components/sidebar/tables-panel"
import { SidebarProvider } from "@/components/ui/sidebar"

let pathname = "/workspaces/workspace-1/tables"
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
})
