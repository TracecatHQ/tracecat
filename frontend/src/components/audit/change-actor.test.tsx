import { render, screen } from "@testing-library/react"
import type { CaseEventRead, ChangeSetRead } from "@/client"
import { OverriddenByBadge } from "@/components/audit/change-actor"
import { isOverrideEvent } from "@/components/cases/cases-feed"

const SERVICE_ACCOUNT: ChangeSetRead = {
  actor_type: "service_account",
  actor_id: "5f0c9a52-6b3e-4b8c-9f1e-2f6f3f0b1a11",
  actor_name: "Ticket sync",
}

describe("OverriddenByBadge", () => {
  it("names who overrode the change", () => {
    render(<OverriddenByBadge overriddenBy={SERVICE_ACCOUNT} users={{}} />)
    expect(screen.getByText(/Overridden by/)).toBeInTheDocument()
    expect(screen.getByText("Ticket sync")).toBeInTheDocument()
  })
})

describe("isOverrideEvent", () => {
  const base = {
    type: "severity_changed",
    created_at: "2026-12-07T00:00:00Z",
    actor: SERVICE_ACCOUNT,
  } as unknown as CaseEventRead

  it("keeps overridden events and the events that overrode them", () => {
    expect(isOverrideEvent({ ...base, overridden_by: SERVICE_ACCOUNT })).toBe(
      true
    )
    expect(isOverrideEvent({ ...base, is_override: true })).toBe(true)
    expect(isOverrideEvent(base)).toBe(false)
  })
})
