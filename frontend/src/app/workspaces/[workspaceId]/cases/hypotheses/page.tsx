import type { Metadata } from "next"
import { HypothesisCardsView } from "@/components/cases/hypothesis-cards-view"

export const metadata: Metadata = {
  title: "Hypothesis cards",
}

export default function HypothesisCardsPage() {
  return <HypothesisCardsView />
}
