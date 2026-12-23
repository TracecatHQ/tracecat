import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Workspace › Secrets",
}

export default function SecretsLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
