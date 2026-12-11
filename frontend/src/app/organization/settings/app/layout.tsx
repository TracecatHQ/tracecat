import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Organization › Application",
}

export default function AppSettingsLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
