import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Library",
}

/** Applies shared metadata and renders the Library route content. */
export default function ResourcesLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
