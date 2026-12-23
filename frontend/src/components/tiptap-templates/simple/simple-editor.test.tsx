import { act, render, waitFor } from "@testing-library/react"
import type { Editor } from "@tiptap/react"
import { SimpleEditor } from "@/components/tiptap-templates/simple/simple-editor"

jest.mock("react-hotkeys-hook", () => ({
  useHotkeys: jest.fn(),
}))

beforeAll(() => {
  Object.defineProperty(window, "matchMedia", {
    writable: true,
    value: jest.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: jest.fn(),
      removeListener: jest.fn(),
      addEventListener: jest.fn(),
      removeEventListener: jest.fn(),
      dispatchEvent: jest.fn(),
    })),
  })
})

describe("SimpleEditor trailing node regression", () => {
  it("does not mutate markdown or fire onChange on selection-only transactions for list-ending docs", async () => {
    const markdown =
      "# Heading\n\nSome **markdown** description\n\n- item 1\n- item 2"
    const onChange = jest.fn()
    const editorRef: { current: Editor | null } = { current: null }

    render(
      <SimpleEditor
        value={markdown}
        onChange={onChange}
        showToolbar={false}
        onEditorReady={(editor) => {
          editorRef.current = editor
        }}
      />
    )

    await waitFor(() => {
      expect(editorRef.current).not.toBeNull()
    })

    const editor = editorRef.current
    if (!editor) {
      throw new Error("Expected editor instance")
    }

    const extensionNames = editor.extensionManager.extensions.map(
      (ext) => ext.name
    )
    expect(extensionNames).not.toContain("trailingNode")

    // Simulate clicking inside the document (selection-only transaction).
    act(() => {
      editor.commands.setTextSelection(1)
    })

    expect(onChange).not.toHaveBeenCalled()
    expect(editor.getMarkdown()).not.toMatch(/\n\n$/)
  })
})
