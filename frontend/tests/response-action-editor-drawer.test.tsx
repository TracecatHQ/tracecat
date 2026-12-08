import { fireEvent, render, screen } from "@testing-library/react"
import type { ResponseActionRead } from "@/client"
import { ResponseActionEditorDrawer } from "@/components/response-actions/response-action-editor-drawer"

jest.mock("@/components/response-actions/response-action-agent-dialog", () => ({
  ResponseActionAgentDialog: () => <div>agent dialog</div>,
}))
jest.mock(
  "@/components/response-actions/response-action-inputs-dialog",
  () => ({
    ResponseActionInputsDialog: () => <div>inputs dialog</div>,
  })
)
jest.mock("@/components/response-actions/response-action-call-dialog", () => ({
  ResponseActionCallDialog: ({ kind }: { kind: string }) => (
    <div>{kind} dialog</div>
  ),
}))
jest.mock(
  "@/components/response-actions/response-action-details-dialog",
  () => ({
    ResponseActionDetailsDialog: () => <div>details dialog</div>,
  })
)
jest.mock("@/components/response-actions/response-action-icon-dialog", () => ({
  ResponseActionIconDialog: () => <div>icon dialog</div>,
}))

const AGENT: ResponseActionRead = {
  id: "ra-1",
  ref: "isolate_host",
  kind: "agent",
  title: "Isolate host",
  agent: "edr-operator",
  agent_name: "EDR operator",
  prompt: "Isolate ${{ TRIGGER.host_id }}",
  check: { action_name: "core.http_request", args: { url: "x" } },
  revert: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
}

function renderDrawer(
  responseAction: ResponseActionRead | null,
  canManage = true
) {
  return render(
    <ResponseActionEditorDrawer
      responseAction={responseAction}
      canManage={canManage}
      onClose={jest.fn()}
    />
  )
}

describe("ResponseActionEditorDrawer", () => {
  it("shows the run, check and revert of a response action", () => {
    renderDrawer(AGENT)
    expect(screen.getByText("EDR operator")).toBeInTheDocument()
    expect(
      screen.getByText("Isolate ${{ TRIGGER.host_id }}")
    ).toBeInTheDocument()
    expect(screen.getByText("core.http_request")).toBeInTheDocument()
    expect(screen.getByText("1 input")).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Add revert" })
    ).toBeInTheDocument()
  })

  it("opens the editor for each part", () => {
    renderDrawer(AGENT)
    fireEvent.click(screen.getByRole("button", { name: "Edit agent" }))
    expect(screen.getByText("agent dialog")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Edit check" }))
    expect(screen.getByText("check dialog")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Add revert" }))
    expect(screen.getByText("revert dialog")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Edit details" }))
    expect(screen.getByText("details dialog")).toBeInTheDocument()
  })

  it("edits the inputs of a workflow and offers its icon", () => {
    renderDrawer({
      ...AGENT,
      kind: "workflow",
      agent: null,
      agent_name: null,
      prompt: null,
      workflow_id: "wf-1",
      workflow_alias: "isolate",
    })
    fireEvent.click(screen.getByRole("button", { name: "Edit inputs" }))
    expect(screen.getByText("inputs dialog")).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Edit icon" })
    ).toBeInTheDocument()
  })

  it("is read-only without permission to manage", () => {
    renderDrawer(AGENT, false)
    expect(screen.getByText("EDR operator")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Edit agent" })).toBeNull()
    expect(screen.queryByRole("button", { name: "Add revert" })).toBeNull()
    expect(screen.queryByRole("button", { name: "Edit details" })).toBeNull()
  })

  it("drops the open editor when the drawer closes", () => {
    const { rerender } = renderDrawer(AGENT)
    fireEvent.click(screen.getByRole("button", { name: "Edit check" }))
    const props = { canManage: true, onClose: jest.fn() }
    rerender(<ResponseActionEditorDrawer responseAction={null} {...props} />)
    rerender(
      <ResponseActionEditorDrawer
        responseAction={{ ...AGENT, id: "ra-2" }}
        {...props}
      />
    )
    expect(screen.queryByText("check dialog")).toBeNull()

    fireEvent.click(screen.getByRole("button", { name: "Edit check" }))
    rerender(<ResponseActionEditorDrawer responseAction={null} {...props} />)
    rerender(
      <ResponseActionEditorDrawer
        responseAction={{ ...AGENT, id: "ra-2" }}
        {...props}
      />
    )
    expect(screen.queryByText("check dialog")).toBeNull()
  })

  it("renders nothing while closed", () => {
    renderDrawer(null)
    expect(screen.queryByText("Run")).toBeNull()
  })
})
