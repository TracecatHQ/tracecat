import { act, renderHook } from "@testing-library/react"
import type { ReactNode } from "react"
import { type CaseRead, casesCreateCase } from "@/client"
import { toast } from "@/components/ui/use-toast"
import { useCreateCase } from "@/lib/hooks"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  casesCreateCase: jest.fn(),
}))

jest.mock("@/components/ui/use-toast", () => ({
  toast: jest.fn(),
}))

jest.mock("@/lib/api", () => ({
  client: {},
  getBaseUrl: jest.fn(() => "http://localhost"),
}))

const mockedCreateCase = casesCreateCase as jest.MockedFunction<
  typeof casesCreateCase
>
const mockedToast = toast as jest.MockedFunction<typeof toast>

function makeCase(assignee: CaseRead["assignee"]): CaseRead {
  return {
    id: "case-1",
    short_id: "CASE-0001",
    created_at: "2026-12-30T12:00:00Z",
    updated_at: "2026-12-30T12:00:00Z",
    summary: "Test case",
    description: "Test description",
    status: "new",
    priority: "medium",
    severity: "low",
    fields: [],
    assignee,
    payload: null,
    dropdown_values: [],
    num_sub_cases: 0,
  }
}

function createWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    )
  }
}

describe("useCreateCase", () => {
  beforeEach(() => {
    jest.clearAllMocks()
  })

  it("toasts when a requested assignee could not be assigned", async () => {
    mockedCreateCase.mockResolvedValue(makeCase(null))

    const { result } = renderHook(() => useCreateCase("ws-1"), {
      wrapper: createWrapper(),
    })

    await act(async () => {
      await result.current.createCase({
        summary: "Test case",
        description: "Test description",
        status: "new",
        priority: "medium",
        severity: "low",
        assignee_id: "user-not-assignable",
      })
    })

    expect(mockedToast).toHaveBeenCalledWith({
      title: "Case created, but couldn't be assigned",
      description: "The case was created without an assignee.",
    })
  })

  it("shows the normal created toast when the requested assignee is kept", async () => {
    mockedCreateCase.mockResolvedValue(
      makeCase({
        id: "user-1",
        email: "member@example.com",
        first_name: "Ada",
        last_name: "Member",
        role: "basic",
        is_active: true,
        is_superuser: false,
        is_verified: true,
        settings: {},
      })
    )

    const { result } = renderHook(() => useCreateCase("ws-1"), {
      wrapper: createWrapper(),
    })

    await act(async () => {
      await result.current.createCase({
        summary: "Test case",
        description: "Test description",
        status: "new",
        priority: "medium",
        severity: "low",
        assignee_id: "user-1",
      })
    })

    expect(mockedToast).toHaveBeenCalledWith({
      title: "Case created",
      description: "New case created successfully",
    })
  })

  it("shows the normal created toast when no assignee was requested", async () => {
    mockedCreateCase.mockResolvedValue(makeCase(null))

    const { result } = renderHook(() => useCreateCase("ws-1"), {
      wrapper: createWrapper(),
    })

    await act(async () => {
      await result.current.createCase({
        summary: "Test case",
        description: "Test description",
        status: "new",
        priority: "medium",
        severity: "low",
        assignee_id: null,
      })
    })

    expect(mockedToast).toHaveBeenCalledWith({
      title: "Case created",
      description: "New case created successfully",
    })
  })
})
