import type { Metadata } from "next"
import { WorkflowRunsLayout } from "@/components/workflow-runs/workflow-runs-layout"

export const metadata: Metadata = {
  title: "Response runs",
}

export default function ResponseRunsPage() {
  return <WorkflowRunsLayout fromCaseTask />
}
