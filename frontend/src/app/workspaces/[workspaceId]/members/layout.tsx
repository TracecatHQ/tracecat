import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Workspace › Members",
}

export default function MembersLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
