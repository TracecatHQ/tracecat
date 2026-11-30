import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Organization › SCIM",
}

export default function ScimLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
