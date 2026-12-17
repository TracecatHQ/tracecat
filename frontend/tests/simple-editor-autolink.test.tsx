import { fireEvent } from "@testing-library/react"
import { TaskItem, TaskList } from "@tiptap/extension-list"
import { Table } from "@tiptap/extension-table"
import { TableCell } from "@tiptap/extension-table-cell"
import { TableHeader } from "@tiptap/extension-table-header"
import { TableRow } from "@tiptap/extension-table-row"
import { Editor } from "@tiptap/react"
import { StarterKit } from "@tiptap/starter-kit"
import {
  createEditorMarkdown,
  getAutomaticLinkOptions,
} from "@/components/tiptap-templates/simple/editor-linking"

const URL = "https://indicator.example/path"
const editors: Editor[] = []

function createEditor(content = "", disableAutoLink = true) {
  const editor = new Editor({
    element: document.createElement("div"),
    extensions: [
      StarterKit.configure({ link: getAutomaticLinkOptions(disableAutoLink) }),
      Table,
      TableRow,
      TableCell,
      TableHeader,
      TaskList,
      TaskItem.configure({ nested: true }),
      createEditorMarkdown(disableAutoLink),
    ],
    contentType: "markdown",
    content,
  })
  editors.push(editor)
  return editor
}

afterEach(() => {
  for (const editor of editors.splice(0)) {
    editor.destroy()
  }
})

test.each([true, false])(
  "typing a bare URL only makes a link with automatic linking enabled (disabled: %s)",
  (disableAutoLink) => {
    const editor = createEditor("", disableAutoLink)

    editor.view.dispatch(editor.state.tr.insertText(URL))
    editor.view.dispatch(editor.state.tr.insertText(" "))

    expect(editor.view.dom.textContent).toContain(URL)
    expect(editor.view.dom.querySelectorAll("a")).toHaveLength(
      disableAutoLink ? 0 : 1
    )
  }
)

test("keeps a pasted URL as plain text", () => {
  const editor = createEditor()

  fireEvent.paste(editor.view.dom, {
    clipboardData: {
      types: ["text/plain"],
      getData: (type: string) => (type === "text/plain" ? URL : ""),
    },
  })
  expect(editor.view.dom.textContent).toContain(URL)
  expect(editor.view.dom.querySelector("a")).toBeNull()
})

test("preserves underscores in a bare URL across loading and saving Markdown", () => {
  const url = "https://indicator.example/_health_/status"
  const editor = createEditor(`Indicator: ${url}`)
  const reloadedEditor = createEditor(editor.getMarkdown())

  for (const instance of [editor, reloadedEditor]) {
    expect(instance.view.dom.textContent).toBe(`Indicator: ${url}`)
    expect(instance.view.dom.querySelector("a, em")).toBeNull()
  }
})

test.each(["_", "~"])(
  "preserves an escaped trailing %s in a bare URL across save and reload",
  (character) => {
    const url = "https://indicator.example/foo"
    const markdown = `${url}\\${character}`
    const editor = createEditor(markdown)
    const reloadedEditor = createEditor(editor.getMarkdown())

    for (const instance of [editor, reloadedEditor]) {
      expect(instance.view.dom.textContent).toBe(`${url}${character}`)
      expect(instance.view.dom.querySelector("a")).toBeNull()
      expect(instance.getMarkdown()).toBe(markdown)
    }
  }
)

test("preserves an explicit Markdown link immediately after a bare URL", () => {
  const url = "https://a.example"
  const editor = createEditor(`${url}[docs](https://docs.example)`)

  expect(editor.view.dom.textContent).toBe(`${url}docs`)
  expect(editor.view.dom.querySelectorAll("a")).toHaveLength(1)
  const link = editor.view.dom.querySelector("a")
  expect(link).toHaveAttribute("href", "https://docs.example")
  expect(link).toHaveTextContent("docs")
})

test("loads bare URLs as text while preserving explicit links and GFM", () => {
  const editor = createEditor(
    `Indicator: ${URL}\n\n[safe](https://docs.example)\n\n| Head |\n| --- |\n| Cell |\n\n- [x] task`
  )

  expect(editor.view.dom.textContent).toContain(URL)
  expect(editor.view.dom.querySelectorAll("a")).toHaveLength(1)
  expect(editor.view.dom.querySelector("a")).toHaveAttribute(
    "href",
    "https://docs.example"
  )
  expect(editor.view.dom.querySelector("a")).toHaveTextContent("safe")
  expect(editor.view.dom.querySelector("table")).toHaveTextContent("Cell")
  expect(
    editor.view.dom.querySelector('[data-type="taskList"]')
  ).toHaveTextContent("task")

  const sharedEditor = createEditor(URL, false)
  expect(sharedEditor.view.dom.querySelector("a")).toHaveAttribute("href", URL)
})
