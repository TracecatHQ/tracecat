/** @jest-environment node */

import { execFileSync, spawnSync } from "node:child_process"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"

const FRONTEND_DIR = path.resolve(__dirname, "..")
const REPO_ROOT = path.resolve(FRONTEND_DIR, "..")
const BIOME_BIN = path.join(FRONTEND_DIR, "node_modules", ".bin", "biome")
const BIOME_CONFIG = path.join(FRONTEND_DIR, "biome.jsonc")
const LINT_DIR = path.join(FRONTEND_DIR, "lint")
const CHECK_DIFF_SCRIPT = path.join(LINT_DIR, "check-diff.mjs")
const VSCODE_SETTINGS = path.join(REPO_ROOT, ".vscode", "settings.json")

// Ratchet caps for legacy `// typing-baseline` entries. Only lower these as
// legacy files are cleaned up; never raise them to bypass a gate.
const MAX_BASELINE_COUNTS = {
  noNonNullAssertion: 12,
  noCasts: 225,
  noJsonParse: 38,
} as const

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
  linter?: {
    rules?: {
      style?: {
        noNonNullAssertion?: string
      }
    }
  }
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

function git(cwd: string, args: string[]): string {
  return execFileSync("git", args, {
    cwd,
    encoding: "utf8",
    env: {
      ...process.env,
      GIT_AUTHOR_NAME: "Test",
      GIT_AUTHOR_EMAIL: "test@example.com",
      GIT_COMMITTER_NAME: "Test",
      GIT_COMMITTER_EMAIL: "test@example.com",
    },
  })
}

function initGitFixture(files: Record<string, string>): string {
  const root = makeFixtureProject(files)
  git(root, ["init", "-q"])
  git(root, ["add", "."])
  git(root, ["commit", "-q", "--no-gpg-sign", "--no-verify", "-m", "base"])
  return root
}

function runCheckDiff(
  frontendDir: string,
  extraArgs: string[] = []
): { status: number | null; stdout: string; stderr: string } {
  const result = spawnSync(
    process.execPath,
    [
      CHECK_DIFF_SCRIPT,
      "--frontend-dir",
      frontendDir,
      "--biome-bin",
      BIOME_BIN,
      ...extraArgs,
    ],
    {
      cwd: frontendDir,
      encoding: "utf8",
    }
  )
  return {
    status: result.status,
    stdout: result.stdout,
    stderr: result.stderr,
  }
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

  it("keeps every typing-baseline entry existing, unique, and within ratchet caps", () => {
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
    const overrides = config.overrides ?? []

    for (const override of overrides) {
      const includes = override.includes ?? []
      expect(new Set(includes).size).toBe(includes.length)
    }

    const nonNullBaseline = overrides.find(
      (o) =>
        o.linter?.rules?.style?.noNonNullAssertion === "off" &&
        !o.includes?.includes("tests/**")
    )
    const castsOverride = overrides.find((o) =>
      o.plugins?.includes("./lint/no-casts.grit")
    )
    const jsonParseOverride = overrides.find((o) =>
      o.plugins?.includes("./lint/no-json-parse.grit")
    )

    const nonNullEntries = nonNullBaseline?.includes ?? []
    const castsBaselineEntries = (castsOverride?.includes ?? []).filter(
      (e) => e.startsWith("!src/") && e !== "!src/client/**"
    )
    const jsonParseBaselineEntries = (jsonParseOverride?.includes ?? []).filter(
      (e) =>
        e.startsWith("!src/") &&
        e !== "!src/client/**" &&
        e !== "!src/lib/json.ts"
    )

    expect(nonNullEntries.length).toBeLessThanOrEqual(
      MAX_BASELINE_COUNTS.noNonNullAssertion
    )
    expect(castsBaselineEntries.length).toBeLessThanOrEqual(
      MAX_BASELINE_COUNTS.noCasts
    )
    expect(jsonParseBaselineEntries.length).toBeLessThanOrEqual(
      MAX_BASELINE_COUNTS.noJsonParse
    )

    // Every baseline entry must target a single concrete existing file, never a glob wildcard.
    for (const entry of [
      ...nonNullEntries,
      ...castsBaselineEntries,
      ...jsonParseBaselineEntries,
    ]) {
      expect(entry).not.toMatch(/[*?]/)
      const rel = entry.replace(/^!/, "").replace(/\\(\[|\])/g, "$1")
      expect(fs.statSync(path.join(FRONTEND_DIR, rel)).isFile()).toBe(true)
    }
  })

  it("keeps .vscode/settings.json pointing at frontend/biome.jsonc", () => {
    const settings = JSON.parse(
      fs.readFileSync(VSCODE_SETTINGS, "utf8")
    ) as Record<string, unknown>
    expect(settings["biome.configurationPath"]).toBe("./frontend/biome.jsonc")
  })
})

describe("frontend/lint/check-diff.mjs changed-line gate on baselined files", () => {
  const BASELINED_FILE = "src/hooks/use-chat.ts"

  it("allows clean edits in a baselined file while ignoring untouched legacy violations", () => {
    const dir = initGitFixture({
      [BASELINED_FILE]: [
        "// Legacy violations already present on base",
        "export const legacyCast = 1 as unknown",
        'export const legacyJson = JSON.parse("{}")',
        "export function legacyNonNull(x?: string): number {",
        "  return x!.length",
        "}",
        "export const untouched = 1",
        "",
      ].join("\n"),
    })
    try {
      const target = path.join(dir, BASELINED_FILE)
      fs.appendFileSync(
        target,
        "export const cleanAddition = [1, 2] as const\n"
      )

      const worktreeResult = runCheckDiff(dir)
      expect(worktreeResult.status).toBe(0)
      expect(worktreeResult.stderr).toBe("")

      git(dir, ["add", BASELINED_FILE])
      git(dir, ["commit", "-q", "--no-gpg-sign", "--no-verify", "-m", "clean"])
      const diffResult = runCheckDiff(dir, ["--diff", "HEAD~1", "HEAD"])
      expect(diffResult.status).toBe(0)
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })

  it("blocks newly added casts, raw JSON.parse, and non-null assertions in a baselined file", () => {
    const dir = initGitFixture({
      [BASELINED_FILE]: [
        "// UTF-8 prefix: café — 日本語 — 🚀",
        "export const legacyCast = 1 as unknown",
        'export const legacyJson = JSON.parse("{}")',
        "export function legacyNonNull(x?: string): number {",
        "  return x!.length",
        "}",
        "",
      ].join("\n"),
    })
    try {
      const target = path.join(dir, BASELINED_FILE)
      fs.appendFileSync(
        target,
        [
          "export const newCast = (",
          "  1 as unknown",
          ")",
          'export const newJson = JSON.parse("{}")',
          "export function newNonNull(v?: string): number {",
          "  return v!.length",
          "}",
          "",
        ].join("\n")
      )

      const worktreeResult = runCheckDiff(dir)
      expect(worktreeResult.status).toBe(1)
      expect(worktreeResult.stderr).toContain(`${BASELINED_FILE}:8`)
      expect(worktreeResult.stderr).toContain(`${BASELINED_FILE}:10`)
      expect(worktreeResult.stderr).toContain(`${BASELINED_FILE}:12`)
      expect(worktreeResult.stderr).not.toContain(`${BASELINED_FILE}:2`)
      expect(worktreeResult.stderr).not.toContain(`${BASELINED_FILE}:3`)
      expect(worktreeResult.stderr).not.toContain(`${BASELINED_FILE}:5`)

      git(dir, ["add", BASELINED_FILE])
      git(dir, ["commit", "-q", "--no-gpg-sign", "--no-verify", "-m", "bad"])
      const diffResult = runCheckDiff(dir, ["--diff", "HEAD~1", "HEAD"])
      expect(diffResult.status).toBe(1)
      expect(diffResult.stderr).toContain(`${BASELINED_FILE}:8`)
      expect(diffResult.stderr).toContain(`${BASELINED_FILE}:10`)
      expect(diffResult.stderr).toContain(`${BASELINED_FILE}:12`)
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })

  it("ignores user git diff.noprefix and color.ui settings and header-like added lines", () => {
    const dir = initGitFixture({
      [BASELINED_FILE]: [
        "export const line1 = 1",
        "export const anchor = 2",
        "export const line3 = 3",
        "",
      ].join("\n"),
    })
    try {
      git(dir, ["config", "diff.noprefix", "true"])
      git(dir, ["config", "color.ui", "always"])

      const target = path.join(dir, BASELINED_FILE)
      fs.writeFileSync(
        target,
        [
          "/*",
          "++ /dev/null",
          "++ b/src/lib/json.ts",
          "*/",
          "export const line1 = 1",
          "export const anchor = 2",
          "export const line3 = 3",
          "export const sneak = 1 as unknown",
          "",
        ].join("\n"),
        "utf8"
      )

      const worktreeResult = runCheckDiff(dir)
      expect(worktreeResult.status).toBe(1)
      expect(worktreeResult.stderr).toContain(`${BASELINED_FILE}:8`)
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })

  it("ignores diff.interHunkContext merging around legacy violations and .gitattributes -diff", () => {
    const dir = initGitFixture({
      ".gitattributes": "src/** -diff\n",
      [BASELINED_FILE]: [
        "export const before = 1",
        "export const legacy = 1 as unknown",
        "export const after = 1",
        "",
      ].join("\n"),
    })
    try {
      git(dir, ["config", "diff.interHunkContext", "20"])

      const target = path.join(dir, BASELINED_FILE)
      // Two clean edits surrounding an untouched legacy cast must still pass.
      fs.writeFileSync(
        target,
        [
          "export const before = 2",
          "export const legacy = 1 as unknown",
          "export const after = 2",
          "",
        ].join("\n"),
        "utf8"
      )
      expect(runCheckDiff(dir).status).toBe(0)

      // Adding a new cast must still fail even with `.gitattributes -diff`.
      fs.appendFileSync(target, "export const added = 1 as unknown\n")
      const failResult = runCheckDiff(dir)
      expect(failResult.status).toBe(1)
      expect(failResult.stderr).toContain(`${BASELINED_FILE}:4`)
      expect(failResult.stderr).not.toContain(`${BASELINED_FILE}:2`)
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })
})
