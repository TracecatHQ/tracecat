import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Task actions",
}

export default function TaskActionsLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
