import {
  customIconDraft,
  resolveCustomIconDraft,
} from "@/components/form/custom-icon-picker"

describe("resolveCustomIconDraft", () => {
  it("keeps a color for a lucide icon and adds the leading #", () => {
    expect(
      resolveCustomIconDraft(customIconDraft("lucide:server", "ef4444"))
    ).toEqual({ icon: "lucide:server", iconColor: "#ef4444", invalid: false })
  })

  it("refuses a color that is not six hex digits", () => {
    expect(
      resolveCustomIconDraft(customIconDraft("lucide:server", "red"))
    ).toEqual({ icon: "lucide:server", iconColor: null, invalid: true })
  })

  it("drops the color of a logo and of no icon, valid or not", () => {
    expect(
      resolveCustomIconDraft(customIconDraft("logo:tools.slack", "red"))
    ).toEqual({ icon: "logo:tools.slack", iconColor: null, invalid: false })
    expect(resolveCustomIconDraft(customIconDraft(null, "#ef4444"))).toEqual({
      icon: null,
      iconColor: null,
      invalid: false,
    })
  })
})
