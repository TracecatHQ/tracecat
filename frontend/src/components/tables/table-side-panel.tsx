"use client"

import { closeBrackets } from "@codemirror/autocomplete"
import { history } from "@codemirror/commands"
import { json } from "@codemirror/lang-json"
import {
  bracketMatching,
  defaultHighlightStyle,
  syntaxHighlighting,
} from "@codemirror/language"
import { type Diagnostic, linter, lintGutter } from "@codemirror/lint"
import { EditorView } from "@codemirror/view"
import CodeMirror from "@uiw/react-codemirror"
import { useTheme } from "next-themes"
import {
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useState,
} from "react"
import { useTablePanel } from "@/components/tables/table-panel-context"
import { SimpleEditor } from "@/components/tiptap-templates/simple/simple-editor"
import { Button } from "@/components/ui/button"
import { DialogBody, DialogFooter } from "@/components/ui/dialog"
import { cn } from "@/lib/utils"

/**
 * Where the panel content renders: `panel` fills a docked pane or drawer with
 * its own footer strip; `dialog` lays out as a panel dialog's body and footer.
 */
export type TableSidePanelVariant = "panel" | "dialog"

/**
 * Body plus optional footer, shaped for the host. A dialog already has a
 * close button, so its footer carries Save alone.
 */
function PanelFrame({
  variant,
  footer,
  error,
  children,
}: {
  variant: TableSidePanelVariant
  footer?: ReactNode
  error?: string | null
  children: ReactNode
}) {
  if (variant === "dialog") {
    return (
      <>
        <DialogBody>
          {children}
          {error && <p className="text-xs text-destructive">{error}</p>}
        </DialogBody>
        {footer && <DialogFooter>{footer}</DialogFooter>}
      </>
    )
  }
  return (
    <div className="flex h-full flex-col">
      <div className="flex-1 overflow-hidden p-4">{children}</div>
      {error && (
        <div className="shrink-0 px-4 pb-2">
          <p className="text-xs text-destructive">{error}</p>
        </div>
      )}
      {footer && (
        <div className="flex shrink-0 items-center justify-end gap-2 border-t px-4 py-3">
          {footer}
        </div>
      )}
    </div>
  )
}

/** CodeMirror sizing per host: fill the pane, or grow inside the dialog body. */
function codeMirrorLayout(variant: TableSidePanelVariant) {
  return variant === "dialog"
    ? {
        height: "auto",
        className:
          "rounded-md border font-mono text-xs [&_.cm-editor]:min-h-[360px]",
      }
    : {
        height: "100%",
        className: "h-full overflow-auto rounded-md border font-mono text-xs",
      }
}

function jsonSheetLinter(view: EditorView): Diagnostic[] {
  const content = view.state.doc.toString()
  if (!content.trim()) return []
  try {
    JSON.parse(content)
    return []
  } catch (err) {
    const msg = err instanceof Error ? err.message : "Invalid JSON"
    const posMatch = msg.match(/position (\d+)/)
    const pos = posMatch ? Number.parseInt(posMatch[1], 10) : 0
    const from = Math.min(pos, content.length)
    const to = Math.min(from + 1, content.length)
    return [{ from, to, severity: "error", message: msg, source: "json" }]
  }
}

/** The open cell value's viewer or editor, laid out for `variant`. */
export function TableSidePanelContent({
  variant = "panel",
}: {
  variant?: TableSidePanelVariant
}) {
  const { panelContent } = useTablePanel()

  if (!panelContent) return null

  switch (panelContent.mode) {
    case "view-json":
      return <ViewJsonPanel value={panelContent.value} variant={variant} />
    case "view-text":
      return (
        <ViewTextPanel
          value={String(panelContent.value ?? "")}
          variant={variant}
        />
      )
    case "edit-text":
      return (
        <EditTextPanel
          value={String(panelContent.value ?? "")}
          onSave={panelContent.onSave}
          variant={variant}
        />
      )
    case "edit-json":
      return (
        <EditJsonPanel
          value={panelContent.value}
          onSave={panelContent.onSave}
          variant={variant}
        />
      )
  }
}

const viewJsonExtensions = [
  json(),
  lintGutter(),
  syntaxHighlighting(defaultHighlightStyle),
  bracketMatching(),
  EditorView.theme({
    ".cm-content": { fontFamily: "monospace", fontSize: "12px" },
    ".cm-scroller": { overflow: "auto" },
  }),
]

function ViewJsonPanel({
  value,
  variant,
}: {
  value: unknown
  variant: TableSidePanelVariant
}) {
  const { resolvedTheme } = useTheme()
  const codeMirrorTheme = resolvedTheme === "dark" ? "dark" : "light"
  const serialized =
    typeof value === "string"
      ? value
      : value === null || value === undefined
        ? ""
        : JSON.stringify(value, null, 2)

  const layout = codeMirrorLayout(variant)

  return (
    <PanelFrame variant={variant}>
      <CodeMirror
        value={serialized}
        readOnly={true}
        editable={false}
        height={layout.height}
        extensions={viewJsonExtensions}
        theme={codeMirrorTheme}
        basicSetup={{
          lineNumbers: true,
          foldGutter: true,
          highlightActiveLine: false,
          bracketMatching: false,
          closeBrackets: false,
          history: false,
          defaultKeymap: false,
          syntaxHighlighting: false,
          autocompletion: false,
        }}
        className={layout.className}
      />
    </PanelFrame>
  )
}

/** The text editor without its toolbar or Save: for viewers who cannot edit. */
function ViewTextPanel({
  value,
  variant,
}: {
  value: string
  variant: TableSidePanelVariant
}) {
  return (
    <PanelFrame variant={variant}>
      <div className={cn(variant === "panel" && "h-full overflow-y-auto")}>
        <SimpleEditor value={value} editable={false} showToolbar={false} />
      </div>
    </PanelFrame>
  )
}

function EditTextPanel({
  value,
  onSave,
  variant,
}: {
  value: string
  onSave?: (value: unknown) => void
  variant: TableSidePanelVariant
}) {
  const { closePanel } = useTablePanel()
  const [localValue, setLocalValue] = useState(value)

  // Reset when value changes (new cell opened)
  useEffect(() => {
    setLocalValue(value)
  }, [value])

  return (
    <PanelFrame
      variant={variant}
      footer={
        <>
          {variant === "panel" && (
            <Button variant="outline" size="sm" onClick={closePanel}>
              Cancel
            </Button>
          )}
          <Button
            size="sm"
            onClick={() => {
              onSave?.(localValue)
              closePanel()
            }}
          >
            Save
          </Button>
        </>
      }
    >
      <div className={cn(variant === "panel" && "h-full overflow-y-auto")}>
        <SimpleEditor
          value={localValue}
          onChange={setLocalValue}
          editable={true}
          showToolbar={true}
          autoFocus
        />
      </div>
    </PanelFrame>
  )
}

function EditJsonPanel({
  value,
  onSave,
  variant,
}: {
  value: unknown
  onSave?: (parsed: unknown) => void
  variant: TableSidePanelVariant
}) {
  const { closePanel } = useTablePanel()
  const { resolvedTheme } = useTheme()
  const codeMirrorTheme = resolvedTheme === "dark" ? "dark" : "light"

  const serialized =
    typeof value === "string"
      ? value
      : value === null || value === undefined
        ? ""
        : JSON.stringify(value, null, 2)

  const [localValue, setLocalValue] = useState(serialized)
  const [error, setError] = useState<string | null>(null)

  // Reset when value changes (new cell opened)
  useEffect(() => {
    setLocalValue(serialized)
    setError(null)
  }, [serialized])

  const handleSave = useCallback(() => {
    const trimmed = localValue.trim()
    if (trimmed === "") {
      onSave?.(null)
      closePanel()
      return
    }
    try {
      const parsed = JSON.parse(trimmed)
      setError(null)
      onSave?.(parsed)
      closePanel()
    } catch {
      setError("Invalid JSON")
    }
  }, [localValue, onSave, closePanel])

  const extensions = useMemo(
    () => [
      json(),
      lintGutter(),
      linter(jsonSheetLinter),
      history(),
      bracketMatching(),
      closeBrackets(),
      EditorView.theme({
        ".cm-content": { fontFamily: "monospace", fontSize: "12px" },
        ".cm-scroller": { overflow: "auto" },
      }),
    ],
    []
  )

  const layout = codeMirrorLayout(variant)

  return (
    <PanelFrame
      variant={variant}
      error={error}
      footer={
        <>
          {variant === "panel" && (
            <Button variant="outline" size="sm" onClick={closePanel}>
              Cancel
            </Button>
          )}
          <Button size="sm" onClick={handleSave}>
            Save
          </Button>
        </>
      }
    >
      <CodeMirror
        value={localValue}
        onChange={(val) => {
          setLocalValue(val)
          if (error) {
            try {
              JSON.parse(val)
              setError(null)
            } catch {
              // keep error
            }
          }
        }}
        height={layout.height}
        extensions={extensions}
        theme={codeMirrorTheme}
        autoFocus
        basicSetup={{
          lineNumbers: true,
          foldGutter: true,
          highlightActiveLine: true,
          bracketMatching: false,
          closeBrackets: false,
          history: false,
          defaultKeymap: true,
          syntaxHighlighting: true,
          autocompletion: false,
        }}
        className={layout.className}
      />
    </PanelFrame>
  )
}
