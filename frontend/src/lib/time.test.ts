import { formatClockTime } from "@/lib/time"

describe("formatClockTime", () => {
  const date = new Date("2026-09-23T04:05:09Z")

  it("formats UTC with a 24-hour clock and seconds", () => {
    expect(formatClockTime(date, "UTC")).toBe("Sep 23, 2026, 04:05:09 (UTC)")
  })

  it("formats another zone with its abbreviation", () => {
    expect(formatClockTime(date, "America/New_York")).toBe(
      "Sep 23, 2026, 00:05:09 (EDT)"
    )
  })
})
