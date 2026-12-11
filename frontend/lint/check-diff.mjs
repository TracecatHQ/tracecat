import { execFileSync, spawnSync } from "node:child_process"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import { fileURLToPath } from "node:url"

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url))
const DEFAULT_FRONTEND_DIR = path.resolve(SCRIPT_DIR, "..")

const TRACKED_CATEGORIES = new Set(["plugin", "lint/style/noNonNullAssertion"])

function stripJsonComments(raw) {
  let out = ""
  let inString = false
  let escaped = false
  for (let i = 0; i < raw.length; i += 1) {
    const ch = raw[i]
    const next = raw[i + 1]
    if (inString) {
      out += ch
      if (escaped) {
        escaped = false
      } else if (ch === "\\") {
        escaped = true
      } else if (ch === '"') {
        inString = false
      }
      continue
    }
    if (ch === '"') {
      inString = true
      out += ch
      continue
    }
    if (ch === "/" && next === "/") {
      while (i < raw.length && raw[i] !== "\n") {
        i += 1
      }
      if (i < raw.length) {
        out += "\n"
      }
      continue
    }
    out += ch
  }
  return out
}

function unescapeBiomeGlob(pattern) {
  return pattern.replace(/^!/, "").replace(/\\(\[|\])/g, "$1")
}

function loadBaselineData(biomeConfigPath) {
  const raw = fs.readFileSync(biomeConfigPath, "utf8")
  const baselinePaths = new Set()
  const baselineRawPatterns = new Set()

  for (const line of raw.split("\n")) {
    if (!line.includes("// typing-baseline") || !line.includes('"')) continue
    const match = line.match(/"((?:[^"\\]|\\.)*)"/)
    if (!match) continue
    const rawPattern = JSON.parse(match[0])
    baselineRawPatterns.add(rawPattern)
    baselinePaths.add(unescapeBiomeGlob(rawPattern))
  }

  const parsed = JSON.parse(stripJsonComments(raw))
  const strictOverrides = []
  for (const override of parsed.overrides ?? []) {
    if (!Array.isArray(override.includes)) {
      strictOverrides.push(override)
      continue
    }
    const filteredIncludes = override.includes.filter(
      (entry) => !baselineRawPatterns.has(entry)
    )
    if (filteredIncludes.length === 0) continue
    strictOverrides.push({ ...override, includes: filteredIncludes })
  }

  const strictConfig = { ...parsed, overrides: strictOverrides }
  return { baselinePaths, strictConfig }
}

function parseAddedLinesFromDiff(diffText) {
  const addedByFile = new Map()
  let currentFile = null
  let oldRemaining = 0
  let newRemaining = 0
  let currentNewLine = 0

  for (const line of diffText.split("\n")) {
    if (oldRemaining > 0 || newRemaining > 0) {
      if (line.startsWith("-")) {
        oldRemaining -= 1
      } else if (line.startsWith("+")) {
        newRemaining -= 1
        if (currentFile) {
          let set = addedByFile.get(currentFile)
          if (!set) {
            set = new Set()
            addedByFile.set(currentFile, set)
          }
          set.add(currentNewLine)
        }
        currentNewLine += 1
      } else if (line.startsWith(" ")) {
        oldRemaining -= 1
        newRemaining -= 1
        currentNewLine += 1
      }
      // `\ No newline at end of file` decrements neither counter.
      continue
    }

    if (line.startsWith("diff --git ")) {
      currentFile = null
      continue
    }
    if (line.startsWith("+++ b/")) {
      currentFile = line.slice("+++ b/".length)
      continue
    }
    if (line.startsWith("+++ /dev/null")) {
      currentFile = null
      continue
    }
    if (!currentFile || !line.startsWith("@@ ")) continue
    const match = line.match(/@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/)
    if (!match) continue
    oldRemaining = match[2] === undefined ? 1 : Number.parseInt(match[2], 10)
    currentNewLine = Number.parseInt(match[3], 10)
    newRemaining = match[4] === undefined ? 1 : Number.parseInt(match[4], 10)
  }
  return addedByFile
}

function byteSpanToLineRange(buf, span) {
  const [startByte, endByte] = span
  let line = 1
  let startLine = 1
  const limit = Math.min(buf.length, Math.max(startByte, endByte))
  for (let i = 0; i < limit; i += 1) {
    if (i === startByte) {
      startLine = line
    }
    if (buf[i] === 0x0a) {
      line += 1
    }
  }
  if (startByte >= limit) {
    startLine = line
  }
  const endLine =
    endByte > startByte && buf[endByte - 1] === 0x0a
      ? Math.max(startLine, line - 1)
      : line
  return [startLine, endLine]
}

function parseCliArgs(argv) {
  let mode = "worktree"
  const diffRefs = []
  let frontendDir = DEFAULT_FRONTEND_DIR
  let biomeBin = null

  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    if (arg === "--staged") {
      mode = "staged"
    } else if (arg === "--diff") {
      mode = "diff"
      while (i + 1 < argv.length && !argv[i + 1].startsWith("--")) {
        i += 1
        diffRefs.push(argv[i])
      }
      if (diffRefs.length < 1 || diffRefs.length > 2) {
        throw new Error("Usage: --diff <base...head> or --diff <base> <head>")
      }
    } else if (arg === "--frontend-dir") {
      i += 1
      frontendDir = path.resolve(argv[i] ?? "")
    } else if (arg === "--biome-bin") {
      i += 1
      biomeBin = argv[i] ?? null
    } else {
      throw new Error(`Unknown argument: ${arg}`)
    }
  }

  for (const ref of diffRefs) {
    if (!ref || ref.startsWith("-")) {
      throw new Error(`Invalid git ref: ${ref}`)
    }
  }

  return { mode, diffRefs, frontendDir, biomeBin }
}

function resolveBiomeBin(frontendDir, explicitBin) {
  if (explicitBin) return explicitBin
  const localBin = path.join(frontendDir, "node_modules", ".bin", "biome")
  if (fs.existsSync(localBin)) return localBin
  return "biome"
}

function getGitDiff(frontendDir, mode, diffRefs) {
  const gitBaseArgs = [
    "-c",
    "core.quotepath=false",
    "diff",
    "-U0",
    "--inter-hunk-context=0",
    "--text",
    "--no-textconv",
    "--no-color",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--diff-filter=AMCR",
    "--no-ext-diff",
    "--relative",
  ]

  if (mode === "diff") {
    return execFileSync("git", [...gitBaseArgs, ...diffRefs, "--", "."], {
      cwd: frontendDir,
      encoding: "utf8",
      maxBuffer: 32 * 1024 * 1024,
    })
  }

  // Local mode: exit cleanly if not inside a git repo or HEAD is unborn.
  const checkGit = spawnSync("git", ["rev-parse", "--verify", "HEAD"], {
    cwd: frontendDir,
    encoding: "utf8",
  })
  if (checkGit.status !== 0) {
    return null
  }

  const refArgs = mode === "staged" ? ["--cached"] : ["HEAD"]
  return execFileSync("git", [...gitBaseArgs, ...refArgs, "--", "."], {
    cwd: frontendDir,
    encoding: "utf8",
    maxBuffer: 32 * 1024 * 1024,
  })
}

function main() {
  const { mode, diffRefs, frontendDir, biomeBin } = parseCliArgs(
    process.argv.slice(2)
  )
  const biomeConfigPath = path.join(frontendDir, "biome.jsonc")
  const { baselinePaths, strictConfig } = loadBaselineData(biomeConfigPath)

  const diffText = getGitDiff(frontendDir, mode, diffRefs)
  if (diffText === null || diffText.trim() === "") {
    return 0
  }

  const addedByFile = parseAddedLinesFromDiff(diffText)
  const targetFiles = []
  for (const [relPath, lines] of addedByFile.entries()) {
    if (lines.size === 0) continue
    if (!baselinePaths.has(relPath)) continue
    if (!fs.existsSync(path.join(frontendDir, relPath))) continue
    targetFiles.push(relPath)
  }

  if (targetFiles.length === 0) {
    return 0
  }

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "biome-diff-gate-"))
  try {
    fs.writeFileSync(
      path.join(tmpDir, "biome.json"),
      JSON.stringify(strictConfig, null, 2),
      "utf8"
    )
    const bin = resolveBiomeBin(frontendDir, biomeBin)
    const result = spawnSync(
      bin,
      [
        "lint",
        "--config-path",
        tmpDir,
        "--vcs-enabled=false",
        "--reporter=json",
        "--max-diagnostics=none",
        ...targetFiles,
      ],
      {
        cwd: frontendDir,
        encoding: "utf8",
        maxBuffer: 32 * 1024 * 1024,
      }
    )

    if (result.error) {
      throw result.error
    }

    let report
    try {
      report = JSON.parse(result.stdout || "{}")
    } catch {
      process.stderr.write(
        `Failed to parse Biome JSON output (exit ${result.status}):\n${result.stderr}\n`
      )
      return 1
    }

    const diagnostics = report.diagnostics ?? []
    if (result.status !== 0 && diagnostics.length === 0) {
      process.stderr.write(
        `Biome exited with status ${result.status} and no diagnostics:\n${result.stderr}\n`
      )
      return 1
    }

    const buffers = new Map()
    const violations = []

    for (const diag of diagnostics) {
      if (
        diag.category === "configuration" ||
        diag.category?.startsWith("internalError") ||
        (diag.category === "plugin" && !diag.location?.path?.file)
      ) {
        process.stderr.write(
          `Biome configuration/plugin error [${diag.category}]: ${diag.description ?? "unknown error"}\n`
        )
        return 1
      }
      if (!TRACKED_CATEGORIES.has(diag.category)) continue
      const relPath = diag.location?.path?.file
      const span = diag.location?.span
      if (!relPath || !Array.isArray(span) || span.length !== 2) continue
      const addedLines = addedByFile.get(relPath)
      if (!addedLines) continue

      let buf = buffers.get(relPath)
      if (!buf) {
        buf = fs.readFileSync(path.join(frontendDir, relPath))
        buffers.set(relPath, buf)
      }
      const [startLine, endLine] = byteSpanToLineRange(buf, span)
      let hitsAddedLine = false
      for (let ln = startLine; ln <= endLine; ln += 1) {
        if (addedLines.has(ln)) {
          hitsAddedLine = true
          break
        }
      }
      if (!hitsAddedLine) continue

      violations.push({
        file: relPath,
        line: startLine,
        category: diag.category,
        message: diag.description ?? diag.category,
      })
    }

    if (violations.length > 0) {
      process.stderr.write(
        `Typing gate failed on ${violations.length} changed line(s) in baselined file(s):\n`
      )
      for (const v of violations) {
        process.stderr.write(
          `  frontend/${v.file}:${v.line} [${v.category}] ${v.message}\n`
        )
      }
      process.stderr.write(
        "Fix the newly added violation instead of relying on the legacy file baseline.\n"
      )
      return 1
    }

    return 0
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true })
  }
}

try {
  process.exitCode = main()
} catch (err) {
  process.stderr.write(`${err instanceof Error ? err.message : String(err)}\n`)
  process.exitCode = 1
}
