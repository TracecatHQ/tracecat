import { CASE_PANEL_KEYS, CASE_PANELS } from "@/components/cases/case-panels"

describe("CASE_PANELS", () => {
  it("numbers digit shortcuts in display order", () => {
    const numbered = CASE_PANELS.filter((panel) => panel.shortcut !== undefined)
    expect(numbered.map((panel) => panel.shortcut)).toEqual(
      numbered.map((_, index) => index + 1)
    )
    expect(CASE_PANELS.slice(0, numbered.length)).toEqual(numbered)
  })

  it("adds Hypotheses after the numbered panels without a digit", () => {
    expect(CASE_PANELS.at(-1)).toMatchObject({ key: "hypotheses" })
    expect(CASE_PANELS.at(-1)?.shortcut).toBeUndefined()
  })

  it("lists panels in CASE_PANEL_KEYS order", () => {
    expect(CASE_PANELS.map((panel) => panel.key)).toEqual([...CASE_PANEL_KEYS])
  })
})
