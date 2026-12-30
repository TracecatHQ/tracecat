import { emptyColumnIndexes, formatSqlForDisplay } from "@/lib/triage-queries"

describe("formatSqlForDisplay", () => {
  it("breaks a one-line query at its clauses", () => {
    expect(
      formatSqlForDisplay(
        "SELECT * FROM process_events WHERE host = 'ws-1' AND pid > 4 ORDER BY event_time LIMIT 5"
      ).split("\n")
    ).toEqual([
      "SELECT",
      "  *",
      "FROM",
      "  process_events",
      "WHERE",
      "  host = 'ws-1'",
      "  AND pid > 4",
      "ORDER BY",
      "  event_time",
      "LIMIT",
      "  5",
    ])
  })

  it("keeps SQL that is already in short lines", () => {
    const sql = "SELECT host, pid\nFROM process_events\nLIMIT 5"
    expect(formatSqlForDisplay(`${sql}\n`)).toBe(sql)
  })

  it("returns SQL it cannot parse as written", () => {
    const sql = `SELECT ((( ${"broken ".repeat(20)}`.trim()
    expect(formatSqlForDisplay(sql)).toBe(sql)
  })
})

describe("emptyColumnIndexes", () => {
  it("lists the columns that are empty in every row", () => {
    expect(
      emptyColumnIndexes(
        ["host", "user", "pid"],
        [
          ["ws-1", "", ""],
          ["ws-2", "", "4"],
        ]
      )
    ).toEqual([1])
  })

  it("hides nothing without rows", () => {
    expect(emptyColumnIndexes(["host"], [])).toEqual([])
  })
})
