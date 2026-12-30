import { render, screen } from "@testing-library/react"
import {
  TriageFunnel,
  triageRangeFromDateFilter,
} from "@/components/cases/triage-funnel"
import {
  useCaseTriageFunnel,
  useCaseTriageSettings,
} from "@/hooks/use-case-triage"

jest.mock("@/hooks/use-case-triage", () => ({
  useCaseTriageFunnel: jest.fn(),
  useCaseTriageSettings: jest.fn(),
}))

const mockSettings = jest.mocked(useCaseTriageSettings)
const mockFunnel = jest.mocked(useCaseTriageFunnel)

function setSettings(agentPresetId: string | null) {
  mockSettings.mockReturnValue({
    triageSettings: { agent_preset_id: agentPresetId },
  } as ReturnType<typeof useCaseTriageSettings>)
}

beforeEach(() => {
  jest.clearAllMocks()
  mockFunnel.mockReturnValue({
    funnel: {
      cases: 200,
      verdict_by_agent: 150,
      auto_closed: 90,
      needs_review: 60,
      overridden: 7,
    },
  } as ReturnType<typeof useCaseTriageFunnel>)
})

describe("TriageFunnel", () => {
  it("shows each stage with the overridden and review counts", () => {
    setSettings("preset-1")
    render(
      <TriageFunnel
        workspaceId="ws-1"
        createdFilter={{ type: "preset", value: null }}
      />
    )
    expect(screen.getByLabelText("Triage funnel")).toBeInTheDocument()
    expect(screen.getByText("200")).toBeInTheDocument()
    expect(screen.getByText("150")).toBeInTheDocument()
    expect(screen.getByText("75%")).toBeInTheDocument()
    expect(screen.getByText("90")).toBeInTheDocument()
    expect(screen.getByText("7 overridden")).toBeInTheDocument()
    expect(screen.getByText("60 need review")).toBeInTheDocument()
  })

  it("uses the singular for one case needing review", () => {
    setSettings("preset-1")
    mockFunnel.mockReturnValue({
      funnel: {
        cases: 3,
        verdict_by_agent: 2,
        auto_closed: 1,
        needs_review: 1,
        overridden: 0,
      },
    } as ReturnType<typeof useCaseTriageFunnel>)
    render(
      <TriageFunnel
        workspaceId="ws-1"
        createdFilter={{ type: "preset", value: null }}
      />
    )
    expect(screen.getByText("1 needs review")).toBeInTheDocument()
  })

  it("is hidden and does not load when no triage agent is selected", () => {
    setSettings(null)
    render(
      <TriageFunnel
        workspaceId="ws-1"
        createdFilter={{ type: "preset", value: null }}
      />
    )
    expect(screen.queryByLabelText("Triage funnel")).not.toBeInTheDocument()
    expect(mockFunnel).toHaveBeenCalledWith(
      expect.objectContaining({ enabled: false })
    )
  })
})

describe("triageRangeFromDateFilter", () => {
  const now = new Date("2026-01-15T12:00:30.000Z")

  it("leaves the window open without a filter", () => {
    expect(
      triageRangeFromDateFilter({ type: "preset", value: null }, now)
    ).toEqual({ start: null, end: null })
  })

  it("turns a preset into a start rounded to the minute", () => {
    expect(
      triageRangeFromDateFilter({ type: "preset", value: "1d" }, now)
    ).toEqual({ start: "2026-01-14T12:00:00.000Z", end: null })
  })

  it("uses the bounds of a custom range", () => {
    const from = new Date("2026-01-01T00:00:00.000Z")
    const range = triageRangeFromDateFilter(
      { type: "range", value: { from, to: undefined } },
      now
    )
    expect(range).toEqual({ start: from.toISOString(), end: null })
  })
})
