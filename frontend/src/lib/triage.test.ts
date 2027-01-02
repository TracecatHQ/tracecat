import {
  bpsToPercent,
  formatBps,
  isTriageActive,
  isTriageRerun,
  percentToBps,
} from "@/lib/triage"

describe("formatBps", () => {
  it("formats basis points as a percentage", () => {
    expect(formatBps(9480)).toBe("94.8%")
    expect(formatBps(10000)).toBe("100%")
    expect(formatBps(0)).toBe("0%")
    expect(formatBps(1234, 0)).toBe("12%")
  })

  it("shows a dash for a missing value", () => {
    expect(formatBps(null)).toBe("-")
    expect(formatBps(undefined)).toBe("-")
  })
})

describe("percent conversion", () => {
  it("round-trips percent text and basis points", () => {
    expect(percentToBps("12.5")).toBe(1250)
    expect(percentToBps(" 5% ")).toBe(500)
    expect(bpsToPercent(1250)).toBe(12.5)
  })

  it("rejects text outside 0 to 100", () => {
    expect(percentToBps("")).toBeNull()
    expect(percentToBps("abc")).toBeNull()
    expect(percentToBps("101")).toBeNull()
    expect(percentToBps("-1")).toBeNull()
  })
})

describe("isTriageActive", () => {
  it("is true only while a run is queued or working", () => {
    expect(isTriageActive("pending")).toBe(true)
    expect(isTriageActive("running")).toBe(true)
    expect(isTriageActive("completed")).toBe(false)
    expect(isTriageActive("failed")).toBe(false)
    expect(isTriageActive(null)).toBe(false)
  })
})

describe("isTriageRerun", () => {
  it("is false for a first run and true for a later one", () => {
    expect(isTriageRerun("pending", 0)).toBe(false)
    expect(isTriageRerun("running", 1)).toBe(false)
    expect(isTriageRerun("pending", 1)).toBe(true)
    expect(isTriageRerun("running", 2)).toBe(true)
    expect(isTriageRerun("completed", 2)).toBe(false)
  })
})
