import { fireEvent, render, screen } from "@testing-library/react"
import * as React from "react"
import type { AppSidebarWidthMode } from "./app-sidebar-width"

type AppSidebarWidthModule = typeof import("./app-sidebar-width")

const stableReact = React

jest.mock("@/components/ui/sidebar", () => ({
  useSidebar: () => ({
    open: true,
    setOpen: jest.fn(),
    toggleSidebar: jest.fn(),
  }),
}))

function loadWidthModule(): AppSidebarWidthModule {
  jest.doMock("react", () => stableReact)
  return require("./app-sidebar-width") as AppSidebarWidthModule
}

function createHarness(widthModule: AppSidebarWidthModule) {
  const { AppSidebarResizeHandle, useAppSidebarStyle } = widthModule

  return function WidthHarness({ mode }: { mode: AppSidebarWidthMode }) {
    const style = useAppSidebarStyle()
    return (
      <div style={style}>
        <output data-testid="sidebar-width">{style["--sidebar-width"]}</output>
        <AppSidebarResizeHandle mode={mode} />
      </div>
    )
  }
}

function dragHandle() {
  const handle = screen.getByRole("button", { name: "Resize or close panel" })
  fireEvent.pointerDown(handle, {
    button: 0,
    clientX: 100,
    pointerId: 1,
  })
  fireEvent.pointerMove(handle, {
    button: 0,
    clientX: 1100,
    pointerId: 1,
  })
  fireEvent.pointerUp(handle, {
    button: 0,
    clientX: 1100,
    pointerId: 1,
  })
}

beforeEach(() => {
  jest.resetModules()
  localStorage.clear()

  if (typeof window.PointerEvent !== "function") {
    Object.defineProperty(window, "PointerEvent", {
      configurable: true,
      value: class extends MouseEvent {
        readonly pointerId: number

        constructor(type: string, init: PointerEventInit = {}) {
          super(type, init)
          this.pointerId = init.pointerId ?? 0
        }
      },
    })
  }
  if (typeof HTMLElement.prototype.setPointerCapture !== "function") {
    Object.defineProperty(HTMLElement.prototype, "setPointerCapture", {
      configurable: true,
      value: jest.fn(),
    })
  }
  if (typeof HTMLElement.prototype.hasPointerCapture !== "function") {
    Object.defineProperty(HTMLElement.prototype, "hasPointerCapture", {
      configurable: true,
      value: jest.fn(() => false),
    })
  }
  if (typeof HTMLElement.prototype.releasePointerCapture !== "function") {
    Object.defineProperty(HTMLElement.prototype, "releasePointerCapture", {
      configurable: true,
      value: jest.fn(),
    })
  }
})

describe("app sidebar width modes", () => {
  it("clamps and persists pages mode width", () => {
    const widthModule = loadWidthModule()
    const Harness = createHarness(widthModule)
    render(<Harness mode="pages" />)

    dragHandle()

    expect(screen.getByTestId("sidebar-width")).toHaveTextContent("416px")
    expect(localStorage.getItem("tracecat:app-sidebar-width")).toBe("416")
  })

  it("clamps and persists list mode without changing the pages width", () => {
    const widthModule = loadWidthModule()
    const Harness = createHarness(widthModule)
    render(<Harness mode="list" />)

    dragHandle()

    expect(screen.getByTestId("sidebar-width")).toHaveTextContent("560px")
    expect(localStorage.getItem("tracecat:app-sidebar-width:list")).toBe("560")
    expect(localStorage.getItem("tracecat:app-sidebar-width")).toBeNull()
  })

  it("switches between each mode's stored width", () => {
    localStorage.setItem("tracecat:app-sidebar-width", "300")
    localStorage.setItem("tracecat:app-sidebar-width:list", "500")
    const widthModule = loadWidthModule()
    const Harness = createHarness(widthModule)
    const view = render(<Harness mode="list" />)

    expect(screen.getByTestId("sidebar-width")).toHaveTextContent("500px")

    view.rerender(<Harness mode="pages" />)

    expect(screen.getByTestId("sidebar-width")).toHaveTextContent("300px")
  })

  it("clamps a legacy pages width of 640px", () => {
    localStorage.setItem("tracecat:app-sidebar-width", "640")
    const widthModule = loadWidthModule()
    const Harness = createHarness(widthModule)

    render(<Harness mode="pages" />)

    expect(screen.getByTestId("sidebar-width")).toHaveTextContent("416px")
  })
})
