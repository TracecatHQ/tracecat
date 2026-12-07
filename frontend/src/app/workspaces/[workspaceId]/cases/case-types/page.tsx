import type { Metadata } from "next"
import { CaseTypesView } from "@/components/cases/case-types-view"

export const metadata: Metadata = {
  title: "Case types",
}

export default function CasesCaseTypesPage() {
  return <CaseTypesView />
}
