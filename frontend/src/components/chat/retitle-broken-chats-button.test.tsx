import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import { RetitleBrokenChatsButton } from "@/components/chat/retitle-broken-chats-button"
import { TooltipProvider } from "@/components/ui/tooltip"
import { QueryClient, QueryClientProvider } from "@/lib/query"

let scopes = new Set<string>(["workspace:update", "agent:execute"])

const mockGetStatus = jest.fn()
const mockStartJob = jest.fn()
const mockToast = jest.fn()

jest.mock("@/client", () => ({
  agentSessionsGetCurrentRetitleJob: (...args: unknown[]) =>
    mockGetStatus(...args),
  agentSessionsCreateRetitleJob: (...args: unknown[]) => mockStartJob(...args),
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: (scope: string) => scopes.has(scope),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "ws-1",
}))

jest.mock("@/components/ui/use-toast", () => ({
  toast: (...args: unknown[]) => mockToast(...args),
}))

function createWrapper(queryClient: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <TooltipProvider>{children}</TooltipProvider>
      </QueryClientProvider>
    )
  }
}

describe("RetitleBrokenChatsButton", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    scopes = new Set(["workspace:update", "agent:execute"])
  })

  it("hides when workspace:update or agent:execute scope is missing", () => {
    scopes = new Set(["agent:execute", "agent:read"])
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    const { container } = render(<RetitleBrokenChatsButton />, {
      wrapper: createWrapper(queryClient),
    })

    expect(container).toBeEmptyDOMElement()
    expect(mockGetStatus).not.toHaveBeenCalled()
  })

  it("hides for settings-only credentials without agent:execute", () => {
    scopes = new Set(["workspace:update"])
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    const { container } = render(<RetitleBrokenChatsButton />, {
      wrapper: createWrapper(queryClient),
    })

    expect(container).toBeEmptyDOMElement()
    expect(mockGetStatus).not.toHaveBeenCalled()
  })

  it("renders Rename chats when idle and starts the background job on click", async () => {
    mockGetStatus.mockResolvedValue({
      status: "idle",
      total: 0,
      processed: 0,
      renamed: 0,
      skipped: 0,
      failed: 0,
    })
    mockStartJob.mockResolvedValue({
      status: "running",
      total: 8,
      processed: 1,
      renamed: 1,
      skipped: 0,
      failed: 0,
    })

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    render(<RetitleBrokenChatsButton />, {
      wrapper: createWrapper(queryClient),
    })

    const button = await screen.findByRole("button", { name: "Rename chats" })
    fireEvent.click(button)

    await waitFor(() => {
      expect(mockStartJob).toHaveBeenCalledWith({ workspaceId: "ws-1" })
    })
    expect(
      await screen.findByRole("button", { name: "1 / 8 renamed" })
    ).toBeDisabled()
  })

  it("shows live K / N renamed progress while a job is already running", async () => {
    mockGetStatus.mockResolvedValue({
      status: "running",
      total: 12,
      processed: 5,
      renamed: 4,
      skipped: 1,
      failed: 0,
    })

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })

    render(<RetitleBrokenChatsButton />, {
      wrapper: createWrapper(queryClient),
    })

    const button = await screen.findByRole("button", { name: "4 / 12 renamed" })
    expect(button).toBeDisabled()
    expect(button).toHaveAttribute("aria-busy", "true")
  })
})
