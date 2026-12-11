import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Organization › Domains",
}

export default function DomainsLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
