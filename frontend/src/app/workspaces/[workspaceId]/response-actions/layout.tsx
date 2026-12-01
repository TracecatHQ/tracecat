import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Response actions",
}

export default function ResponseActionsLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
