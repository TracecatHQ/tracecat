/**
 * Common CodeMirror and Template Expression Utilities
 *
 * This module contains shared functionality for template expression editing,
 * including pill rendering, validation, completion, and interaction logic.
 */

import {
  autocompletion,
  type Completion,
  type CompletionContext,
  type CompletionResult,
  closeBracketsKeymap,
  completionKeymap,
  startCompletion,
} from "@codemirror/autocomplete"
import {
  cursorCharLeft,
  cursorCharRight,
  historyKeymap,
  indentWithTab,
  standardKeymap,
} from "@codemirror/commands"
import {
  type EditorState,
  type Range,
  StateEffect,
  StateField,
} from "@codemirror/state"
import {
  Decoration,
  type DecorationSet,
  EditorView,
  hoverTooltip,
  type KeyBinding,
  keymap,
  ViewPlugin,
  type ViewUpdate,
  WidgetType,
} from "@codemirror/view"
import {
  AtSignIcon,
  BracesIcon,
  DatabaseIcon,
  DollarSignIcon,
  FunctionSquareIcon,
  KeyIcon,
} from "lucide-react"
import { createRoot } from "react-dom/client"
import {
  type ActionRead,
  type EditorFunctionRead,
  type ExpressionValidationResponse,
  editorListFunctions,
  editorValidateExpression,
  type SecretReadMinimal,
  secretsListSecrets,
  type VariableReadMinimal,
  variablesListVariables,
} from "@/client"

import { createTemplateRegex } from "@/lib/expressions"

/**
 * Parse variable names from for_each expressions
 * Extracts variable names from expressions like "${{ for var.item in collection }}"
 */
export function parseVariablesFromForEach(
  forEachExpressions: string | string[] | null | undefined
): Set<string> {
  const variables = new Set<string>()

  if (!forEachExpressions) {
    return variables
  }

  // Convert to array for uniform processing
  const expressions = Array.isArray(forEachExpressions)
    ? forEachExpressions
    : [forEachExpressions]

  // Regex to match for loop expressions like "${{ for var.variable_name in collection }}"
  const forLoopRegex = /\$\{\{\s*for\s+var\.(\w+)\s+in\s+.+?\s*\}\}/g

  for (const expression of expressions) {
    if (typeof expression === "string" && expression.trim()) {
      let match
      while ((match = forLoopRegex.exec(expression)) !== null) {
        const variableName = match[1]
        if (variableName) {
          variables.add(variableName)
        }
      }
    }
  }

  return variables
}

const commonIconStyle = {
  className: "m-0 inline size-3 p-0",
  style: {
    verticalAlign: "middle",
    transform: "translateY(0)",
  },
} as const

export const CONTEXT_ICONS = {
  ACTIONS: () => <AtSignIcon {...commonIconStyle} />,
  FN: () => <FunctionSquareIcon {...commonIconStyle} />,
  ENV: () => <DollarSignIcon {...commonIconStyle} />,
  SECRETS: () => <KeyIcon {...commonIconStyle} />,
  VARS: () => <DatabaseIcon {...commonIconStyle} />,
  var: () => <BracesIcon {...commonIconStyle} />,
} as const

export type ContextType = keyof typeof CONTEXT_ICONS

export function detectContextType(content: string): ContextType | null {
  const trimmed = content.trim()
  for (const context of Object.keys(CONTEXT_ICONS) as ContextType[]) {
    if (
      trimmed.startsWith(`${context}.`) ||
      trimmed.startsWith(`${context}(`)
    ) {
      return context
    }
  }
  return null
}

export function createContextIcon(contextType: ContextType): HTMLElement {
  const iconComponent = CONTEXT_ICONS[contextType]()
  const container = document.createElement("span")
  container.className = "inline"
  container.style.lineHeight = "1"

  const root = createRoot(container)
  root.render(iconComponent)
  return container
}

// Template expression validation
export interface TemplateExpressionValidation {
  isValid: boolean
  errors?: Array<{
    loc: Array<string | number>
    msg: string
    type: string
  }>
  tokens?: Array<{
    type: string
    value: string
    start: number
    end: number
  }>
}

// Caches for functions, actions, secrets, and variables
export const functionCache = new Map<string, EditorFunctionRead[]>()
export const actionCache = new Map<string, ActionRead[]>()
export const secretsCache = new Map<string, SecretReadMinimal[]>()
export const variablesCache = new Map<string, VariableReadMinimal[]>()

export async function fetchFunctions(
  workspaceId: string
): Promise<EditorFunctionRead[]> {
  if (functionCache.has(workspaceId)) {
    return functionCache.get(workspaceId)!
  }

  try {
    const functions = await editorListFunctions({ workspaceId })
    functionCache.set(workspaceId, functions)
    return functions
  } catch (error) {
    console.warn("Failed to fetch functions:", error)
    return []
  }
}

export async function validateTemplateExpression(
  expression: string,
  workspaceId: string
): Promise<TemplateExpressionValidation> {
  try {
    const response: ExpressionValidationResponse =
      await editorValidateExpression({
        workspaceId,
        requestBody: { expression },
      })

    return {
      isValid: response.is_valid,
      errors: response.errors || [],
      tokens: response.tokens || [],
    }
  } catch (error) {
    console.warn("Expression validation failed:", error)
    return {
      isValid: false,
      errors: [
        {
          loc: [0],
          msg: "Validation service unavailable",
          type: "service_error",
        },
      ],
    }
  }
}

// State management for editable pills
export const setEditingRange = StateEffect.define<Range<Decoration> | null>()

/**
 * StateField that manages the currently editing template pill range.
 * This field tracks which template pill (if any) is currently being edited,
 * and provides decorations to highlight the editing state.
 *
 * The field handles:
 * - Setting/clearing the editing range via setEditingRange effects
 * - Updating range positions when document changes occur
 * - Clearing editing state when cursor moves outside the range
 * - Providing decorations to visually highlight the editing pill
 */
export const editingRangeField = StateField.define<Range<Decoration> | null>({
  create: () => null,
  update(value, tr) {
    // Check for explicit setEditingRange effects first
    for (const effect of tr.effects) {
      if (effect.is(setEditingRange)) {
        return effect.value
      }
    }

    // If we have an active editing range and the document changed,
    // update the range positions to account for text insertions/deletions
    if (value && tr.docChanged) {
      const from = tr.changes.mapPos(value.from, 1)
      const to = tr.changes.mapPos(value.to, -1)

      // If the range collapsed due to changes, clear it
      if (from >= to) {
        return null
      }

      // Update the range with new positions
      value = { from, to, value: value.value }
    }

    // If we have an active editing range, check if cursor is still within it
    if (value) {
      const head = tr.state.selection.main.head

      // Clear editing state if cursor moved outside the range
      if (head < value.from || head > value.to) {
        return null
      }
    }

    return value
  },
  provide: (f) =>
    EditorView.decorations.from(f, (value) => {
      // Convert the editing range to decorations for visual highlighting
      return value ? Decoration.set([value]) : Decoration.none
    }),
})

// Helper functions
export function findTemplateAt(
  state: EditorState,
  pos: number
): { from: number; to: number } | null {
  const content = state.doc.toString()
  const regex = createTemplateRegex()
  let match
  while ((match = regex.exec(content)) !== null) {
    const from = match.index
    const to = from + match[0].length

    // Safety check: Skip if match contains line breaks
    if (match[0].includes("\n")) {
      continue
    }

    if (pos >= from && pos <= to) {
      return { from, to }
    }
  }
  return null
}

export function enhancedCursorLeft(view: EditorView): boolean {
  const editingRange = view.state.field(editingRangeField)
  const currentPos = view.state.selection.main.head

  if (editingRange && currentPos <= editingRange.from + 3) {
    view.dispatch({
      effects: setEditingRange.of(null),
      selection: { anchor: editingRange.from },
    })
    return true
  }

  if (!editingRange) {
    const templateAtPos = findTemplateAt(view.state, currentPos - 1)
    if (templateAtPos && currentPos === templateAtPos.to) {
      const editingMark = Decoration.mark({
        class: "cm-template-pill cm-template-editing",
      })

      // Position cursor at the end of the content, accounting for hidden braces
      const contentEnd = templateAtPos.to - 3
      const content = view.state.doc
        .sliceString(templateAtPos.from + 3, templateAtPos.to - 3)
        .trim()
      const actualContentEnd = templateAtPos.from + 3 + content.length

      view.dispatch({
        effects: setEditingRange.of(
          editingMark.range(templateAtPos.from, templateAtPos.to)
        ),
        selection: { anchor: Math.min(actualContentEnd, contentEnd) },
      })
      return true
    }
  }

  return cursorCharLeft(view)
}

export function enhancedCursorRight(view: EditorView): boolean {
  const editingRange = view.state.field(editingRangeField)
  const currentPos = view.state.selection.main.head

  if (editingRange && currentPos >= editingRange.to - 3) {
    view.dispatch({
      effects: setEditingRange.of(null),
      selection: { anchor: editingRange.to },
    })
    return true
  }

  if (!editingRange) {
    const templateAtPos = findTemplateAt(view.state, currentPos)
    if (templateAtPos && currentPos === templateAtPos.from) {
      const editingMark = Decoration.mark({
        class: "cm-template-pill cm-template-editing",
      })

      // Position cursor at the start of the content, accounting for hidden braces
      const contentStart = templateAtPos.from + 3
      const content = view.state.doc.sliceString(
        templateAtPos.from + 3,
        templateAtPos.to - 3
      )
      const firstNonWhitespace = content.search(/\S/)
      const actualContentStart =
        firstNonWhitespace >= 0
          ? contentStart + firstNonWhitespace
          : contentStart

      view.dispatch({
        effects: setEditingRange.of(
          editingMark.range(templateAtPos.from, templateAtPos.to)
        ),
        selection: { anchor: actualContentStart },
      })
      return true
    }
  }

  return cursorCharRight(view)
}

/**
 * Delete the entire template pill when cursor is at either edge and not in edit mode
 */
export function deleteWholePill(view: EditorView, backward: boolean): boolean {
  const editingRange = view.state.field(editingRangeField)

  // Don't interfere with deletion while in edit mode
  if (editingRange) {
    return false
  }

  const pos = view.state.selection.main.head
  const pill = backward
    ? findTemplateAt(view.state, pos - 1) // Backspace → check char before cursor
    : findTemplateAt(view.state, pos) // Delete → check char after cursor

  if (pill) {
    // Check if cursor is at the edge of the pill
    const atLeftEdge = pos === pill.from
    const atRightEdge = pos === pill.to

    if ((backward && atRightEdge) || (!backward && atLeftEdge)) {
      // Delete the entire pill regardless of error state
      view.dispatch({
        changes: { from: pill.from, to: pill.to, insert: "" },
        selection: { anchor: pill.from },
      })
      return true
    }
  }

  return false
}

/**
 * Create keymap for atomic pill deletion
 */
export function createPillDeleteKeymap() {
  return keymap.of([
    {
      key: "Backspace",
      run: (view: EditorView): boolean => deleteWholePill(view, true),
    },
    {
      key: "Delete",
      run: (view: EditorView): boolean => deleteWholePill(view, false),
    },
  ])
}

/**
 * Invisible widget used to hide template expression braces during editing.
 * Renders with zero width but maintains cursor positioning.
 */
class InvisibleWidget extends WidgetType {
  toDOM(): HTMLElement {
    const span = document.createElement("span")
    span.style.width = "0"
    span.style.height = "1em" // maintain line height for cursor
    span.style.overflow = "hidden"
    span.style.display = "inline-block"
    return span
  }

  ignoreEvent(): boolean {
    return true
  }
}

// Widget for displaying pill content
export class InnerContentWidget extends WidgetType {
  constructor(
    readonly content: string,
    readonly validation?: TemplateExpressionValidation
  ) {
    super()
  }

  toDOM() {
    try {
      const span = document.createElement("span")
      const hasErrors =
        this.validation?.isValid === false ||
        (this.validation?.errors && this.validation.errors.length > 0)

      span.className = `cm-template-pill ${hasErrors ? "cm-template-error" : ""}`

      const contextType = detectContextType(this.content)
      if (contextType) {
        span.classList.add(`cm-context-${contextType.toLowerCase()}`)
      }

      try {
        this.renderContentWithContextStyling(span, this.content)
      } catch (renderError) {
        console.warn("Template pill content rendering failed:", renderError)
        // Fallback to simple text rendering
        span.textContent = this.content
      }

      if (hasErrors && this.validation?.errors) {
        try {
          const errorMessages = this.validation.errors
            .map((e) => e.msg)
            .join(", ")
          span.title = `Template Expression Error: ${errorMessages}`

          const errorIcon = document.createElement("span")
          errorIcon.className = "cm-template-error-icon"
          errorIcon.textContent = "⚠"
          errorIcon.title = errorMessages
          span.appendChild(errorIcon)
        } catch (errorIconError) {
          console.warn(
            "Template pill error icon rendering failed:",
            errorIconError
          )
          // Just set a simple error class
          span.classList.add("cm-template-error-fallback")
        }
      }

      return span
    } catch (error) {
      console.warn("Template pill DOM creation failed:", error)
      // Ultimate fallback - return a simple error indicator
      const fallbackSpan = document.createElement("span")
      fallbackSpan.className = "cm-template-pill cm-template-error"
      fallbackSpan.textContent = "[Error]"
      fallbackSpan.title = `Template pill error: ${error instanceof Error ? error.message : String(error)}`
      return fallbackSpan
    }
  }

  private renderContentWithContextStyling(
    container: HTMLElement,
    content: string
  ) {
    const contextPattern = new RegExp(
      `\\b(${Object.keys(CONTEXT_ICONS).join("|")})\\.(\\w+(?:\\.\\w+)*)`,
      "g"
    )

    let lastIndex = 0
    let match

    while ((match = contextPattern.exec(content)) !== null) {
      const [fullMatch, contextType, path] = match
      const matchStart = match.index
      const matchEnd = match.index + fullMatch.length

      if (matchStart > lastIndex) {
        const beforeText = content.slice(lastIndex, matchStart)
        container.appendChild(document.createTextNode(beforeText))
      }

      const contextSpan = document.createElement("span")
      contextSpan.className = "inline-flex items-center gap-0.5"
      contextSpan.style.lineHeight = "1"

      const iconElement = createContextIcon(contextType as ContextType)
      contextSpan.appendChild(iconElement)

      const pathSpan = document.createElement("span")
      pathSpan.textContent = path
      contextSpan.appendChild(pathSpan)

      const colors = {
        ACTIONS: "hsl(var(--syntax-action))",
        FN: "hsl(var(--syntax-function))",
        ENV: "hsl(var(--syntax-string))",
        SECRETS: "hsl(var(--syntax-secret))",
        VARS: "hsl(var(--syntax-variable))",
        var: "hsl(var(--syntax-local-variable))",
      }

      contextSpan.style.color = colors[contextType as keyof typeof colors]
      contextSpan.style.fontWeight = "500"
      contextSpan.classList.add(`cm-context-${contextType.toLowerCase()}`)

      container.appendChild(contextSpan)
      lastIndex = matchEnd
    }

    if (lastIndex < content.length) {
      const remainingText = content.slice(lastIndex)
      container.appendChild(document.createTextNode(remainingText))
    }
  }

  eq(other: InnerContentWidget) {
    return (
      other.content === this.content &&
      JSON.stringify(other.validation) === JSON.stringify(this.validation)
    )
  }

  ignoreEvent() {
    return false
  }
}

// Template expression pill plugin
export class TemplatePillPluginView {
  decorations: DecorationSet
  validationCache = new Map<string, TemplateExpressionValidation>()
  pendingValidations = new Map<string, Promise<TemplateExpressionValidation>>()

  constructor(
    private view: EditorView,
    private workspaceId: string
  ) {
    this.decorations = this.buildDecorations(view)
  }

  update(update: ViewUpdate): void {
    if (
      update.docChanged ||
      update.viewportChanged ||
      update.state.field(editingRangeField) !==
        update.startState.field(editingRangeField) ||
      update.transactions.some((tr) => tr.effects.length > 0)
    ) {
      this.decorations = this.buildDecorations(update.view)
    }
  }

  async getValidation(
    expression: string
  ): Promise<TemplateExpressionValidation | undefined> {
    if (this.validationCache.has(expression)) {
      return this.validationCache.get(expression)
    }

    if (this.pendingValidations.has(expression)) {
      return await this.pendingValidations.get(expression)
    }

    const validationPromise = validateTemplateExpression(
      expression,
      this.workspaceId
    )
    this.pendingValidations.set(expression, validationPromise)

    try {
      const result = await validationPromise
      this.validationCache.set(expression, result)
      this.pendingValidations.delete(expression)
      return result
    } catch (_error) {
      this.pendingValidations.delete(expression)
      return undefined
    }
  }

  buildDecorations(view: EditorView): DecorationSet {
    const widgets: Range<Decoration>[] = []
    const editingRange = view.state.field(editingRangeField)

    // Hide braces when in edit mode
    if (editingRange) {
      // opening '${{'
      widgets.push(
        Decoration.replace({
          widget: new InvisibleWidget(),
          inclusive: false,
        }).range(editingRange.from, editingRange.from + 3)
      )
      // closing '}}'
      widgets.push(
        Decoration.replace({
          widget: new InvisibleWidget(),
          inclusive: false,
        }).range(editingRange.to - 3, editingRange.to)
      )
    }

    // This method needs to be implemented differently for JSON vs single-line input
    // We'll provide a default implementation that can be overridden
    return this.buildDecorationsForContent(view, widgets, editingRange)
  }

  protected buildDecorationsForContent(
    view: EditorView,
    widgets: Range<Decoration>[],
    editingRange: Range<Decoration> | null
  ): DecorationSet {
    try {
      // Default implementation for plain text content
      const content = view.state.doc.toString()
      const regex = createTemplateRegex()
      let match: RegExpExecArray | null

      while ((match = regex.exec(content)) !== null) {
        try {
          const fullMatchText = match[0]
          const innerContent = match[1].trim()
          const start = match.index
          const end = start + fullMatchText.length

          // Safety check: Skip if match contains line breaks
          if (fullMatchText.includes("\n")) {
            continue
          }

          if (
            editingRange &&
            editingRange.from === start &&
            editingRange.to === end
          ) {
            continue
          }

          const validation = this.validationCache.get(innerContent)
          let widget: InnerContentWidget

          try {
            widget = new InnerContentWidget(innerContent, validation)
          } catch (widgetError) {
            console.warn("Failed to create template pill widget:", widgetError)
            // Create a simple error widget
            widget = new InnerContentWidget("[Error]", {
              isValid: false,
              errors: [
                {
                  loc: [],
                  msg: "Widget creation failed",
                  type: "render_error",
                },
              ],
            })
          }

          if (!validation && innerContent.trim()) {
            this.getValidation(innerContent)
              .then((result) => {
                if (result) {
                  view.dispatch({ effects: [] })
                }
              })
              .catch((error) => {
                console.warn("Template pill validation failed:", error)
              })
          }

          try {
            widgets.push(
              Decoration.mark({
                class: `cm-template-pill ${
                  validation?.isValid === false ? "cm-template-error" : ""
                }`,
                inclusive: false,
              }).range(start, end)
            )

            widgets.push(
              Decoration.replace({
                widget: widget,
                inclusive: false,
              }).range(start, end)
            )
          } catch (decorationError) {
            console.warn(
              "Failed to create template pill decoration:",
              decorationError
            )
            // Skip this widget rather than crash
          }
        } catch (matchError) {
          console.warn("Failed to process template match:", matchError)
          // Continue to next match
          continue
        }
      }

      return Decoration.set(widgets, true)
    } catch (error) {
      console.warn("Template pill decoration building failed:", error)
      // Return empty decorations rather than crash
      return Decoration.set([], true)
    }
  }
}

export function createTemplatePillPlugin(workspaceId: string) {
  return ViewPlugin.fromClass(
    class extends TemplatePillPluginView {
      constructor(view: EditorView) {
        super(view, workspaceId)
      }
    },
    {
      decorations: (v) => v.decorations,
    }
  )
}

// Create hover tooltips for individual expression nodes within template pills
export function createExpressionNodeHover(workspaceId: string) {
  return hoverTooltip((view, pos, side) => {
    // Find if the position is within a template expression
    const doc = view.state.doc
    const line = doc.lineAt(pos)
    const lineText = line.text

    // Find all template expressions in the line
    const templateRegex = createTemplateRegex()
    let match
    templateRegex.lastIndex = 0

    while ((match = templateRegex.exec(lineText)) !== null) {
      const templateStart = line.from + match.index
      const templateEnd = templateStart + match[0].length

      // Check if position is within this template expression
      if (pos >= templateStart && pos <= templateEnd) {
        const innerContent = match[1].trim()
        const innerStart = templateStart + match[0].indexOf(innerContent)
        const innerEnd = innerStart + innerContent.length

        // Check if position is within the inner content
        if (pos >= innerStart && pos <= innerEnd) {
          const relativePos = pos - innerStart
          return createNodeTooltipForPosition(
            view,
            innerContent,
            relativePos,
            templateStart,
            workspaceId
          )
        }
      }
    }
    return null
  })
}

// Helper function to create tooltip for a specific position within an expression
export async function createNodeTooltipForPosition(
  view: EditorView,
  expression: string,
  relativePos: number,
  templateStart: number,
  workspaceId: string
) {
  try {
    // Get validation which includes tokens
    const validation = await validateTemplateExpression(expression, workspaceId)

    if (!validation.tokens || validation.tokens.length === 0) {
      return null
    }

    // Find all tokens that contain the position
    const candidateTokens = validation.tokens.filter(
      (token) => relativePos >= token.start && relativePos <= token.end
    )

    if (candidateTokens.length === 0) {
      return null
    }

    // Choose the most complete/longest token that contains the position
    // This ensures we show tooltip for "ACTIONS.test.result" when hovering over "test" or "result"
    const targetToken = candidateTokens.reduce((longest, current) => {
      const currentLength = current.end - current.start
      const longestLength = longest.end - longest.start

      // Prefer tokens that start with context keywords (ACTIONS, FN, etc.)
      const currentIsContextToken = current.value.match(
        /^(ACTIONS|FN|SECRETS|VARS|ENV|TRIGGER|var)\b/
      )
      const longestIsContextToken = longest.value.match(
        /^(ACTIONS|FN|SECRETS|VARS|ENV|TRIGGER|var)\b/
      )

      if (currentIsContextToken && !longestIsContextToken) {
        return current
      }
      if (!currentIsContextToken && longestIsContextToken) {
        return longest
      }

      // If both or neither are context tokens, prefer the longer one
      return currentLength > longestLength ? current : longest
    })

    // Create tooltip based on token type
    console.log({ targetToken, expression })
    const tooltipContent = await createNodeTooltipContent(
      targetToken,
      expression,
      workspaceId
    )

    if (!tooltipContent) {
      return null
    }

    return {
      pos: templateStart + 3 + targetToken.start, // Account for ${{ prefix
      end: templateStart + 3 + targetToken.end,
      above: true,
      create: () => ({
        dom: tooltipContent,
      }),
    }
  } catch (error) {
    console.warn("Failed to create node tooltip:", error)
    return null
  }
}

/** Create tooltip content for a specific expression token. */
export async function createNodeTooltipContent(
  token: { type: string; value: string; start: number; end: number },
  fullExpression: string,
  workspaceId: string
): Promise<HTMLElement | null> {
  const container = document.createElement("div")
  container.className = "cm-expression-node-tooltip"

  // Header showing the token value and type
  const header = document.createElement("div")
  header.className = "cm-tooltip-header"
  header.textContent = `${token.value} (${token.type})`
  container.appendChild(header)

  // Detect expression patterns in the token value, not just the type
  const tokenValue = token.value

  // Add type-specific information based on value patterns
  if (fullExpression.startsWith("ACTIONS.")) {
    addActionTooltipInfo(container, tokenValue)
  } else if (fullExpression.startsWith("FN.")) {
    await addFunctionTooltipInfo(container, tokenValue, workspaceId)
  } else if (fullExpression.startsWith("SECRETS.")) {
    addSecretTooltipInfo(container, tokenValue)
  } else if (fullExpression.startsWith("VARS.")) {
    addVarsTooltipInfo(container, tokenValue)
  } else if (fullExpression.startsWith("ENV.")) {
    addEnvTooltipInfo(container, tokenValue)
  } else if (fullExpression.startsWith("TRIGGER")) {
    addTriggerTooltipInfo(container, tokenValue)
  } else if (
    token.type === "ACTIONS" ||
    token.type === "FN" ||
    token.type === "SECRETS" ||
    token.type === "VARS" ||
    token.type === "ENV" ||
    token.type === "TRIGGER"
  ) {
    // Handle context types even without dot notation
    if (token.type === "ACTIONS") {
      addActionTooltipInfo(container, tokenValue)
    } else if (token.type === "FN") {
      await addFunctionTooltipInfo(container, tokenValue, workspaceId)
    } else if (token.type === "SECRETS") {
      addSecretTooltipInfo(container, tokenValue)
    } else if (token.type === "VARS") {
      addVarsTooltipInfo(container, tokenValue)
    } else if (token.type === "ENV") {
      addEnvTooltipInfo(container, tokenValue)
    } else if (token.type === "TRIGGER") {
      addTriggerTooltipInfo(container, tokenValue)
    }
  } else {
    // Generic token info
    const info = document.createElement("div")
    info.className = "cm-tooltip-generic-info"
    info.textContent = `Token type: ${token.type}`
    container.appendChild(info)
  }

  return container
}

function appendTooltipLine(
  container: HTMLElement,
  className: string,
  text: string,
  strongText?: string
) {
  const line = document.createElement("div")
  line.className = className
  line.appendChild(document.createTextNode(text))
  if (strongText !== undefined) {
    const strong = document.createElement("strong")
    strong.textContent = strongText
    line.appendChild(strong)
  }
  container.appendChild(line)
}

// Helper functions for type-specific tooltip content
function addActionTooltipInfo(container: HTMLElement, value: string) {
  const info = document.createElement("div")
  info.className = "cm-tooltip-action-info"

  // Enhanced regex to capture more complex action paths
  const match = value.match(/ACTIONS\.(\w+)(?:\.(.+))?/)
  if (match) {
    const [, actionRef, propertyPath] = match
    appendTooltipLine(info, "action-ref", "Action: ", actionRef)
    if (propertyPath) {
      appendTooltipLine(info, "action-prop", "Property: ", propertyPath)
    }
    appendTooltipLine(info, "action-desc", "References output from action step")
  } else {
    // Fallback for partial matches or just "ACTIONS"
    const cleanValue = value.replace(/^ACTIONS\.?/, "")
    if (cleanValue) {
      appendTooltipLine(info, "action-ref", "Action reference: ", cleanValue)
      appendTooltipLine(
        info,
        "action-desc",
        "References output from action step"
      )
    } else {
      appendTooltipLine(info, "action-ref", "Action namespace")
      appendTooltipLine(
        info,
        "action-desc",
        "Used to reference outputs from workflow actions"
      )
    }
  }

  container.appendChild(info)
}

async function addFunctionTooltipInfo(
  container: HTMLElement,
  fnName: string,
  workspaceId: string
) {
  const info = document.createElement("div")
  info.className = "cm-tooltip-function-info"
  // Try to get cached function info
  const functions = await fetchFunctions(workspaceId)
  if (functions) {
    const func = functions.find((f) => f.name === fnName)
    if (func) {
      const root = createRoot(info)
      root.render(<FunctionTooltip fn={func} />)
    }
  } else {
    // Fallback for partial matches or just "FN"
    const cleanValue = fnName.replace(/^FN\.?/, "")
    const root = createRoot(info)
    root.render(
      cleanValue ? (
        <div>
          <div className="function-name">
            Function reference: <strong>{cleanValue}</strong>
          </div>
          <div className="function-desc">
            Built-in function for data processing
          </div>
        </div>
      ) : (
        <div>
          <div className="function-name">Function namespace</div>
          <div className="function-desc">
            Used to call built-in functions for data processing
          </div>
        </div>
      )
    )
  }

  container.appendChild(info)
}

function addSecretTooltipInfo(container: HTMLElement, value: string) {
  const info = document.createElement("div")
  info.className = "cm-tooltip-secret-info"

  const match = value.match(/SECRETS\.(\w+)(?:\.(.+))?/)
  if (match) {
    const [, secretName, key] = match
    appendTooltipLine(info, "secret-name", "Secret: ", secretName)
    if (key) {
      appendTooltipLine(info, "secret-key", "Key: ", key)
    }
    appendTooltipLine(
      info,
      "secret-desc",
      "References stored secret credential"
    )
  } else {
    // Fallback for partial matches or just "SECRETS"
    const cleanValue = value.replace(/^SECRETS\.?/, "")
    if (cleanValue) {
      appendTooltipLine(info, "secret-name", "Secret reference: ", cleanValue)
      appendTooltipLine(
        info,
        "secret-desc",
        "References stored secret credential"
      )
    } else {
      appendTooltipLine(info, "secret-name", "Secrets namespace")
      appendTooltipLine(
        info,
        "secret-desc",
        "Used to reference stored secret credentials"
      )
    }
  }

  container.appendChild(info)
}

function addVarsTooltipInfo(container: HTMLElement, value: string) {
  const info = document.createElement("div")
  info.className = "cm-tooltip-vars-info"

  const match = value.match(/VARS\.(\w+)(?:\.(.+))?/)
  if (match) {
    const [, varName, key] = match
    appendTooltipLine(info, "vars-name", "Variable: ", varName)
    if (key) {
      appendTooltipLine(info, "vars-key", "Key: ", key)
    }
    appendTooltipLine(info, "vars-desc", "References workspace variable")
  } else {
    // Fallback for partial matches or just "VARS"
    const cleanValue = value.replace(/^VARS\.?/, "")
    if (cleanValue) {
      appendTooltipLine(info, "vars-name", "Variable reference: ", cleanValue)
      appendTooltipLine(info, "vars-desc", "References workspace variable")
    } else {
      appendTooltipLine(info, "vars-name", "Variables namespace")
      appendTooltipLine(
        info,
        "vars-desc",
        "Used to reference workspace variables"
      )
    }
  }

  container.appendChild(info)
}

function addEnvTooltipInfo(container: HTMLElement, value: string) {
  const info = document.createElement("div")
  info.className = "cm-tooltip-env-info"

  const match = value.match(/ENV\.(.+)/)
  if (match) {
    const [, envPath] = match
    appendTooltipLine(info, "env-path", "Path: ", envPath)
    appendTooltipLine(
      info,
      "env-desc",
      "References environment variable or configuration"
    )
  } else {
    // Fallback for partial matches or just "ENV"
    const cleanValue = value.replace(/^ENV\.?/, "")
    if (cleanValue) {
      appendTooltipLine(info, "env-path", "Environment variable: ", cleanValue)
      appendTooltipLine(
        info,
        "env-desc",
        "References environment variable or configuration"
      )
    } else {
      appendTooltipLine(info, "env-path", "Environment namespace")
      appendTooltipLine(
        info,
        "env-desc",
        "Used to reference environment variables and configuration"
      )
    }
  }

  container.appendChild(info)
}

function addTriggerTooltipInfo(container: HTMLElement, value: string) {
  const info = document.createElement("div")
  info.className = "cm-tooltip-trigger-info"

  const match = value.match(/TRIGGER(?:\.(.+))?/)
  if (match) {
    const [, triggerPath] = match
    if (triggerPath) {
      appendTooltipLine(info, "trigger-path", "Path: ", triggerPath)
    } else {
      appendTooltipLine(info, "trigger-root", "Trigger data")
    }
    appendTooltipLine(
      info,
      "trigger-desc",
      "References workflow trigger input data"
    )
  } else {
    info.textContent = "Trigger reference"
  }

  container.appendChild(info)
}

// Template expression suggestions
export const TEMPLATE_SUGGESTIONS = [
  {
    label: "ACTIONS",
    detail: "Previous action results",
    info: "Access results from previous workflow actions",
  },
  {
    label: "FN",
    detail: "Built-in functions",
    info: "Built-in functions for data processing",
  },
  {
    label: "TRIGGER",
    detail: "Trigger input data",
    info: "Data from the workflow trigger event",
  },
  {
    label: "SECRETS",
    detail: "Workspace secrets",
    info: "Access configured secrets and credentials",
  },
  {
    label: "VARS",
    detail: "Workspace variables",
    info: "Access configured workspace variables",
  },
  {
    label: "ENV",
    detail: "Runtime environment variables",
    info: "Environment variables available at runtime",
  },
  {
    label: "var",
    detail: "Workflow variables",
    info: "Custom variables defined in the workflow",
  },
  {
    label: "foreach",
    detail: "For each item in the array",
    info: "For each item in the array",
  },
]

// Custom keymap for @ key to trigger completions
export function createAtKeyCompletion() {
  return keymap.of([
    {
      key: "@",
      run: (view: EditorView): boolean => {
        // Insert the @ character first
        const pos = view.state.selection.main.head
        view.dispatch({
          changes: { from: pos, insert: "@" },
          selection: { anchor: pos + 1 },
        })

        // Trigger completion after a short delay to allow the @ to be processed
        setTimeout(() => {
          startCompletion(view)
        }, 10)

        return true
      },
    },
  ])
}

// Custom keymap for Escape key to exit editing mode
export function createExitEditModeKeyHandler() {
  return keymap.of([
    {
      key: "Escape",
      run: (view: EditorView): boolean => {
        const currentEditingRange = view.state.field(editingRangeField)
        if (currentEditingRange) {
          // Directly clear the editing state
          view.dispatch({ effects: setEditingRange.of(null) })
          return true
        }
        return false
      },
    },
  ])
}

// Completion functions
export function createMentionCompletion(): (
  context: CompletionContext
) => CompletionResult | null {
  return (context: CompletionContext): CompletionResult | null => {
    const word = context.matchBefore(/@\w*/)
    if (!word) return null
    if (word.from === word.to && !context.explicit) return null

    // Check if we're inside a template expression
    const cursorPos = context.pos
    const templateRange = findTemplateAt(context.state, cursorPos)
    const isInsideTemplate = templateRange !== null

    return {
      from: word.from,
      options: TEMPLATE_SUGGESTIONS.map((suggestion) => ({
        label: `@${suggestion.label}`,
        detail: suggestion.detail,
        info: suggestion.info,
        apply: (
          view: EditorView,
          completion: Completion,
          from: number,
          to: number
        ) => {
          // Special handling for foreach
          if (suggestion.label === "foreach") {
            const itemPlaceholder = "_item_"
            const collectionPlaceholder = "_collection_"
            const foreachExpression = `for var.${itemPlaceholder} in ${collectionPlaceholder}`

            if (isInsideTemplate) {
              // Inside template: just insert and select first placeholder
              view.dispatch({
                changes: { from, to, insert: foreachExpression },
                selection: { anchor: from + 8, head: from + 14 }, // Select "_item_"
              })
            } else {
              // Outside template: wrap with ${{ }} and select first placeholder
              const templateExpression = `\${{ ${foreachExpression} }}`
              const templateStart = from
              const templateEnd = from + templateExpression.length

              // Create editing mark decoration
              const editingMark = Decoration.mark({
                class: "cm-template-pill cm-template-editing",
              })

              view.dispatch({
                changes: { from, to, insert: templateExpression },
                effects: setEditingRange.of(
                  editingMark.range(templateStart, templateEnd)
                ),
                selection: {
                  anchor: from + 12, // Position at start of "_item_" (after "${{ for var.")
                  head: from + 18, // Select "_item_"
                },
              })
            }
            return
          }

          // For contexts that have properties, automatically add a dot to enable immediate property/function completion
          const needsDot =
            suggestion.label === "ACTIONS" ||
            suggestion.label === "FN" ||
            suggestion.label === "SECRETS" ||
            suggestion.label === "VARS" ||
            suggestion.label === "ENV" ||
            suggestion.label === "var"
          const labelWithDot = needsDot
            ? `${suggestion.label}.`
            : suggestion.label

          if (isInsideTemplate) {
            // Inside template: only insert the label without wrapping
            view.dispatch({
              changes: { from, to, insert: labelWithDot },
              selection: { anchor: from + labelWithDot.length },
            })
          } else {
            // Outside template: wrap with ${{ }} and create editing mode
            const templateExpression = `\${{ ${labelWithDot} }}`
            const templateStart = from
            const templateEnd = from + templateExpression.length
            const cursorPosition = from + 4 + labelWithDot.length // Position after "${{ <label>." or "${{ <label>"

            // Create editing mark decoration
            const editingMark = Decoration.mark({
              class: "cm-template-pill cm-template-editing",
            })

            view.dispatch({
              changes: { from, to, insert: templateExpression },
              effects: setEditingRange.of(
                editingMark.range(templateStart, templateEnd)
              ),
              selection: { anchor: cursorPosition },
            })
          }
          // For labels that need dots, trigger completion after a short delay
          if (needsDot) {
            startCompletion(view)
          }
        },
      })),
    }
  }
}
function FunctionTooltip({ fn }: { fn: EditorFunctionRead }) {
  // Function signature
  const params = fn.parameters
    .map((p) => `${p.name}: ${p.type || "any"}`)
    .join(", ")
  const signature = `${fn.name}(${params}) → ${fn.return_type || "any"}`
  return (
    <div className="max-w-[400px] overflow-hidden p-0 text-xs">
      <div className="border-b px-3 py-2 font-mono font-semibold text-foreground">
        {fn.name}
      </div>
      <div className="border-b px-3 py-2 font-mono text-[11px] text-muted-foreground">
        {signature}
      </div>
      <div className="p-3 text-xs leading-6 text-foreground">
        {fn.description || "No description available"}
      </div>
      {/*parameters*/}
      <div className="px-3 py-2 font-mono text-[11px] text-muted-foreground">
        Parameters: {params}
      </div>
      {/*return type*/}
      <div className="px-3 py-2 font-mono text-[11px] text-muted-foreground">
        Returns: {fn.return_type || "any"}
      </div>
    </div>
  )
}
export function createFunctionCompletion(workspaceId: string) {
  return async (
    context: CompletionContext
  ): Promise<CompletionResult | null> => {
    const fnWord = context.matchBefore(/FN\.\w*/)
    if (!fnWord) return null

    try {
      const functions = await fetchFunctions(workspaceId)
      const text = context.state.doc.sliceString(fnWord.from, fnWord.to)
      const partialFunction = text.replace(/^FN\./, "")

      const filteredFunctions = functions.filter((fn) =>
        fn.name.toLowerCase().startsWith(partialFunction.toLowerCase())
      )

      return {
        from: fnWord.from + 3,
        options: filteredFunctions.map((fn) => ({
          label: fn.name,
          detail: fn.return_type || "unknown",
          info: () => {
            const container = document.createElement("div")
            container.className = "cm-function-info-tooltip"
            const root = createRoot(container)
            root.render(<FunctionTooltip fn={fn} />)
            return container
          },
          apply: (
            view: EditorView,
            completion: Completion,
            from: number,
            to: number
          ) => {
            const params = fn.parameters.map((p) => p.name).join(", ")
            const insertText = `${fn.name}(${params})`
            view.dispatch({
              changes: { from, to, insert: insertText },
              selection: {
                anchor: from + fn.name.length + 1,
                head: from + fn.name.length + 1 + params.length,
              },
            })
          },
        })),
      }
    } catch (error) {
      console.warn("Failed to get function completions:", error)
      return null
    }
  }
}

export function createActionCompletion(actions: ActionRead[]) {
  return async (
    context: CompletionContext
  ): Promise<CompletionResult | null> => {
    const actionWord = context.matchBefore(/ACTIONS\.\w*/)
    if (!actionWord) return null

    try {
      const text = context.state.doc.sliceString(actionWord.from, actionWord.to)
      const partialAction = text.replace(/^ACTIONS\./, "")

      const filteredActions = actions.filter((action) =>
        action.ref.toLowerCase().startsWith(partialAction.toLowerCase())
      )

      return {
        from: actionWord.from + 8,
        options: filteredActions.map((action) => ({
          label: action.ref,
          detail: action.type || "action",
          apply: (
            view: EditorView,
            completion: Completion,
            from: number,
            to: number
          ) => {
            view.dispatch({
              changes: { from, to, insert: `${action.ref}.result` },
              selection: { anchor: from + action.ref.length + 7 },
            })
          },
        })),
      }
    } catch (error) {
      console.warn("Failed to get action completions:", error)
      return null
    }
  }
}

export async function fetchSecrets(
  workspaceId: string
): Promise<SecretReadMinimal[]> {
  if (secretsCache.has(workspaceId)) {
    return secretsCache.get(workspaceId)!
  }

  try {
    // Import the secrets function from the client
    const secrets = await secretsListSecrets({
      workspaceId,
      type: ["custom", "ssh_key", "mtls", "ca_cert"],
    })
    secretsCache.set(workspaceId, secrets)
    return secrets
  } catch (error) {
    console.warn("Failed to fetch secrets:", error)
    return []
  }
}

export async function fetchVariables(
  workspaceId: string
): Promise<VariableReadMinimal[]> {
  if (variablesCache.has(workspaceId)) {
    return variablesCache.get(workspaceId)!
  }

  try {
    const variables = await variablesListVariables({
      workspaceId,
    })
    variablesCache.set(workspaceId, variables)
    return variables
  } catch (error) {
    console.warn("Failed to fetch variables:", error)
    return []
  }
}

export function createSecretsCompletion(workspaceId: string) {
  return async (
    context: CompletionContext
  ): Promise<CompletionResult | null> => {
    // Try to match secret key pattern first (SECRETS.secret_name.key)
    const secretKeyWord = context.matchBefore(/SECRETS\.\w+\.\w*/)
    if (secretKeyWord) {
      try {
        const secrets = await fetchSecrets(workspaceId)
        const text = context.state.doc.sliceString(
          secretKeyWord.from,
          secretKeyWord.to
        )

        // Extract secret name and partial key from the text
        const match = text.match(/^SECRETS\.(\w+)\.(\w*)$/)
        if (!match) return null

        const [, secretName, partialKey] = match

        // Find the specific secret
        const secret = secrets.find((s) => s.name === secretName)
        if (!secret || !secret.keys) return null

        // Filter keys based on partial input
        const filteredKeys = secret.keys.filter((key) =>
          key.toLowerCase().startsWith(partialKey.toLowerCase())
        )

        if (filteredKeys.length === 0) return null

        // Calculate the position to insert from (after the last dot)
        const lastDotIndex = text.lastIndexOf(".")
        const keyStartPosition = secretKeyWord.from + lastDotIndex + 1

        return {
          from: keyStartPosition,
          options: filteredKeys.map((key) => ({
            label: key,
            detail: "secret key",
            info: `Secret key: ${secretName}.${key}`,
            apply: (
              view: EditorView,
              completion: Completion,
              from: number,
              to: number
            ) => {
              view.dispatch({
                changes: { from, to, insert: key },
                selection: { anchor: from + key.length },
              })
            },
          })),
        }
      } catch (error) {
        console.warn("Failed to get secret key completions:", error)
        return null
      }
    }

    // Fall back to secret name completion (SECRETS.secret_name)
    const secretWord = context.matchBefore(/SECRETS\.\w*/)
    if (!secretWord) return null

    try {
      const secrets = await fetchSecrets(workspaceId)
      const text = context.state.doc.sliceString(secretWord.from, secretWord.to)
      const partialSecret = text.replace(/^SECRETS\./, "")

      const filteredSecrets = secrets.filter((secret) =>
        secret.name.toLowerCase().startsWith(partialSecret.toLowerCase())
      )

      return {
        from: secretWord.from + 8,
        options: filteredSecrets.map((secret) => {
          const hasKeys = secret.keys && secret.keys.length > 0
          return {
            label: secret.name,
            detail: "secret",
            info: `Secret: ${secret.name}${secret.description ? ` - ${secret.description}` : ""}\nKeys: ${secret.keys?.join(", ") || "none"}`,
            apply: (
              view: EditorView,
              completion: Completion,
              from: number,
              to: number
            ) => {
              // Add dot for secrets that have keys to trigger key completion
              const insertText = hasKeys ? `${secret.name}.` : secret.name

              view.dispatch({
                changes: { from, to, insert: insertText },
                selection: { anchor: from + insertText.length },
              })

              // Trigger key completion for secrets with keys
              if (hasKeys) {
                startCompletion(view)
              }
            },
          }
        }),
      }
    } catch (error) {
      console.warn("Failed to get secrets completions:", error)
      return null
    }
  }
}

export function createVarsCompletion(workspaceId: string) {
  return async (
    context: CompletionContext
  ): Promise<CompletionResult | null> => {
    // Try to match variable key pattern first (VARS.variable_name.key)
    const varKeyWord = context.matchBefore(/VARS\.\w+\.\w*/)
    if (varKeyWord) {
      try {
        const variables = await fetchVariables(workspaceId)
        const text = context.state.doc.sliceString(
          varKeyWord.from,
          varKeyWord.to
        )

        // Extract variable name and partial key from the text
        const match = text.match(/^VARS\.(\w+)\.(\w*)$/)
        if (!match) return null

        const [, variableName, partialKey] = match

        // Find the specific variable
        const variable = variables.find((v) => v.name === variableName)
        if (!variable || !variable.values) return null

        const keys = Object.keys(variable.values)

        // Filter keys based on partial input
        const filteredKeys = keys.filter((key) =>
          key.toLowerCase().startsWith(partialKey.toLowerCase())
        )

        if (filteredKeys.length === 0) return null

        // Calculate the position to insert from (after the last dot)
        const lastDotIndex = text.lastIndexOf(".")
        const keyStartPosition = varKeyWord.from + lastDotIndex + 1

        return {
          from: keyStartPosition,
          options: filteredKeys.map((key) => ({
            label: key,
            detail: "variable key",
            info: `Variable key: ${variableName}.${key}`,
            apply: (
              view: EditorView,
              completion: Completion,
              from: number,
              to: number
            ) => {
              view.dispatch({
                changes: { from, to, insert: key },
                selection: { anchor: from + key.length },
              })
            },
          })),
        }
      } catch (error) {
        console.warn("Failed to get variable key completions:", error)
        return null
      }
    }

    // Fall back to variable name completion (VARS.variable_name)
    const varWord = context.matchBefore(/VARS\.\w*/)
    if (!varWord) return null

    try {
      const variables = await fetchVariables(workspaceId)
      const text = context.state.doc.sliceString(varWord.from, varWord.to)
      const partialVar = text.replace(/^VARS\./, "")

      const filteredVars = variables.filter((variable) =>
        variable.name.toLowerCase().startsWith(partialVar.toLowerCase())
      )

      return {
        from: varWord.from + 5,
        options: filteredVars.map((variable) => {
          const hasKeys =
            variable.values && Object.keys(variable.values).length > 0
          const keys = hasKeys ? Object.keys(variable.values) : []
          return {
            label: variable.name,
            detail: "variable",
            info: `Variable: ${variable.name}${variable.description ? ` - ${variable.description}` : ""}\nKeys: ${keys.join(", ") || "none"}`,
            apply: (
              view: EditorView,
              completion: Completion,
              from: number,
              to: number
            ) => {
              // Add dot for variables that have keys to trigger key completion
              const insertText = hasKeys ? `${variable.name}.` : variable.name

              view.dispatch({
                changes: { from, to, insert: insertText },
                selection: { anchor: from + insertText.length },
              })

              // Trigger key completion for variables with keys
              if (hasKeys) {
                startCompletion(view)
              }
            },
          }
        }),
      }
    } catch (error) {
      console.warn("Failed to get variables completions:", error)
      return null
    }
  }
}

export function createEnvCompletion() {
  return async (
    context: CompletionContext
  ): Promise<CompletionResult | null> => {
    // Try to match nested workflow properties first (ENV.workflow.property)
    const workflowPropWord = context.matchBefore(/ENV\.workflow\.\w*/)
    if (workflowPropWord) {
      const workflowProperties = [
        {
          label: "start_time",
          detail: "Workflow start time",
          info: "ISO timestamp when the workflow execution started",
        },
        {
          label: "dispatch_type",
          detail: "Dispatch type",
          info: "How the workflow was triggered (e.g., 'manual', 'webhook')",
        },
        {
          label: "execution_id",
          detail: "Execution ID",
          info: "Unique identifier for this workflow execution",
        },
        {
          label: "run_id",
          detail: "Run ID",
          info: "Unique identifier for this workflow run",
        },
        {
          label: "trigger_type",
          detail: "Trigger type",
          info: "Type of trigger that initiated this workflow ('manual', 'scheduled', 'webhook', 'case' or 'form')",
        },
        {
          label: "url",
          detail: "Workflow URL",
          info: "Public URL of the workflow in the Tracecat web app",
        },
        {
          label: "execution_url",
          detail: "Execution URL",
          info: "Public URL of this workflow execution in the Tracecat web app",
        },
      ]

      const text = context.state.doc.sliceString(
        workflowPropWord.from,
        workflowPropWord.to
      )
      const partialProp = text.replace(/^ENV\.workflow\./, "")

      const filteredProps = workflowProperties.filter((prop) =>
        prop.label.toLowerCase().startsWith(partialProp.toLowerCase())
      )

      return {
        from: workflowPropWord.from + 13, // "ENV.workflow.".length
        options: filteredProps.map((prop) => ({
          label: prop.label,
          detail: prop.detail,
          info: prop.info,
          apply: (
            view: EditorView,
            completion: Completion,
            from: number,
            to: number
          ) => {
            view.dispatch({
              changes: { from, to, insert: prop.label },
              selection: { anchor: from + prop.label.length },
            })
          },
        })),
      }
    }

    // Fall back to top-level ENV properties
    const envWord = context.matchBefore(/ENV\.\w*/)
    if (!envWord) return null

    // Based on DSLEnvironment from workflow.py, provide common environment variables
    const envSuggestions = [
      {
        label: "workflow",
        detail: "Workflow metadata",
        info: "Contains workflow execution metadata (start_time, dispatch_type, execution_id, run_id, trigger_type, url, execution_url)",
        hasChildren: true,
      },
      {
        label: "environment",
        detail: "Target environment",
        info: "The current workflow environment (e.g., 'default', 'production')",
        hasChildren: false,
      },
      {
        label: "workspace_id",
        detail: "Workspace ID",
        info: "ID of the workspace the workflow runs in",
        hasChildren: false,
      },
      {
        label: "app_url",
        detail: "App URL",
        info: "Public base URL of the Tracecat web app (no trailing slash)",
        hasChildren: false,
      },
      {
        label: "workspace_url",
        detail: "Workspace URL",
        info: "Public URL of the workspace the workflow runs in",
        hasChildren: false,
      },
      {
        label: "registry_version",
        detail: "Registry version",
        info: "The registry version used for this workflow",
        hasChildren: false,
      },
    ]

    const text = context.state.doc.sliceString(envWord.from, envWord.to)
    const partialEnv = text.replace(/^ENV\./, "")

    const filteredSuggestions = envSuggestions.filter((suggestion) =>
      suggestion.label.toLowerCase().startsWith(partialEnv.toLowerCase())
    )

    return {
      from: envWord.from + 4,
      options: filteredSuggestions.map((suggestion) => ({
        label: suggestion.label,
        detail: suggestion.detail,
        info: suggestion.info,
        apply: (
          view: EditorView,
          completion: Completion,
          from: number,
          to: number
        ) => {
          // Add dot for properties that have children to trigger nested completion
          const insertText = suggestion.hasChildren
            ? `${suggestion.label}.`
            : suggestion.label

          view.dispatch({
            changes: { from, to, insert: insertText },
            selection: { anchor: from + insertText.length },
          })

          // Trigger completion for nested properties
          if (suggestion.hasChildren) {
            startCompletion(view)
          }
        },
      })),
    }
  }
}

export function createVarCompletion(
  forEachExpressions?: string | string[] | null | undefined
) {
  return async (
    context: CompletionContext
  ): Promise<CompletionResult | null> => {
    const varWord = context.matchBefore(/var\.\w*/)
    if (!varWord) return null

    // Parse variables from the current form's for_each expressions
    const parsedVariables = parseVariablesFromForEach(forEachExpressions)

    // Add common variable patterns as fallback if no parsed variables
    const fallbackVariables = new Set<string>([
      "item",
      "index",
      "key",
      "value",
      "element",
      "entry",
      "record",
      "data",
    ])

    // Use parsed variables if available, otherwise fall back to common patterns
    const variables =
      parsedVariables.size > 0 ? parsedVariables : fallbackVariables

    const text = context.state.doc.sliceString(varWord.from, varWord.to)
    const partialVar = text.replace(/^var\./, "")

    const filteredVars = Array.from(variables).filter((varName) =>
      varName.toLowerCase().startsWith(partialVar.toLowerCase())
    )

    return {
      from: varWord.from + 4,
      options: filteredVars.map((varName) => ({
        label: varName,
        detail: parsedVariables.has(varName) ? "loop variable" : "variable",
        info: parsedVariables.has(varName)
          ? `Loop variable from for_each: ${varName}`
          : `Common loop variable: ${varName}`,
        apply: (
          view: EditorView,
          completion: Completion,
          from: number,
          to: number
        ) => {
          view.dispatch({
            changes: { from, to, insert: varName },
            selection: { anchor: from + varName.length },
          })
        },
      })),
    }
  }
}

/**
 * Calculate accurate click position within a template pill using CodeMirror's coordinate system
 */
function getAccurateClickPosition(
  event: MouseEvent,
  view: EditorView,
  templateRange: { from: number; to: number },
  offset: { start: number; end: number }
): number {
  try {
    // Get the rendered coordinates for the template start and end
    const startCoords = view.coordsAtPos(templateRange.from)
    const endCoords = view.coordsAtPos(templateRange.to)

    if (!startCoords || !endCoords) {
      // Fallback to end of content if coordinates unavailable
      return templateRange.to - offset.end
    }

    // Calculate relative position based on actual rendered coordinates
    const totalWidth = endCoords.left - startCoords.left
    const clickOffset = event.clientX - startCoords.left

    // Ensure click is within bounds (0 to 1)
    const relativePosition = Math.max(0, Math.min(1, clickOffset / totalWidth))

    // Map to content area (excluding "${{" and "}}")
    const innerStart = templateRange.from + offset.start
    const innerEnd = templateRange.to - offset.end
    const contentLength = innerEnd - innerStart

    // Calculate final position within the editable content
    const contentPosition = Math.floor(relativePosition * contentLength)
    return innerStart + contentPosition
  } catch (error) {
    console.warn("Failed to calculate accurate click position:", error)
    // Fallback to end of content
    return templateRange.to - offset.end
  }
}

// Click handler for template pills
export function createPillClickHandler() {
  return (event: MouseEvent, view: EditorView): boolean => {
    const pos = view.posAtCoords({ x: event.clientX, y: event.clientY })
    if (!pos) return false

    const clickedTemplateRange = findTemplateAt(view.state, pos)
    const currentEditingRange = view.state.field(editingRangeField)

    // User clicked on a template pill, AND
    // Either no pill is currently being edited, OR the clicked pill is different from the one being edited
    if (
      clickedTemplateRange &&
      (!currentEditingRange ||
        clickedTemplateRange.from !== currentEditingRange.from)
    ) {
      event.preventDefault()

      const editingMark = Decoration.mark({
        class: "cm-template-pill cm-template-editing",
      })

      // Calculate accurate cursor position based on click coordinates
      const offset = { start: 3, end: 2 }
      const adjustedPos = getAccurateClickPosition(
        event,
        view,
        clickedTemplateRange,
        offset
      )

      view.dispatch({
        effects: setEditingRange.of(
          editingMark.range(clickedTemplateRange.from, clickedTemplateRange.to)
        ),
        selection: { anchor: adjustedPos },
      })
      return true
    }

    if (!clickedTemplateRange && currentEditingRange) {
      view.dispatch({ effects: setEditingRange.of(null) })
    }

    return false
  }
}

// Blur handler to clear editing state
export function createBlurHandler() {
  return (_: FocusEvent, view: EditorView): boolean => {
    const currentEditingRange = view.state.field(editingRangeField)
    if (currentEditingRange) {
      view.dispatch({ effects: setEditingRange.of(null) })
    }
    return false
  }
}

export const pillKeybinds: KeyBinding[] = [
  {
    key: "ArrowLeft",
    run: enhancedCursorLeft,
  },
  {
    key: "ArrowRight",
    run: enhancedCursorRight,
  },
  {
    key: "Enter",
    run: (view: EditorView): boolean => {
      const currentEditingRange = view.state.field(editingRangeField)
      if (currentEditingRange) {
        // Clear editing state on Enter key
        view.dispatch({ effects: setEditingRange.of(null) })
        return true
      }
      return false
    },
  },
]

const coreKeybinds: KeyBinding[] = [
  ...closeBracketsKeymap,
  ...standardKeymap,
  ...historyKeymap,
  ...completionKeymap,
]

export function createCoreKeymap(...extraKeymaps: KeyBinding[]) {
  return keymap.of([...coreKeybinds, indentWithTab, ...extraKeymaps])
}

/** The core keys without Tab, which then moves to the next field. */
export const proseKeymap = keymap.of(coreKeybinds)

export function createAutocomplete({
  workspaceId,
  actions,
  forEach,
}: {
  workspaceId: string
  actions: Record<string, ActionRead>
  forEach: string | string[] | null | undefined
}) {
  return autocompletion({
    override: [
      createMentionCompletion(),
      createFunctionCompletion(workspaceId),
      createActionCompletion(Object.values(actions).map((a) => a)),
      createVarCompletion(forEach),
      createSecretsCompletion(workspaceId),
      createVarsCompletion(workspaceId),
      createEnvCompletion(),
    ],
  })
}

// Common theme for template pills
export const templatePillTheme = EditorView.theme({
  ".cm-template-pill": {
    backgroundColor: "hsl(var(--syntax-action) / 0.15)",
    color: "hsl(var(--syntax-template))",
    padding: "0.075em 0.3em",
    borderRadius: "0.25rem",
    border: "0.5px solid hsl(var(--syntax-action) / 0.3)",
    cursor: "pointer",
    display: "inline-flex",
    alignItems: "center",
    verticalAlign: "baseline",
    lineHeight: "1.2",
    transition: "all 0.15s ease-in-out",
    position: "relative",
    zIndex: "1",
    minWidth: "fit-content",
    flexShrink: "0",
    fontFamily: "ui-monospace, monospace",
  },
  ".cm-template-pill:hover": {
    backgroundColor: "hsl(var(--syntax-action) / 0.25)",
    borderColor: "hsl(var(--syntax-action) / 0.5)",
    zIndex: "2",
  },
  ".cm-template-error": {
    backgroundColor: "hsl(var(--syntax-local-variable) / 0.2)",
    border: "1px solid hsl(var(--syntax-local-variable) / 0.5)",
    color: "hsl(var(--syntax-local-variable))",
  },
  ".cm-template-error-icon": {
    color: "hsl(var(--syntax-local-variable))",
    fontSize: "0.8em",
    marginLeft: "0.2em",
    fontWeight: "bold",
  },
  ".cm-template-error-fallback": {
    backgroundColor: "hsl(var(--syntax-local-variable) / 0.3)",
    border: "1px solid hsl(var(--syntax-local-variable) / 0.7)",
    color: "hsl(var(--syntax-local-variable))",
    fontStyle: "italic",
  },
  ".cm-template-editing": {
    padding: "0 0.6em !important",
    border: "1px solid hsl(var(--syntax-action) / 0.8)",
    backgroundColor: "hsl(var(--syntax-action) / 0.1)",
    outline: "none",
    transform: "none",
  },
  // Context-specific styling
  ".cm-template-pill.cm-context-actions": {
    color: "hsl(var(--syntax-action)) !important",
    fontWeight: "600",
  },
  ".cm-template-pill.cm-context-fn": {
    color: "hsl(var(--syntax-function)) !important",
    fontWeight: "600",
  },
  ".cm-template-pill.cm-context-env": {
    color: "hsl(var(--syntax-string)) !important",
    fontWeight: "600",
  },
  ".cm-template-pill.cm-context-secrets": {
    color: "hsl(var(--syntax-secret)) !important",
    fontWeight: "600",
  },
  ".cm-template-pill.cm-context-vars": {
    color: "hsl(var(--syntax-variable)) !important",
    fontWeight: "600",
  },
  ".cm-template-pill.cm-context-var": {
    color: "hsl(var(--syntax-local-variable)) !important",
    fontWeight: "600",
  },
  ".cm-expression-node-tooltip": {
    backgroundColor: "hsl(var(--popover))",
    color: "hsl(var(--popover-foreground))",
    border: "0.5px solid hsl(var(--border))",
    borderRadius: "6px",
    padding: "8px 12px",
    fontSize: "12px",
    maxWidth: "300px",
    boxShadow:
      "0 4px 6px -1px rgba(0, 0, 0, 0.1), 0 2px 4px -1px rgba(0, 0, 0, 0.06)",
    fontFamily: "ui-sans-serif, system-ui, sans-serif",
  },
  ".cm-expression-node-tooltip .cm-tooltip-header": {
    fontWeight: "600",
    marginBottom: "6px",
    color: "hsl(var(--foreground))",
    borderBottom: "1px solid hsl(var(--border))",
    paddingBottom: "4px",
    fontFamily: "ui-monospace, monospace",
  },
  ".cm-tooltip-action-info": {
    color: "hsl(var(--syntax-action))",
  },
  ".cm-tooltip-action-info .action-ref": {
    marginBottom: "2px",
  },
  ".cm-tooltip-action-info .action-prop": {
    marginBottom: "2px",
    color: "hsl(var(--syntax-function))",
  },
  ".cm-tooltip-action-info .action-desc": {
    fontSize: "11px",
    color: "hsl(var(--muted-foreground))",
    fontStyle: "italic",
  },
  ".cm-tooltip-function-info": {
    color: "hsl(var(--muted-foreground))",
  },
  ".cm-tooltip-function-info .function-name": {
    marginBottom: "2px",
  },
  ".cm-tooltip-function-info .function-params": {
    marginBottom: "2px",
    color: "hsl(var(--syntax-function))",
    fontSize: "11px",
  },
  ".cm-tooltip-function-info .function-params code": {
    backgroundColor: "hsl(var(--syntax-function) / 0.2)",
    padding: "1px 4px",
    borderRadius: "3px",
    fontFamily: "ui-monospace, monospace",
  },
  ".cm-tooltip-function-info .function-desc": {
    fontSize: "11px",
    color: "hsl(var(--muted-foreground))",
    fontStyle: "italic",
  },
  ".cm-tooltip-function-info .function-description": {
    fontSize: "11px",
    color: "hsl(var(--foreground))",
    marginTop: "4px",
  },
  ".cm-tooltip-secret-info": {
    color: "hsl(var(--syntax-secret))",
  },
  ".cm-tooltip-secret-info .secret-name": {
    marginBottom: "2px",
  },
  ".cm-tooltip-secret-info .secret-key": {
    marginBottom: "2px",
    color: "hsl(var(--syntax-secret))",
  },
  ".cm-tooltip-secret-info .secret-desc": {
    fontSize: "11px",
    color: "hsl(var(--muted-foreground))",
    fontStyle: "italic",
  },
  ".cm-tooltip-vars-info": {
    color: "hsl(var(--syntax-variable))",
  },
  ".cm-tooltip-vars-info .vars-name": {
    marginBottom: "2px",
  },
  ".cm-tooltip-vars-info .vars-key": {
    marginBottom: "2px",
    color: "hsl(var(--syntax-variable))",
  },
  ".cm-tooltip-vars-info .vars-desc": {
    fontSize: "11px",
    color: "hsl(var(--muted-foreground))",
    fontStyle: "italic",
  },
  ".cm-tooltip-env-info": {
    color: "hsl(var(--syntax-string))",
  },
  ".cm-tooltip-env-info .env-path": {
    marginBottom: "2px",
  },
  ".cm-tooltip-env-info .env-desc": {
    fontSize: "11px",
    color: "hsl(var(--muted-foreground))",
    fontStyle: "italic",
  },
  ".cm-tooltip-trigger-info": {
    color: "hsl(var(--syntax-trigger))",
  },
  ".cm-tooltip-trigger-info .trigger-path": {
    marginBottom: "2px",
  },
  ".cm-tooltip-trigger-info .trigger-root": {
    marginBottom: "2px",
  },
  ".cm-tooltip-trigger-info .trigger-desc": {
    fontSize: "11px",
    color: "hsl(var(--muted-foreground))",
    fontStyle: "italic",
  },
  ".cm-tooltip-generic-info": {
    color: "hsl(var(--foreground))",
    fontSize: "11px",
  },
})

export const EDITOR_STYLE = `
  rounded-md text-xs focus-visible:outline-none
  [&_.cm-editor]:rounded-md
  [&_.cm-editor]:border-0
  [&_.cm-focused]:outline-none
  [&_.cm-focused]:ring-2
  [&_.cm-focused]:ring-ring
  [&_.cm-focused]:ring-offset-2
  [&_.cm-scroller]:rounded-md
  [&_.cm-tooltip]:rounded-md
  [&_.cm-tooltip]:border
  [&_.cm-tooltip]:border-border
  [&_.cm-tooltip-autocomplete]:rounded-sm
  [&_.cm-tooltip-autocomplete]:border
  [&_.cm-tooltip-autocomplete]:border-input
  [&_.cm-tooltip-autocomplete]:p-0.5
  [&_.cm-tooltip-autocomplete]:shadow-md
  [&_.cm-tooltip-autocomplete>ul]:rounded-sm
  [&_.cm-tooltip-autocomplete>ul>li]:flex
  [&_.cm-tooltip-autocomplete>ul>li]:min-h-5
  [&_.cm-tooltip-autocomplete>ul>li]:items-center
  [&_.cm-tooltip-autocomplete>ul>li]:rounded-sm
  [&_.cm-tooltip-autocomplete>ul>li[aria-selected=true]]:bg-sky-200/50
  [&_.cm-tooltip-autocomplete>ul>li[aria-selected=true]]:text-accent-foreground
  [&_.cm-tooltip-autocomplete>ul>li]:py-2.5
  [&_.cm-function-info-tooltip]:shadow-md
`

/** Gives a plain text box the colors of the CodeMirror light and dark themes. */
export const EDITOR_SURFACE_STYLE =
  "border-[0.5px] border-border bg-white dark:bg-[#282c34] dark:text-[#abb2bf]"
