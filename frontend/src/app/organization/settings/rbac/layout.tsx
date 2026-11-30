import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Organization › Access control",
}

export default function RbacLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
