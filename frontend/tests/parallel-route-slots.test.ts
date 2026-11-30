import {
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs"
import { tmpdir } from "node:os"
import { join, relative } from "node:path"

const APP_DIR = join(__dirname, "../src/app")
const LAYOUT_FILE = /^layout\.(tsx|ts|jsx|js)$/

/**
 * Lists `@slot` folders whose parent layout never reads the slot prop. An
 * unrendered slot still joins the router tree, where its stale segments can
 * make Next discard navigation responses for the whole route.
 */
function findUnrenderedSlots(dir: string, root = dir): string[] {
  return readdirSync(dir, { withFileTypes: true })
    .filter((entry) => entry.isDirectory())
    .flatMap((entry) => {
      const path = join(dir, entry.name)
      const nested = findUnrenderedSlots(path, root)
      if (!entry.name.startsWith("@")) {
        return nested
      }
      const layout = readdirSync(dir).find((file) => LAYOUT_FILE.test(file))
      const source = layout ? readFileSync(join(dir, layout), "utf8") : ""
      const rendered = new RegExp(`\\b${entry.name.slice(1)}\\b`).test(source)
      return rendered ? nested : [relative(root, path), ...nested]
    })
}

describe("parallel route slots", () => {
  let fixture: string

  beforeEach(() => {
    fixture = mkdtempSync(join(tmpdir(), "slots-"))
    mkdirSync(join(fixture, "cases", "@chat"), { recursive: true })
    writeFileSync(join(fixture, "cases", "@chat", "page.tsx"), "")
  })

  afterEach(() => {
    rmSync(fixture, { recursive: true, force: true })
  })

  it("renders every slot in the app", () => {
    expect(findUnrenderedSlots(APP_DIR)).toEqual([])
  })

  it("flags a slot its layout ignores", () => {
    writeFileSync(
      join(fixture, "cases", "layout.tsx"),
      "export default function Layout({ children }) { return children }"
    )
    expect(findUnrenderedSlots(fixture)).toEqual([join("cases", "@chat")])
  })

  it("accepts a slot its layout renders", () => {
    writeFileSync(
      join(fixture, "cases", "layout.tsx"),
      "export default function Layout({ children, chat }) { return [children, chat] }"
    )
    expect(findUnrenderedSlots(fixture)).toEqual([])
  })
})
