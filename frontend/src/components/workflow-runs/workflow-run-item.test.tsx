import { render, screen, within } from "@testing-library/react"
import { format } from "date-fns"
import type { WorkflowRunReadMinimal } from "@/client"
import { TooltipProvider } from "@/components/ui/tooltip"
import {
  normalizeRunColumns,
  RUN_COLUMN_IDS,
  type RunColumnId,
  WorkflowRunItem,
  WorkflowRunsColumnHeader,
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

function renderItem(columns?: readonly RunColumnId[], run = RUN) {
  return render(
    <TooltipProvider>
      <WorkflowRunsColumnHeader columns={columns ?? RUN_COLUMN_IDS} />
      <WorkflowRunItem
        run={run}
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
  const start = new Date(RUN.start_time)
  const dateFormat =
    start.getFullYear() === new Date().getFullYear()
      ? "MMM d, HH:mm"
      : "MMM d, yyyy"
  const started = format(start, dateFormat)

  it("shows every optional column by default", () => {
    renderItem()

    expect(screen.getByText("Triage alert")).toBeInTheDocument()
    expect(screen.getByText("@triage")).toBeInTheDocument()
    expect(screen.getByText("Webhook")).toBeInTheDocument()
    const header = screen.getByText("Workflow").parentElement
    const link = screen.getByRole("link")
    expect(link).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/workflows/wf_abc/executions/exec_1"
    )
    expect(header).toHaveTextContent("WorkflowTriggerDurationStartedEnded")
    expect(link).toHaveTextContent(`Triage alert@triageWebhook1m 30s${started}`)
    expect(within(link).queryByRole("checkbox")).not.toBeInTheDocument()
    expect(within(link).queryByRole("button")).not.toBeInTheDocument()
  })

  it("hides the columns left out of the display picker", () => {
    renderItem(["start_time"])

    expect(screen.getByText("Triage alert")).toBeInTheDocument()
    expect(screen.queryByText("@triage")).not.toBeInTheDocument()
    expect(screen.queryByText("Webhook")).not.toBeInTheDocument()
    expect(screen.getByText("Workflow").parentElement).toHaveTextContent(
      "WorkflowStarted"
    )
    expect(screen.queryByText("Trigger")).not.toBeInTheDocument()
    expect(screen.queryByText("Duration")).not.toBeInTheDocument()
    expect(screen.queryByText("Ended")).not.toBeInTheDocument()
    expect(screen.queryByText("1m 30s")).not.toBeInTheDocument()
    expect(screen.getByText(started)).toBeInTheDocument()
  })

  it("keeps the duration cell in place for an open run", () => {
    renderItem(["duration", "close_time"], {
      ...RUN,
      status: "RUNNING",
      close_time: null,
    })

    expect(screen.getByRole("link")).toHaveTextContent("Triage alert—Open")
    expect(screen.getByRole("img", { name: "Running" })).toBeInTheDocument()
  })

  it("aligns the first run content after the selection track", () => {
    renderItem()

    const header = screen.getByText("Workflow")
    const row = screen.getByRole("link")
    const checkbox = screen.getByRole("checkbox", {
      name: `Select run ${RUN.id}`,
    })

    expect(header).toHaveClass("pl-[30px]")
    expect(header.parentElement).toHaveClass("pr-4")
    expect(row.firstElementChild).toHaveClass("pl-7")
    expect(row).toHaveClass("pr-4")
    expect(checkbox.closest("div.absolute")).toHaveClass("left-3")
    expect(
      screen.getByRole("button", { name: "Open run actions" })
    ).toHaveClass("right-4")
    expect(header.parentElement?.style.gridTemplateColumns).toBe(
      row.style.gridTemplateColumns
    )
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
