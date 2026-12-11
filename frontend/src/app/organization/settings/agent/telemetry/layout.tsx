import type { Metadata } from "next"

export const metadata: Metadata = {
  title: "Organization › Telemetry",
}

export default function AgentTelemetryLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return children
}
