import { render, screen } from "@testing-library/react"
import type { WorkflowRunReadMinimal } from "@/client"
import { TooltipProvider } from "@/components/ui/tooltip"
import {
  normalizeRunColumns,
  type RunColumnId,
  WorkflowRunItem,
} from "@/components/workflow-runs/workflow-run-item"

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn() }),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

const RUN = {
  id: "wf_abc/exec_1",
  run_id: "run-1",
  status: "FAILED",
  workflow_id: "wf_abc",
  workflow_title: "Triage alert",
  workflow_alias: "triage",
  trigger_type: "webhook",
  start_time: "2026-01-01T00:00:00Z",
  close_time: "2026-01-01T00:01:30Z",
  execution_time: "2026-01-01T00:00:00Z",
  history_length: 10,
} as unknown as WorkflowRunReadMinimal

function renderItem(columns?: readonly RunColumnId[]) {
  return render(
    <TooltipProvider>
      <WorkflowRunItem
        run={RUN}
        checked={false}
        onCheckedChange={jest.fn()}
        onCancel={jest.fn()}
        onTerminate={jest.fn()}
        onReset={jest.fn()}
        columns={columns}
      />
    </TooltipProvider>
  )
}

describe("WorkflowRunItem", () => {
  it("shows every optional column by default", () => {
    renderItem()

    expect(screen.getByText("Triage alert")).toBeInTheDocument()
    expect(screen.getByText("@triage")).toBeInTheDocument()
    expect(screen.getByText("Webhook")).toBeInTheDocument()
  })

  it("hides the columns left out of the display picker", () => {
    renderItem(["start_time"])

    expect(screen.getByText("Triage alert")).toBeInTheDocument()
    expect(screen.queryByText("@triage")).not.toBeInTheDocument()
    expect(screen.queryByText("Webhook")).not.toBeInTheDocument()
  })
})

describe("normalizeRunColumns", () => {
  it("defaults to all columns and drops unknown ones in display order", () => {
    expect(normalizeRunColumns(null)).toEqual([
      "alias",
      "trigger",
      "start_time",
      "close_time",
      "duration",
    ])
    expect(normalizeRunColumns(["duration", "bogus", "alias"])).toEqual([
      "alias",
      "duration",
    ])
  })
})
