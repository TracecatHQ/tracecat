import {
  autocompletion,
  type CompletionContext,
  type CompletionResult,
} from "@codemirror/autocomplete"
import { hoverTooltip } from "@codemirror/view"
import { createTemplateRegex } from "@/lib/expressions"

/** An expression a field takes, such as `case.id` in a triage prompt. */
export interface NamedExpression {
  name: string
  description: string
}

/**
 * Completes a fixed list of expressions on "@", or inside `${{ }}`. For fields
 * that do not take the workflow builder's contexts.
 */
export function createNamedExpressionCompletion(
  expressions: readonly NamedExpression[]
) {
  return autocompletion({
    icons: false,
    override: [(context) => completeNamedExpression(context, expressions)],
  })
}

/** The completions at a position, exported for tests. */
export function completeNamedExpression(
  context: CompletionContext,
  expressions: readonly NamedExpression[]
): CompletionResult | null {
  const typed = context.matchBefore(/\$\{\{\s*@?[\w.]*|@[\w.]*/)
  if (!typed) {
    return null
  }
  const from = typed.to - (/[\w.]*$/.exec(typed.text)?.[0].length ?? 0)
  return {
    from,
    validFor: /^[\w.]*$/,
    options: expressions.map(({ name, description }) => ({
      label: name,
      info: description,
      apply: (view, _completion, _from, to) => {
        const closing = /^\s*\}\}/.exec(view.state.sliceDoc(to, to + 20))
        const insideBraces = typed.text.startsWith("$")
        const end = insideBraces && closing ? to + closing[0].length : to
        const insert = `\${{ ${name} }}`
        view.dispatch({
          changes: { from: typed.from, to: end, insert },
          selection: { anchor: typed.from + insert.length },
          userEvent: "input.complete",
        })
      },
    })),
  }
}

/** Shows what an expression stands for while the pointer is on it. */
export function createNamedExpressionHover(
  expressions: readonly NamedExpression[]
) {
  return hoverTooltip((view, pos) => {
    const line = view.state.doc.lineAt(pos)
    for (const match of line.text.matchAll(createTemplateRegex())) {
      const from = line.from + match.index
      const to = from + match[0].length
      const known = expressions.find(({ name }) => name === match[1].trim())
      if (known && pos >= from && pos <= to) {
        return {
          pos: from,
          end: to,
          above: true,
          create: () => {
            const dom = document.createElement("div")
            dom.className = "cm-expression-node-tooltip"
            dom.textContent = known.description
            return { dom }
          },
        }
      }
    }
    return null
  })
}
