import fuzzysort from "fuzzysort"
import {
  isCollection,
  isMap,
  isNode,
  isSeq,
  type Node,
  parseDocument,
  visit,
  type YAMLMap,
} from "yaml"
import type { MCPIntegrationRead, RegistryActionReadMinimal } from "@/client"
import {
  buildToolIndex,
  createToolIndex,
  getToolGroupId,
  type ToolEntry,
  type ToolIndex,
} from "@/lib/agent-preset-tools"
import { isAgentToolSelectable } from "@/lib/agent-tools"

/** Maximum number of tool declarations accepted by skill frontmatter. */
export const MAX_SKILL_TOOLS = 64

// Keep in sync with ToolId in tracecat/agent/skill/frontmatter.py.
const MCP_TOOL_ID_RE = /^mcp\.[a-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?$/
const REGISTRY_TOOL_ID_RE = /^[a-z0-9_]+(?:\.[a-z0-9_]+)+$/
// Keep in sync with MCP_TOOL_NAME_RE in tracecat/agent/mcp/utils.py.
const MCP_TOOL_NAME_RE = /^[A-Za-z0-9_-]{1,64}$/

function isCanonicalToolId(value: string): boolean {
  const pattern = value.startsWith("mcp.")
    ? MCP_TOOL_ID_RE
    : REGISTRY_TOOL_ID_RE
  return (
    value.length >= 3 &&
    value.length <= 255 &&
    pattern.exec(value)?.[0] === value
  )
}

/** Parsed `metadata.tools` state from raw skill frontmatter YAML. */
export type SkillFrontmatterToolsState =
  | { valid: true; tools: string[] }
  | { valid: false; message: string; tools: string[]; canRemove?: boolean }

/**
 * Read tool declarations without changing the user's raw frontmatter YAML.
 */
export function readSkillFrontmatterTools(
  frontmatter: string,
  mcpIntegrations?: MCPIntegrationRead[],
  registryActions?: RegistryActionReadMinimal[]
): SkillFrontmatterToolsState {
  const entry = readFrontmatterMetadataEntry(frontmatter, "tools")
  if (!entry.ok) return invalidToolsState(entry.message)
  const tools = entry.node
  if (tools === undefined || tools === null) {
    return { valid: true, tools: [] }
  }
  if (!isSeq(tools)) {
    return invalidToolsState("metadata.tools must be a YAML list.")
  }

  const values: unknown = tools.toJSON()
  if (
    !Array.isArray(values) ||
    !values.every((value): value is string => typeof value === "string")
  ) {
    return invalidToolsState("metadata.tools must contain only tool IDs.")
  }

  if (values.some((value) => value.trim().length === 0)) {
    return invalidToolsState("metadata.tools must not contain blank tool IDs.")
  }
  if (values.length > MAX_SKILL_TOOLS) {
    return invalidToolsState(
      `metadata.tools supports at most ${MAX_SKILL_TOOLS} tool IDs.`
    )
  }

  const normalized = Array.from(
    new Set<string>(values.map((value) => value.trim()))
  )
  const stdioSlugs = new Set(
    (mcpIntegrations ?? [])
      .filter((integration) => integration.server_type === "stdio")
      .map((integration) => integration.slug)
  )
  const invalid = normalized.filter((value) => {
    const [namespace, slug, tool] = value.split(".")
    return (
      !isCanonicalToolId(value) ||
      (namespace === "mcp" && tool !== undefined && stdioSlugs.has(slug))
    )
  })
  if (invalid.length > 0) {
    return {
      valid: false,
      message: `Invalid tool IDs: ${invalid.join(", ")}. Remove them or fix them in the YAML editor.`,
      tools: normalized,
      canRemove: true,
    }
  }
  // An absent catalog means availability is unknown, not that it is empty.
  // Locked actions are in the catalogue but cannot be called.
  const registryIds = registryActions
    ? new Set(
        registryActions
          .filter((action) => !action.availability?.locked)
          .map((action) => action.action)
      )
    : undefined
  const integrationsBySlug = mcpIntegrations
    ? new Map(
        mcpIntegrations.map((integration) => [integration.slug, integration])
      )
    : undefined
  const unavailable = normalized.filter((value) => {
    if (!value.startsWith("mcp.")) {
      // Same rule as the catalogue: actions agents cannot call are not offered.
      return (
        registryIds !== undefined &&
        (!registryIds.has(value) || !isAgentToolSelectable(value))
      )
    }
    if (!integrationsBySlug) return false
    const [, slug, toolName] = value.split(".")
    const integration = integrationsBySlug.get(slug)
    if (!integration) return true
    if (toolName === undefined) return false
    return !integration.tools?.some(
      (tool) =>
        tool.name === toolName &&
        tool.enabled !== false &&
        tool.status === "available"
    )
  })
  if (unavailable.length > 0) {
    return {
      valid: false,
      message: `Unavailable tool IDs: ${unavailable.join(", ")}. Remove them or restore their availability before adding tools.`,
      tools: normalized,
      canRemove: true,
    }
  }
  return { valid: true, tools: normalized }
}

/**
 * Replace only `metadata.tools` while preserving unrelated YAML source.
 */
export function updateSkillFrontmatterTools(
  frontmatter: string,
  tools: string[]
): string {
  const state = readSkillFrontmatterTools(frontmatter)
  if (
    !state.valid &&
    !(
      state.canRemove &&
      tools.length < state.tools.length &&
      tools.every((tool) => state.tools.includes(tool))
    )
  ) {
    throw new Error(state.message)
  }

  const normalized = Array.from(
    new Set(tools.map((tool) => tool.trim()).filter(Boolean))
  )
  if (normalized.length > MAX_SKILL_TOOLS) {
    throw new Error(`Skills support at most ${MAX_SKILL_TOOLS} tools.`)
  }

  if (state.valid && normalized.some((tool) => !isCanonicalToolId(tool))) {
    throw new Error("Tools must use canonical registry or MCP IDs.")
  }

  return writeFrontmatterMetadataEntry(
    frontmatter,
    "tools",
    JSON.stringify(normalized)
  )
}

/** A `metadata.<key>` node, or why it cannot be edited outside the YAML editor. */
export type FrontmatterMetadataEntry =
  | { ok: true; node: unknown }
  | { ok: false; message: string }

/**
 * Read `metadata.<key>` from raw frontmatter, refusing YAML the picker
 * cannot rewrite safely (parse errors, merge keys, aliases into the entry).
 */
export function readFrontmatterMetadataEntry(
  frontmatter: string,
  key: string
): FrontmatterMetadataEntry {
  const document = parseDocument(frontmatter, { keepSourceTokens: true })
  if (document.errors.length > 0 || !isMap(document.contents)) {
    return {
      ok: false,
      message: `Fix the frontmatter YAML to edit ${key} here.`,
    }
  }

  const metadata = document.get("metadata", true)
  if (document.contents.has("<<") || (isMap(metadata) && metadata.has("<<"))) {
    return {
      ok: false,
      message: `Edit ${key} in the YAML editor when metadata uses merge keys.`,
    }
  }
  if (metadata === undefined || metadata === null) {
    return { ok: true, node: undefined }
  }
  if (!isMap(metadata)) {
    return { ok: false, message: "metadata must be a YAML mapping." }
  }

  const node = metadata.get(key, true)
  const editedNodes = new Set<Node>([metadata])
  if (isNode(node)) {
    visit(node, (_, child) => {
      if (isNode(child)) editedNodes.add(child)
    })
  }
  let hasReferencedValue = false
  visit(document, {
    Alias(_, alias) {
      const target = alias.resolve(document)
      if (target && editedNodes.has(target)) {
        hasReferencedValue = true
        return visit.BREAK
      }
    },
  })
  if (hasReferencedValue) {
    return {
      ok: false,
      message: `Edit ${key} in the YAML editor when other values reference metadata or its ${key}.`,
    }
  }
  return { ok: true, node }
}

/**
 * Replace only `metadata.<key>` with already serialized flow YAML, keeping
 * every other byte of the frontmatter source.
 */
export function writeFrontmatterMetadataEntry(
  frontmatter: string,
  key: string,
  serialized: string
): string {
  const document = parseDocument(frontmatter, { keepSourceTokens: true })
  const existing = document.getIn(["metadata", key], true)
  const metadata = document.get("metadata", true)
  const newline = frontmatter.includes("\r\n") ? "\r\n" : "\n"
  const rootIsFlow = isMap(document.contents) && document.contents.flow

  // Expand the single-entry flow mapping created by earlier picker edits.
  // Leave user-authored flow mappings with other fields or comments intact.
  if (
    !rootIsFlow &&
    isMap(metadata) &&
    metadata.flow &&
    metadata.items.length === 1 &&
    isCollection(existing) &&
    metadata.range &&
    !frontmatter.slice(metadata.range[0], metadata.range[1]).includes("#")
  ) {
    const [start, end] = metadata.range
    const indent = isMap(document.contents)
      ? `${mappingIndent(document.contents)}  `
      : "  "
    const anchor = existing.anchor ? `&${existing.anchor} ` : ""
    return (
      frontmatter.slice(0, start).replace(/[ \t]+$/, "") +
      newline +
      indent +
      `${key}: ${anchor}${serialized}` +
      frontmatter.slice(end)
    )
  }
  // An empty `key:` is a null scalar; replace it rather than add a duplicate key.
  if (isNode(existing) && existing.range) {
    // Node ranges exclude the value's anchor. Keep it and all source
    // outside the value verbatim, including YAML 1.1 scalar spellings.
    const [start, end] = existing.range
    const suffix = frontmatter.slice(start, end).endsWith("\n") ? newline : ""
    return (
      frontmatter.slice(0, start) + serialized + suffix + frontmatter.slice(end)
    )
  }

  if (isMap(metadata)) {
    return insertMappingEntry(
      frontmatter,
      metadata,
      `${key}: ${serialized}`,
      newline
    )
  }
  if (isMap(document.contents)) {
    return insertMappingEntry(
      frontmatter,
      document.contents,
      rootIsFlow
        ? `metadata: { ${key}: ${serialized} }`
        : `metadata:${newline}${mappingIndent(document.contents)}  ${key}: ${serialized}`,
      newline
    )
  }
  throw new Error("Frontmatter must be a YAML mapping.")
}

function mappingIndent(mapping: YAMLMap): string {
  const token = mapping.srcToken
  return " ".repeat(token && "indent" in token ? token.indent : 0)
}

/** Insert a new key without serializing any existing YAML nodes. */
function insertMappingEntry(
  source: string,
  mapping: YAMLMap,
  entry: string,
  newline: string
): string {
  if (!mapping.range) {
    throw new Error("Cannot locate the YAML mapping in the source.")
  }
  const start = mapping.range[0]
  if (mapping.flow) {
    const separator = mapping.items.length > 0 ? ", " : ""
    return (
      source.slice(0, start + 1) + entry + separator + source.slice(start + 1)
    )
  }
  const indent = mappingIndent(mapping)
  return source.slice(0, start) + entry + newline + indent + source.slice(start)
}

/**
 * Build the skill tools catalogue for the shared tools list and picker.
 *
 * Every entry is stored in `actions` under its canonical ID, so a selection is
 * the flat `metadata.tools` list. Each MCP integration is a group with a
 * whole-server entry plus one entry per tool; stdio integrations are granted
 * whole.
 */
export function buildSkillToolIndex(
  registryActions: RegistryActionReadMinimal[],
  mcpIntegrations: MCPIntegrationRead[]
): ToolIndex {
  const registry = buildToolIndex(registryActions)
  const entries = [...registry.entries]
  const groupTitles = new Map(
    registry.groups.map((group) => [group.id, group.title])
  )

  const nameCounts = new Map<string, number>()
  for (const integration of mcpIntegrations) {
    nameCounts.set(
      integration.name,
      (nameCounts.get(integration.name) ?? 0) + 1
    )
  }
  for (const integration of mcpIntegrations) {
    function entry(key: string, title: string, description: string): ToolEntry {
      return {
        id: key,
        key,
        target: "actions",
        title,
        description,
        defaultAsk: false,
        locked: false,
        namespace: integration.slug,
        section: "mcp",
        integration,
        preparedTitle: fuzzysort.prepare(title),
        preparedKey: fuzzysort.prepare(key),
      }
    }
    const wholeServer: ToolEntry = {
      ...entry(
        `mcp.${integration.slug}`,
        "All tools",
        integration.description || `Allow every tool from ${integration.name}.`
      ),
      grantsGroup: true,
    }
    entries.push(wholeServer)
    groupTitles.set(
      getToolGroupId(wholeServer),
      (nameCounts.get(integration.name) ?? 0) > 1
        ? `${integration.name} (${integration.slug})`
        : integration.name
    )
    if (integration.server_type === "stdio") continue
    for (const tool of integration.tools ?? []) {
      const key = `mcp.${integration.slug}.${tool.name}`
      if (
        tool.enabled !== false &&
        tool.status !== "missing" &&
        MCP_TOOL_NAME_RE.exec(tool.name)?.[0] === tool.name &&
        isCanonicalToolId(key)
      ) {
        entries.push(entry(key, tool.name, tool.description ?? ""))
      }
    }
  }
  return createToolIndex(entries, groupTitles)
}

function invalidToolsState(message: string): SkillFrontmatterToolsState {
  return { valid: false, message, tools: [] }
}
