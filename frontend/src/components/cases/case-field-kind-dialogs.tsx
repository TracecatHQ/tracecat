"use client"

import { closeBrackets } from "@codemirror/autocomplete"
import { history } from "@codemirror/commands"
import { json } from "@codemirror/lang-json"
import { bracketMatching } from "@codemirror/language"
import { type Diagnostic, linter, lintGutter } from "@codemirror/lint"
import { EditorView } from "@codemirror/view"
import CodeMirror from "@uiw/react-codemirror"
import { useTheme } from "next-themes"
import {
  type ComponentPropsWithoutRef,
  forwardRef,
  useCallback,
  useEffect,
  useMemo,
  useState,
} from "react"
import { CaseDescriptionEditor } from "@/components/cases/case-description-editor"
import { tracecatSyntaxHighlighting } from "@/components/editor/codemirror/syntax-highlight"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  nonDismissableDialogProps,
} from "@/components/ui/dialog"
import { cn } from "@/lib/utils"

// The expandable field editors (long text, JSON) open in panel dialogs sized
// to their editor. A draft is lost on close, so only the close button, Escape
// or Save ends one.

// -- Long text dialog --

interface LongTextFieldDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  fieldLabel: string
  initialValue: string
  onSave: (value: string) => void
}

/**
 * Dialog for editing a LONG_TEXT case field using the rich-text editor.
 */
export function LongTextFieldDialog({
  open,
  onOpenChange,
  fieldLabel,
  initialValue,
  onSave,
}: LongTextFieldDialogProps) {
  const [draft, setDraft] = useState(initialValue)

  useEffect(() => {
    if (open) {
      setDraft(initialValue)
    }
  }, [open, initialValue])

  const handleSave = useCallback(() => {
    onSave(draft)
    onOpenChange(false)
  }, [draft, onSave, onOpenChange])

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        size="xl"
        className="w-[calc(100vw-2rem)] max-w-5xl"
        {...nonDismissableDialogProps}
      >
        <DialogHeader>
          <DialogTitle className="truncate">{fieldLabel}</DialogTitle>
          <DialogDescription>
            Edit the rich text content for this field.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <CaseDescriptionEditor
            className="case-description-editor--dialog flex-1"
            initialContent={draft}
            onChange={setDraft}
            autoFocus
          />
        </DialogBody>
        <DialogFooter>
          <Button size="sm" onClick={handleSave}>
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// -- JSON dialog --

function jsonLinter(view: EditorView): Diagnostic[] {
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

interface JsonFieldDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  fieldLabel: string
  initialValue: unknown
  onSave: (value: unknown) => void
}

/**
 * Dialog for editing a JSONB case field using a CodeMirror JSON editor
 * with syntax highlighting, linting, and validation.
 */
export function JsonFieldDialog({
  open,
  onOpenChange,
  fieldLabel,
  initialValue,
  onSave,
}: JsonFieldDialogProps) {
  const { resolvedTheme } = useTheme()
  const codeMirrorTheme = resolvedTheme === "dark" ? "dark" : "light"
  const serialized =
    initialValue === null || initialValue === undefined
      ? ""
      : JSON.stringify(initialValue, null, 2)

  const [draft, setDraft] = useState(serialized)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (open) {
      setDraft(serialized)
      setError(null)
    }
  }, [open, serialized])

  const validate = useCallback((val: string): boolean => {
    if (val.trim() === "") return true
    try {
      JSON.parse(val)
      return true
    } catch {
      return false
    }
  }, [])

  const handleSave = useCallback(() => {
    if (!validate(draft)) {
      setError("Invalid JSON")
      return
    }
    const trimmed = draft.trim()
    onSave(trimmed === "" ? null : JSON.parse(trimmed))
    onOpenChange(false)
  }, [draft, validate, onSave, onOpenChange])

  const extensions = useMemo(
    () => [
      json(),
      tracecatSyntaxHighlighting,
      lintGutter(),
      linter(jsonLinter),
      history(),
      bracketMatching(),
      closeBrackets(),
      EditorView.theme({
        ".cm-content": { fontFamily: "monospace", fontSize: "13px" },
        ".cm-scroller": { overflow: "auto" },
      }),
    ],
    []
  )

  const isValid = validate(draft)

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        size="lg"
        className="max-w-2xl"
        {...nonDismissableDialogProps}
      >
        <DialogHeader>
          <DialogTitle className="truncate">{fieldLabel}</DialogTitle>
          <DialogDescription>
            Edit the JSON value for this field.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <CodeMirror
            value={draft}
            onChange={(val) => {
              setDraft(val)
              if (error) setError(validate(val) ? null : "Invalid JSON")
            }}
            height="auto"
            theme={codeMirrorTheme}
            extensions={extensions}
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
            className="rounded-md border font-mono text-sm [&_.cm-editor]:min-h-[400px]"
          />
          {error && <p className="text-xs text-destructive">{error}</p>}
        </DialogBody>
        <DialogFooter>
          <Button size="sm" onClick={handleSave} disabled={!isValid}>
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// -- Inline renderers for the case panel --

interface ExpandFieldCellProps
  extends Omit<ComponentPropsWithoutRef<typeof Button>, "children"> {
  hasValue: boolean
}

/**
 * Inline cell for expandable fields (LONG_TEXT, JSONB): shows "Expand" or "Add..." button.
 */
export const ExpandFieldCell = forwardRef<
  HTMLButtonElement,
  ExpandFieldCellProps
>(({ hasValue, className, ...props }, ref) => (
  <Button
    ref={ref}
    variant="ghost"
    size="sm"
    className={cn(
      "h-7 w-full justify-end px-2 text-sm font-normal text-muted-foreground",
      className
    )}
    {...props}
  >
    {hasValue ? "Expand" : "Add..."}
  </Button>
))
ExpandFieldCell.displayName = "ExpandFieldCell"
