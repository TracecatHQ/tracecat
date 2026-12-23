import { render, screen } from "@testing-library/react"
import type { NativeTunnelEnrollment } from "@/client"
import {
  parseTunnelTargets,
  SiteAgentInstallDialog,
  WorkspaceTunnels,
} from "@/components/tunnels/workspace-tunnels"
import { TooltipProvider } from "@/components/ui/tooltip"

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))
jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => true,
}))
jest.mock("@/hooks/use-entitlements", () => ({
  useEntitlements: () => ({
    hasEntitlement: () => true,
    isLoading: false,
    hasEntitlementData: true,
  }),
}))
jest.mock("@/hooks/use-tunnels", () => ({
  useTunnels: () => ({
    tunnels: [],
    isLoading: false,
    error: null,
    updateTunnel: jest.fn(),
    deleteTunnel: jest.fn(),
    deletePending: false,
    issueGatewayKey: jest.fn(),
    issueGatewayKeyPending: false,
    issueEnrollCode: jest.fn(),
    issueEnrollCodePending: false,
  }),
  useTunnelAvailability: () => ({
    available: false,
    provider: "native",
    reason:
      "Native tunnels require TRACECAT__TUNNEL_PUBLIC_HOST, the host site agents dial",
  }),
  useTunnelDetail: () => ({ data: undefined, isLoading: false }),
  useTunnelStatus: () => ({ data: undefined, isLoading: false, error: null }),
}))

describe("parseTunnelTargets", () => {
  it("parses one host per line with one or more ports", () => {
    expect(
      parseTunnelTargets("splunk.internal:8089\n\n 10.20.0.15:443, 8443 \n")
    ).toEqual([
      { host: "splunk.internal", ports: [8089] },
      { host: "10.20.0.15", ports: [443, 8443] },
    ])
  })

  it("rejects lines without a port", () => {
    expect(() => parseTunnelTargets("splunk.internal")).toThrow("Line 1")
  })

  it("rejects out-of-range ports", () => {
    expect(() => parseTunnelTargets("a:1\nb:70000")).toThrow(
      "Line 2: ports must be between 1 and 65535"
    )
  })

  it("requires at least one target", () => {
    expect(() => parseTunnelTargets("  \n")).toThrow("Add at least one target")
  })
})

describe("SiteAgentInstallDialog", () => {
  const enrollment: NativeTunnelEnrollment = {
    tunnel_id: "7f3c9a2e-1b4d-4c8e-9f21-5a6b7c8d9e0f",
    enroll_code: "TT-ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    enroll_code_expires_at: "2026-12-08T12:00:00Z",
    server: "tunnels.example.com:443",
    ca_sha256: "c".repeat(64),
    docker_install_command: "docker run tracecat-tunnel --enroll TT-ABC",
    kubernetes_install_command: "kubectl apply -f - <<'EOF'\nkind: Secret\nEOF",
    linux_install_command: null,
  }

  it("shows the Docker command and explains a missing Linux command", () => {
    render(
      <TooltipProvider>
        <SiteAgentInstallDialog enrollment={enrollment} onClose={jest.fn()} />
      </TooltipProvider>
    )

    expect(
      screen.getByText("docker run tracecat-tunnel --enroll TT-ABC")
    ).toBeInTheDocument()
    expect(screen.getByText(/kubectl apply -f -/)).toBeInTheDocument()
    expect(
      screen.getByText(/Available once the tunnel server has started/)
    ).toBeInTheDocument()
  })

  it("renders nothing without an enrollment", () => {
    render(<SiteAgentInstallDialog enrollment={null} onClose={jest.fn()} />)
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
  })
})

describe("WorkspaceTunnels", () => {
  it("hides the API's setup details when tunnels are unavailable", () => {
    render(
      <TooltipProvider>
        <WorkspaceTunnels />
      </TooltipProvider>
    )

    expect(screen.getByText("Tunnels are not set up")).toBeInTheDocument()
    expect(
      screen.getByText("Ask your administrator to turn on tunnels.")
    ).toBeInTheDocument()
    expect(screen.queryByText(/TRACECAT__/)).not.toBeInTheDocument()
  })
})
