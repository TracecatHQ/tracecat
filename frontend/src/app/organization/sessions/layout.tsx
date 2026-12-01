import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Organization › Sessions",
}

export default function SessionsLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
