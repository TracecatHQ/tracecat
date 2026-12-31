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

  it("keeps horizontal padding on the View dropdown in selectable lists", () => {
    render(
      <PageFilterBar
        selection={{
          selectAll: <ListSelectionCheckbox aria-label="Select all" />,
        }}
      >
        <ListViewSelect value="folders" onChange={jest.fn()} />
      </PageFilterBar>
    )

    const viewTrigger = screen.getByRole("combobox", { name: "View" })
    expect(viewTrigger).toHaveClass("px-2")
    expect(viewTrigger).not.toHaveClass("pl-0")
    expect(viewTrigger).not.toHaveClass(
      "group-data-[has-selection=true]/filter:pl-0"
    )
  })

  it("renders greyscale checkboxes and hides hover-only row checkboxes until hovered or checked", () => {
    render(
      <>
        <ListSelectionCheckbox aria-label="Select all" checked={false} />
        <ListSelectionCheckbox
          aria-label="Select item"
          showOnHover
          checked={false}
        />
        <ListSelectionCheckbox
          aria-label="Select checked item"
          showOnHover
          checked
        />
      </>
    )

    const selectAll = screen.getByRole("checkbox", { name: "Select all" })
    expect(selectAll).toHaveClass("border-muted-foreground/40")
    expect(selectAll).not.toHaveClass("opacity-0")

    const rowUnchecked = screen.getByRole("checkbox", { name: "Select item" })
    expect(rowUnchecked).toHaveClass(
      "border-muted-foreground/40",
      "opacity-0",
      "group-hover/item:opacity-100"
    )

    const rowChecked = screen.getByRole("checkbox", {
      name: "Select checked item",
    })
    expect(rowChecked).toHaveClass("border-muted-foreground/40")
    expect(rowChecked).not.toHaveClass("opacity-0")
  })
})
