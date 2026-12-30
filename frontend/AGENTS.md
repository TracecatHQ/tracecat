# Frontend agent notes

Use these rules for work in `frontend/`.

## TypeScript and file conventions

Biome (`frontend/biome.jsonc`) enforces the rules marked *(lint)* in both
pre-commit (`biome-check`) and CI (`lint-frontend.yml`).

- Use kebab-case for file names.
- Use camelCase for functions and variables, and `UPPERCASE_SNAKE_CASE` for
  constants.
- Prefer named exports over default exports.
- Never use `any` *(lint: `noExplicitAny`)*; use precise types or `unknown`.
- Never call raw `JSON.parse(...)` *(lint: `frontend/lint/no-json-parse.grit`)*:
  it returns `any`. Parse through `parseJson(raw)` from `@/lib/json`, which
  returns `unknown`, then narrow with Zod, a type guard, `instanceof`, or `in`.
- Never cast with `as` *(lint: `frontend/lint/no-casts.grit`; `as const` is
  allowed)* or assert non-null with `!` *(lint: `noNonNullAssertion`)*. Narrow
  with Zod, type guards, `instanceof`, `in`, or explicit invariant checks
  instead. Tests (`tests/**`, `__tests__/**`, `*.test.*`, `*.spec.*`) and
  generated code (`src/client/**`) are exempt; legacy files listed with
  `// typing-baseline` in `frontend/biome.jsonc` are still checked on newly
  added or modified lines by `frontend/lint/check-diff.mjs` (in both
  pre-commit `pnpm -C frontend check` and CI `lint-frontend.yml`). Never add
  new `// typing-baseline` entries; remove entries as legacy files are cleaned
  up.
- Avoid nested ternaries. Use `if`/`else` or `switch`.
- Write JSDoc for exported functions, hooks, components, and types.

## Frontend structure

- Put shared hooks in `frontend/src/hooks/`.
- If a new frontend type can be generated from backend contracts, prefer
  `just gen-client-ci` over hand-maintained duplicate types.
- When handling generated frontend types, do not import `$`-prefixed variables
  unless you intentionally need the schema object.

## Frontend type generation

- Prefer generated types over hand-maintained duplicates when backend schemas
  already define the contract.
- Regenerate the client with `just gen-client-ci` before introducing a new
  handwritten type that mirrors backend API data.

## Global UI shells

- Treat anything mounted from `frontend/src/app/layout.tsx` as globally live on
  every route, including logged-out and public pages.
- Do not add unconditional authenticated hooks to global shells such as modals,
  toasters, providers, and persistent sidebars.
- If a global modal only needs data when opened, either lazily mount the
  data-owning content only when `open === true` or gate every query with an
  explicit `enabled` condition tied to that state.

## Reachability after refactors

- Before deleting a route-based settings page, verify there is still a
  user-visible path to the same functionality on every intended surface.
- Do not assume "mounted globally" means "reachable globally". Trace the actual
  opener through `setOpen(...)`, links, buttons, and layouts.
- When a fallback depends on client state such as cookies or last-viewed
  workspace IDs, test the empty and stale cases explicitly.

## UI design rules

- Keep the UI flat and minimal. Do not add shadows unless the change explicitly
  calls for them.
- Avoid nested card-on-card container stacks.
- Prefer neutral colors unless product requirements call for color.
- Do not add child backgrounds that cut across a parent container's rounded
  border corners.
- Use "Title case example" style for UI copy rather than full title case.
- Do not use all-caps for titles, headings, or field labels, and do not reach
  for the `uppercase` utility on them. Use sentence case instead.
- Represent agents with `MousePointerClickIcon` (lucide), the same icon as the
  Agents entry in the sidebar. Do not use `BotIcon` or any robot glyph for
  agents; reserve `BotIcon` for non-agent machine identities such as service
  accounts.
- Align stacked horizontal bands on a shared vertical grid: when a toolbar,
  table header, and rows share a leading gutter (such as a select checkbox),
  match the gutter width plus gap across every band so the first content column
  starts at the exact same x-offset and keeps equal spacing from the control.
- Keep shell dividers consistent across sibling tabs and avoid decorative
  vertical guide lines (`border-l`): do not add a vertical border between a
  shared icon rail and one tab's panel when sibling tabs omit it (which breaks
  symmetric spacing around the rail), and indent nested collapsible items
  cleanly to align with their parent label instead of adding tree-connector
  borders.

## App shell and page patterns

Every page reuses one of a few known layouts. Before building a page, find the
closest existing page and copy its pattern; do not invent a page-specific one.

- Navigation: the icon rail (tooltips, no labels) picks a section; the
  secondary panel lists its sub-pages under small muted group labels. Put
  sub-pages in the panel, not as tabs in the page header, and nest a related
  feature under its parent group instead of adding a rail item. Use flat
  groups under subheaders, not indented trees.
- One header per page: the top controls header holds the breadcrumbs
  (`Org > Workspace > Page > Subpage`, chevron separators, small muted text)
  and page-level actions such as create, sync or backfill on the right. Do not
  add a second title, description or header bar under it.
- Align the breadcrumb, search icon, and the first slot in the table header
  and rows. When rows have checkboxes, put select-all at the same x-offset,
  before View/Filter in the existing filter toolbar, like Cases. Put counts
  and bulk actions in existing toolbars; never add a separate band for them.
- List and table pages use `TablePage`, `PageToolbar` and `PageFilterBar`
  (`components/page-toolbar.tsx`): search on the left; counts, then
  pagination, with the page-size limit as the rightmost control; filters in
  the Cases style (`+` to add, is / is not) in the band below; a text "Reset"
  button, not "Clear" or an icon. No pagination footer. Leave out limit and
  pagination when a list is always small, and leave out a filter that does not
  fit compactly.
- Members, Roles, Service accounts, platform Users, and MCP access use
  accordion rows: chevron, icon, and name with badges on the row, counts and
  last activity on the right, and details in the expanded panel. Place the
  row menu at the trailing edge where applicable; omit the column header band.
- Rows that open something are real links (new tab on middle- or Cmd-click).
  Every actionable row has both a trailing `...` menu and a right-click menu
  with the same items (`components/ui/row-menu.tsx`). Keep the ellipsis on
  the same line at the right edge; make it non-shrinking and truncate row
  content instead of wrapping. Bulk actions go through `BulkActionsPalette`.
- Non-table settings pages use the flat settings layout below: no nested
  cards, grid containers, callouts or intro description under the title.
- Buttons in headers and toolbars are compact (`size="sm"`, usually
  `variant="outline"`); do not use large primary buttons.
- Use a dialog for single-item create or edit forms; keep drawers for browsing
  rich details. See "When to use a dialog" under Dialogs.
- Persist user-toggled view state (accordions, panel widths) across navigation
  to a detail page and back.

## Empty, blocked and feedback states

- Empty lists use `ListEmptyState`; plan-gated pages use
  `EntitlementRequiredEmptyState`. Both center horizontally and vertically in
  the full page height. Do not hand-roll another empty or upgrade state.
- Every empty state has a title and exactly one short sentence of subtext.
- Product copy never mentions env vars, feature flags, deployment settings or
  other operator-only configuration. Admin setup belongs in docs.
- Hide navigation and data a user lacks permission for (settings groups,
  sensitive member fields such as MFA status) instead of showing them
  disabled. Gate in the API response too, not only in the UI.
- A blocked action is blocked before the request is sent; show a toast as the
  feedback. Never warn and then save anyway, and do not use a permanent
  callout for it. Do not toast expected states.
- Each setting lives at exactly one scope (workspace, organization or
  platform); do not duplicate it at another scope.
- Show an object's attributes on that object's own page, not as a duplicate
  list on a related page.

## Input and focus consistency

- Interactive inputs should use the standard inset focus ring:
  `ring-1 ring-inset ring-ring`.
- Do not use outset ring patterns such as `ring-2` with `ring-offset-2` on
  form inputs.
- Container-based inputs such as `MultiTagCommandInput` should use
  `focus-within:` while keeping the same visual ring treatment as standard
  inputs.
- For shortcut UI, render keys with `Kbd` and prefer
  `parseShortcutKeys` from `frontend/src/lib/tiptap-utils.ts`.

## Dialogs

New dialogs follow the flat panel convention in
`frontend/src/components/ui/dialog.tsx`. The agent preset "Add tools" dialog
(`components/tools/tool-picker-dialog.tsx`) is the reference look.

```tsx
<Dialog open={open} onOpenChange={setOpen}>
  <DialogContent size="md">
    <DialogHeader>
      <DialogTitle>Create thing</DialogTitle>
      <DialogDescription>One line on what this does.</DialogDescription>
    </DialogHeader>
    <DialogBody>{/* fields */}</DialogBody>
    <DialogFooter>
      <Button size="sm" onClick={handleCreate}>
        Create
      </Button>
    </DialogFooter>
  </DialogContent>
</Dialog>
```

### When to use a dialog

Unless explicitly asked otherwise, configuring one item happens in a dialog,
not inline. This covers forms with their own Save, Create or Connect button,
editable tables, and code or YAML editors. If you are unsure which approach
is best for the UI and UX (dialog or inline, which surface, what size),
always ask the user before building it.

- Do not build these inside a side panel tab, a detail page section, an
  accordion row, a popover, a `Sheet`, or a hand-rolled `<aside>`. The
  workflow trigger panel, trigger detail pages, and Channels were migrated
  away from this.
- The surface itself shows a read-only summary plus one obvious button that
  opens the dialog ("Manage schedules", "Edit settings"). Do not hide the
  only entry point in a row menu.
- When an item is configured from more than one surface (the workflow canvas
  and the global Triggers view), both open the same dialog component.
- A list of sub-items (a workflow's schedules) lives in the same dialog as
  its create and edit form: list view first, then the form in place with a
  back link. Do not stack a second dialog on top.
- Pick the size by content, and go wider or taller rather than cramming:
  `sm` for one or two fields, `md` for a short form, `lg` for a form with a
  code editor or a list, `xl` for a full editor. Shrink a dialog that is
  mostly empty.
- Lead with the fields most users set. Put rarely used fields behind a
  collapsed "Advanced" section that opens by itself when one has a value or
  an error.
- A user who can read but not update opens the same dialog read-only: fields
  disabled, no footer action, and the button reads "View" instead of "Edit".
- Still inline by design: auto-saving settings rows (see the settings layout
  below), single controls that save on change (a per-row select or switch),
  property panels for the selected canvas node, and full-page editors (action
  panel, agent builder, form editor, skills studio).

### Dialog structure

- Always set `size` on `DialogContent` (`sm` 320px, `md` 520px, `lg` 680px,
  `xl` 840px). Heights are fixed and capped to the viewport, so the dialog does
  not jump as content changes.
- Put scrollable content in `DialogBody`, which wraps the shadcn `ScrollArea`.
  Do not add another `ScrollArea` or `overflow-auto` wrapper inside it unless
  it is a distinct list or table viewport.
- Keep `DialogHeader` to the title and description. Put alerts, tabs, and
  fields in `DialogBody`.
- Put primary actions in `DialogFooter` with `size="sm"` buttons.
- Do not duplicate dismiss controls. Regular dialogs already render an X, so do
  not add Cancel or Close buttons. `AlertDialog` confirmations have no X and
  keep `AlertDialogCancel`.
- Every dialog, sheet, and drawer closes on Escape. Do not block it with
  `onEscapeKeyDown`; `preventDefault` there only when a nested surface (an
  autocomplete, a code editor's Find panel, an inline cell editor, a pinned
  pane) takes that Escape instead, or, in a non-modal drawer, when focus is
  outside it.
- JSON and code editors in a dialog need a minimum height that fills most of
  the body on open (for example `[&_.cm-editor]:min-h-[220px]`). Let them grow
  with content and scroll inside `DialogBody`.
- Jest mocks of `@/components/ui/dialog` must export `DialogBody`.

## Standard settings/admin layout

New and migrated settings pages use the components in
`frontend/src/components/settings/settings-layout.tsx`. The workspace General
page (`app/workspaces/[workspaceId]/general/page.tsx`) is the reference look.

```tsx
<SettingsPage title="General">
  <SettingsSection title="Workflows">
    <SettingsCard>
      <SettingsRow label="Unlimited timeout" description="What it does.">
        <Switch checked={unlimitedTimeout} onCheckedChange={saveTimeout} />
      </SettingsRow>
    </SettingsCard>
  </SettingsSection>
</SettingsPage>
```

- `SettingsPage` owns the `size-full overflow-auto` wrapper and the centered
  column: 720px by default, `width="wide"` (1000px) when the main content is a
  table. Do not wrap it in another scroll container.
- Group related settings in one `SettingsCard` per `SettingsSection`. One row
  per setting: label and description on the left, control on the right. Do not
  give each setting its own bordered box.
- For `react-hook-form` fields, pass `SETTINGS_ROW_CLASS_NAME` to `FormItem`
  instead of `SettingsRow`, so label and control stay linked.
- Auto-save changed, valid text, number and URL fields on Enter or blur, not
  on each keystroke. Escape discards edits. Use `AutoSaveInput` from
  `components/settings/auto-save-input.tsx` for these fields.
- Save switches, selects and color pickers on change. Show errors inline or
  with an error toast and restore the last saved value. Use a quiet success
  toast or none when the page already reflects the change.
- Do not add Save or Update settings buttons. Keep buttons for explicit
  actions such as uploading, connecting or deleting. Outline irreversible
  actions with `variant="destructive"` on the card.
- If the page has a back link, place it above the header row.
- Pages not yet migrated keep the older hand-written wrapper
  (`container max-w-[1000px] space-y-12`); migrate them when you touch them.

## Review checklist for settings work

- Closed modal: no authenticated network requests should fire.
- Public or logged-out routes: no avoidable 401s from inactive UI.
- Workspace and org settings entrypoints: confirm the feature is reachable from
  the intended routes.
- Role and entitlement gating: verify both visible and blocked states, not just
  the happy path.
