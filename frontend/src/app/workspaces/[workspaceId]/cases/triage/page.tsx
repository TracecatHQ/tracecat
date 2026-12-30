import type { Metadata } from "next"
import { TriageSettingsView } from "@/components/cases/triage-settings-view"

export const metadata: Metadata = {
  title: "Triage",
}

export default function TriageSettingsPage() {
  return <TriageSettingsView />
}
