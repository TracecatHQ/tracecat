import { render, screen } from "@testing-library/react"
import { ListViewSelect } from "@/components/dashboard/list-controls"
import {
  ListSelectionCheckbox,
  PageFilterBar,
  PageToolbar,
} from "@/components/page-toolbar"

describe("PageFilterBar", () => {
  it("aligns filter controls to the shared gutter with or without selection", () => {
    render(
      <>
        <PageToolbar>
          <button data-testid="search">Search</button>
        </PageToolbar>
        <PageFilterBar>
          <button data-testid="filter">Filter</button>
        </PageFilterBar>
        <PageFilterBar
          selection={{
            selectAll: <ListSelectionCheckbox aria-label="Select all" />,
          }}
        >
          <button data-testid="selected-filter">Filter</button>
        </PageFilterBar>
      </>
    )

    expect(screen.getByTestId("search").parentElement).toHaveClass(
      "pl-3",
      "pr-4"
    )
    expect(screen.getByTestId("search").parentElement).toHaveAttribute(
      "data-page-toolbar"
    )
    expect(screen.getByTestId("filter").parentElement).toHaveClass("pl-1.5")
    expect(
      screen.getByTestId("filter").parentElement?.parentElement
    ).toHaveClass("pl-3", "pr-4")
    expect(
      screen.getByTestId("filter").parentElement?.parentElement
    ).toHaveAttribute("data-page-filter-bar")
    expect(screen.getByTestId("selected-filter").parentElement).toHaveClass(
      "group/filter",
      "flex-1"
    )
    expect(screen.getByTestId("selected-filter").parentElement).not.toHaveClass(
      "pl-1.5"
    )
    expect(screen.getByTestId("selected-filter").parentElement).toHaveAttribute(
      "data-has-selection",
      "true"
    )
  })

  it("aligns selectable view controls with the first data column", () => {
    render(
      <PageFilterBar
        selection={{
          selectAll: <ListSelectionCheckbox aria-label="Select all" />,
        }}
      >
        <ListViewSelect value="folders" onChange={jest.fn()} />
      </PageFilterBar>
    )

    expect(screen.getByRole("combobox", { name: "View" })).toHaveClass(
      "px-2",
      "pl-0",
      "group-data-[has-selection=true]/filter:pl-0"
    )
  })
})
