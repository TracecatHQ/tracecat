import { render } from "@testing-library/react"
import {
  formatCaseDocumentTitle,
  formatDocumentTitle,
  useDocumentTitle,
} from "@/hooks/use-document-title"

function TitleClaim({ title }: { title: string | null }) {
  useDocumentTitle(title)
  return null
}

describe("formatDocumentTitle", () => {
  it("joins non-empty parts broadest first", () => {
    expect(formatDocumentTitle("Workflows", " Detections ", null, "")).toBe(
      "Workflows › Detections"
    )
  })
})

describe("formatCaseDocumentTitle", () => {
  it("prefixes the summary with the case ID", () => {
    expect(
      formatCaseDocumentTitle({ short_id: "CASE-1", summary: "Phishing" })
    ).toBe("CASE-1 Phishing")
    expect(formatCaseDocumentTitle({ short_id: "CASE-1", summary: " " })).toBe(
      "CASE-1"
    )
  })
})

describe("useDocumentTitle", () => {
  beforeEach(() => {
    document.title = "Tracecat"
  })

  it("lets the most recently mounted claim own the title", () => {
    const { rerender, unmount } = render(
      <>
        <TitleClaim title="Cases" />
        <TitleClaim title="CASE-1 Phishing" />
      </>
    )
    expect(document.title).toBe("CASE-1 Phishing")

    rerender(
      <>
        <TitleClaim title="Cases" />
        <TitleClaim title={null} />
      </>
    )
    expect(document.title).toBe("Cases")
    unmount()
  })

  it("reapplies the claim when the head title is replaced", async () => {
    const { unmount } = render(<TitleClaim title="Skills › Triage" />)
    document.title = "Skills"
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(document.title).toBe("Skills › Triage")
    unmount()
  })

  it("settles on titles with repeated whitespace", async () => {
    const { unmount } = render(
      <TitleClaim title={"CASE-1  Phishing\n email"} />
    )
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(document.title).toBe("CASE-1 Phishing email")
    unmount()
  })
})
