import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Set up",
}

/** Applies shared metadata and renders the onboarding route content. */
export default function OnboardingLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
