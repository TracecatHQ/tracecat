/** @jest-environment node */

import { spawnSync } from "node:child_process"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"

const FRONTEND_DIR = path.resolve(__dirname, "..")
const BIOME_BIN = path.join(FRONTEND_DIR, "node_modules", ".bin", "biome")
const BIOME_CONFIG = path.join(FRONTEND_DIR, "biome.jsonc")
const LINT_DIR = path.join(FRONTEND_DIR, "lint")

interface BiomeDiagnostic {
  category: string
  description?: string
  location?: {
    path?: {
      file?: string
    }
  }
}

interface BiomeJsonReport {
  diagnostics?: BiomeDiagnostic[]
}

interface BiomeOverride {
  includes?: string[]
  plugins?: string[]
}

interface BiomeConfig {
  overrides?: BiomeOverride[]
}

function runBiomeLint(cwd: string): {
  status: number | null
  diagnostics: BiomeDiagnostic[]
  stderr: string
} {
  const result = spawnSync(
    BIOME_BIN,
    [
      "lint",
      "--vcs-enabled=false",
      "--reporter=json",
      "--max-diagnostics=none",
      ".",
    ],
    {
      cwd,
      encoding: "utf8",
    }
  )
  const parsed = JSON.parse(result.stdout || "{}") as BiomeJsonReport
  return {
    status: result.status,
    diagnostics: parsed.diagnostics ?? [],
    stderr: result.stderr,
  }
}

function makeFixtureProject(files: Record<string, string>): string {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "biome-typing-gates-"))
  fs.copyFileSync(BIOME_CONFIG, path.join(root, "biome.jsonc"))
  fs.cpSync(LINT_DIR, path.join(root, "lint"), { recursive: true })
  for (const [relPath, content] of Object.entries(files)) {
    const absPath = path.join(root, relPath)
    fs.mkdirSync(path.dirname(absPath), { recursive: true })
    fs.writeFileSync(absPath, content, "utf8")
  }
  return root
}

describe("frontend Biome typing gates", () => {
  it("blocks `as` casts, raw `JSON.parse`, and `!` non-null assertions in new src files", () => {
    const dir = makeFixtureProject({
      "src/bad-typing.ts": [
        "type myconst = string",
        "export const casted = (1 as unknown) as string",
        'export const fakeConstCast = "x" as myconst',
        'export const parsed = JSON.parse("{}")',
        'export const parsedWithReviver = JSON.parse("{}", (_k, v) => v)',
        "export function getLen(value?: string): number {",
        "  return value!.length",
        "}",
        "",
      ].join("\n"),
      "src/app/workspaces/[workspaceId]/new-route/page.tsx": [
        "export const dynamicRouteCast = 1 as unknown",
        "",
      ].join("\n"),
    })
    try {
      const { status, diagnostics } = runBiomeLint(dir)
      expect(status).not.toBe(0)

      const forFile = diagnostics.filter(
        (d) => d.location?.path?.file === "src/bad-typing.ts"
      )
      const pluginMessages = forFile
        .filter((d) => d.category === "plugin")
        .map((d) => d.description ?? "")
      const nonNullDiags = forFile.filter(
        (d) => d.category === "lint/style/noNonNullAssertion"
      )

      expect(
        pluginMessages.filter((msg) => msg.includes("Don't cast")).length
      ).toBe(3)
      expect(
        pluginMessages.filter((msg) => msg.includes("parseJson")).length
      ).toBe(2)
      expect(nonNullDiags).toHaveLength(1)

      const dynamicRouteDiags = diagnostics.filter(
        (d) =>
          d.location?.path?.file ===
            "src/app/workspaces/[workspaceId]/new-route/page.tsx" &&
          d.category === "plugin"
      )
      expect(dynamicRouteDiags).toHaveLength(1)
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })

  it("allows `as const`, `satisfies`, `parseJson` implementation, generated client, and tests", () => {
    const dir = makeFixtureProject({
      "src/good-typing.ts": [
        "import { foo as bar } from './other'",
        "export const tuple = [1, 2] as const",
        "export const config = { ok: true } satisfies Record<string, boolean>",
        "export { bar as baz }",
        "",
      ].join("\n"),
      "src/lib/json.ts": [
        "export function parseJson(raw: string): unknown {",
        "  return JSON.parse(raw)",
        "}",
        "",
      ].join("\n"),
      "src/client/generated.ts": [
        "export const raw = JSON.parse('{}') as Record<string, unknown>",
        "export const len = (undefined as string | undefined)!.length",
        "",
      ].join("\n"),
      "tests/mock.test.ts": [
        "export const mock = ({} as unknown) as { id: string }",
        'export const parsed = JSON.parse("{}")',
        "export const len = (mock.id as string | undefined)!.length",
        "",
      ].join("\n"),
      "src/components/colocated.test.ts": [
        "export const mock = ({} as unknown) as { id: string }",
        'export const parsed = JSON.parse("{}")',
        "export const len = (mock.id as string | undefined)!.length",
        "",
      ].join("\n"),
    })
    try {
      const { status, diagnostics } = runBiomeLint(dir)
      const relevant = diagnostics.filter(
        (d) =>
          d.category === "plugin" ||
          d.category === "lint/style/noNonNullAssertion"
      )
      expect(relevant).toEqual([])
      expect(status).toBe(0)
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })

  it("keeps every typing-baseline entry in biome.jsonc pointing to an existing file with no duplicates", () => {
    const raw = fs.readFileSync(BIOME_CONFIG, "utf8")
    const baselineLines = raw
      .split("\n")
      .filter(
        (line) => line.includes("// typing-baseline") && line.includes('"')
      )

    expect(baselineLines.length).toBeGreaterThan(0)

    const missing: string[] = []
    for (const line of baselineLines) {
      const match = line.match(/"((?:[^"\\]|\\.)*)"/)
      expect(match).not.toBeNull()
      if (!match) continue
      const pattern = (JSON.parse(match[0]) as string).replace(/^!/, "")
      const unescaped = pattern.replace(/\\(\[|\])/g, "$1")
      const fullPath = path.join(FRONTEND_DIR, unescaped)
      if (!fs.existsSync(fullPath)) {
        missing.push(unescaped)
      }
    }
    expect(missing).toEqual([])

    const withoutComments = raw.replace(/(^|\s)\/\/.*$/gm, "")
    const config = JSON.parse(withoutComments) as BiomeConfig
    for (const override of config.overrides ?? []) {
      const includes = override.includes ?? []
      expect(new Set(includes).size).toBe(includes.length)
    }
  })
})
