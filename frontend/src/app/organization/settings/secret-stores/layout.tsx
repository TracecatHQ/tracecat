import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Organization › Secret stores",
}

export default function SecretStoresLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
