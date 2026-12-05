import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Resources",
}

/** Applies shared metadata and renders the Resources route content. */
export default function ResourcesLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
