import { act, renderHook } from "@testing-library/react"
import type { ReactNode } from "react"
import { casesUpdateCase } from "@/client"
import { caseClosureMessage } from "@/lib/cases/closure-message"
import { useUpdateCase } from "@/lib/hooks"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  casesUpdateCase: jest.fn(),
}))

jest.mock("@/components/ui/use-toast", () => ({
  toast: jest.fn(),
}))

jest.mock("@/lib/api", () => ({
  client: {},
  getBaseUrl: jest.fn(() => "http://localhost"),
}))

function render(queryClient: QueryClient) {
  return renderHook(
    () => useUpdateCase({ workspaceId: "workspace-test", caseId: "parent" }),
    {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          {children}
        </QueryClientProvider>
      ),
    }
  )
}

function invalidatedKeys(spy: jest.SpyInstance): unknown[] {
  return spy.mock.calls.map(([filters]) => filters?.queryKey)
}

describe("useUpdateCase", () => {
  beforeEach(() => {
    jest
      .mocked(casesUpdateCase)
      .mockReset()
      .mockResolvedValue(undefined as never)
  })

  it("refetches every open case when closing one, for its sub-cases", async () => {
    const queryClient = new QueryClient()
    const invalidate = jest.spyOn(queryClient, "invalidateQueries")
    const { result } = render(queryClient)

    await act(async () => {
      await result.current.updateCase({ status: "closed" })
    })

    // ["case"] matches an open sub-case's ["case", id] query.
    expect(invalidatedKeys(invalidate)).toContainEqual(["case"])
  })

  it("refetches only this case for other changes", async () => {
    const queryClient = new QueryClient()
    const invalidate = jest.spyOn(queryClient, "invalidateQueries")
    const { result } = render(queryClient)

    await act(async () => {
      await result.current.updateCase({ priority: "high" })
    })

    expect(invalidatedKeys(invalidate)).toContainEqual(["case", "parent"])
    expect(invalidatedKeys(invalidate)).not.toContainEqual(["case"])
  })
})

describe("caseClosureMessage", () => {
  it("formats a valid sub-case closure error", () => {
    const detail = JSON.stringify({
      case_short_id: "TC-42",
      missing_fields: ["severity", "root_cause"],
    })
    expect(caseClosureMessage(detail)).toBe(
      "Sub-case TC-42 is missing required fields: severity, root_cause"
    )
  })

  it("returns null when case_short_id or missing_fields elements are not strings", () => {
    expect(
      caseClosureMessage(
        JSON.stringify({ case_short_id: 42, missing_fields: ["severity"] })
      )
    ).toBeNull()
    expect(
      caseClosureMessage(
        JSON.stringify({ case_short_id: "TC-42", missing_fields: ["ok", 1] })
      )
    ).toBeNull()
  })

  it("shows verdict alongside missing fields and dropdowns", () => {
    const detail = JSON.stringify({
      code: "closure_requirements_not_met",
      missing_properties: ["verdict"],
      missing_fields: ["root_cause"],
      missing_dropdowns: ["Disposition"],
    })
    expect(caseClosureMessage(detail)).toBe(
      "This case is missing required properties: Verdict; fields: root_cause; dropdowns: Disposition"
    )
  })

  it("shows verdict alone for a blocked sub-case", () => {
    const detail = JSON.stringify({
      code: "closure_requirements_not_met",
      case_short_id: "TC-42",
      missing_properties: ["verdict"],
      missing_fields: [],
      missing_dropdowns: [],
    })
    expect(caseClosureMessage(detail)).toBe(
      "Sub-case TC-42 is missing required properties: Verdict"
    )
  })

  it("ignores empty and unrelated errors", () => {
    expect(caseClosureMessage("Permission denied")).toBeNull()
    expect(
      caseClosureMessage(
        JSON.stringify({
          code: "closure_requirements_not_met",
          missing_properties: [],
        })
      )
    ).toBeNull()
  })
})
