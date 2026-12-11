import {
  durationColumnId,
  parseDurationColumnId,
} from "@/lib/cases/duration-columns"

describe("duration column IDs", () => {
  it("round-trips a definition ID", () => {
    expect(parseDurationColumnId(durationColumnId("time-to-close"))).toBe(
      "time-to-close"
    )
  })

  it("returns null for other columns", () => {
    expect(parseDurationColumnId("field:priority_reason")).toBeNull()
    expect(parseDurationColumnId("dropdown:team")).toBeNull()
  })
})
