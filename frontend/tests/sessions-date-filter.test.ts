import {
  dateFilterToView,
  resolveSessionDateFilter,
  viewToDateFilter,
} from "@/lib/sessions"

describe("session view date windows", () => {
  it("keeps an end-only window", () => {
    const end = "2026-03-04T10:30:00.000Z"
    const filter = viewToDateFilter({ end })

    expect(resolveSessionDateFilter(filter)).toEqual({
      after: null,
      before: end,
    })
    expect(dateFilterToView(filter)).toEqual({ start: null, end })
  })

  it("does not widen a saved end that has a time of day", () => {
    const start = "2026-03-01T00:00:00.000Z"
    const end = "2026-03-04T10:30:00.000Z"

    expect(resolveSessionDateFilter(viewToDateFilter({ start, end }))).toEqual({
      after: start,
      before: end,
    })
  })

  it("treats a picked day as the whole day", () => {
    const to = new Date(2026, 2, 4)
    const { before } = resolveSessionDateFilter({
      type: "range",
      value: { from: new Date(2026, 2, 1), to },
    })

    expect(before).toBe(new Date(2026, 2, 4, 23, 59, 59, 999).toISOString())
  })
})
