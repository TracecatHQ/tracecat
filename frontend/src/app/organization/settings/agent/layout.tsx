import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Organization › Agent",
}

export default function AgentLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
