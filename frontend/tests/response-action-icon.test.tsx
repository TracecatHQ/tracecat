import { render } from "@testing-library/react"
import {
  formatResponseActionIcon,
  parseResponseActionIcon,
  ResponseActionIcon,
} from "@/components/response-actions/response-action-icon"

jest.mock("@/components/dynamic-lucide-icon", () => ({
  DynamicLucideIcon: ({ name }: { name: string }) => (
    <svg data-testid={`lucide-${name}`} />
  ),
}))

jest.mock("@/components/icons", () => ({
  getIcon: (key: string) => <span data-testid={`registry-${key}`} />,
}))

describe("ResponseActionIcon", () => {
  it("round-trips lucide and logo values and rejects anything else", () => {
    expect(parseResponseActionIcon("lucide:shield-check")).toEqual({
      kind: "lucide",
      name: "shield-check",
    })
    expect(
      formatResponseActionIcon({ kind: "logo", name: "tools.slack" })
    ).toBe("logo:tools.slack")
    expect(parseResponseActionIcon("shield")).toBeNull()
    expect(parseResponseActionIcon(null)).toBeNull()
  })

  it("uses the registry icon for an action, whatever custom icon is stored", () => {
    const { getByTestId } = render(
      <ResponseActionIcon
        responseAction={{
          kind: "action",
          action_name: "core.transform.reshape",
          icon: "lucide:zap",
        }}
      />
    )
    expect(getByTestId("registry-core.transform.reshape")).toBeInTheDocument()
  })

  it("renders a workflow's lucide icon in its hex color", () => {
    const { getByTestId } = render(
      <ResponseActionIcon
        responseAction={{
          kind: "workflow",
          icon: "lucide:shield-check",
          icon_color: "#ef4444",
        }}
      />
    )
    const glyph = getByTestId("lucide-shield-check")
    expect(glyph.parentElement).toHaveStyle({ color: "#ef4444" })
  })

  it("renders a workflow's logo and nothing when no icon is set", () => {
    const logo = render(
      <ResponseActionIcon
        responseAction={{ kind: "workflow", icon: "logo:tools.slack" }}
      />
    )
    expect(logo.getByTestId("registry-tools.slack")).toBeInTheDocument()

    const empty = render(
      <ResponseActionIcon responseAction={{ kind: "workflow" }} />
    )
    expect(empty.container).toBeEmptyDOMElement()
  })
})
