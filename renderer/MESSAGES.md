# Imark Sandboxed Guest Renderer — Message Protocol

This document defines the typed `postMessage` contract between the Hermes Desktop host pane (`desktop/plugin.js`) and the sandboxed Imark guest renderer (`renderer/dist/shell.html`, loaded inside `<SandboxedFrame sandbox="allow-scripts">` via `data:text/html;base64,...`).

## Security & Origin Rules

- The guest runs inside a sandboxed iframe with an opaque (`null`) origin and **no** `allow-same-origin`.
- **Host -> Guest:** The host sends commands with `frameRef.current.contentWindow.postMessage(payload, '*')`. The guest accepts messages **only** when `event.source === window.parent` and `event.data` is a plain object matching a known `type` and schema.
- **Guest -> Host:** The guest shims `window.webkit.messageHandlers.imark.postMessage(payload)` to `window.parent.postMessage(payload, '*')`. The host **must** verify `event.source === frameRef.current.contentWindow`, validate `event.data.type` against the allowlist below, bound string/array lengths, and never trust arbitrary file paths or REST routes from the guest.
- **No network fetch:** CSP blocks all network connections (`default-src 'none'; connect-src 'none'; img-src data:; font-src data:`). Local images are substituted strictly from `localImages` (keyed by exact raw `src` string, validated `data:image/{png,jpeg,gif,webp,avif};base64,...`).

## Line Conventions

- `afterLine` (in `commentInsert`), `start`/`end` (in `commentUpdate` / `commentRemove`), and `line` (in `task`) are **0-based** file line indices.
- `occurrence` is **1-based** (`nth` occurrence of `quote` within the enclosing block).

## Host -> Guest Messages

| `type` | Payload Fields | Notes |
| --- | --- | --- |
| `render` | `markdown: string`, `path?: string \| null`, `theme?: 'light' \| 'dark'`, `preview?: boolean`, `rail?: 'left' \| 'right' \| '' \| null`, `frontMatter?: boolean`, `commentingControls?: boolean`, `scroll?: number`, `anchor?: string`, `localImages?: Record<string, string>`, `revision?: string \| null` | Renders sanitized markdown, KaTeX, Mermaid, and `<!-- imark -->` notes. `revision` is an opaque string (max 128 chars; `null` when absent). |
| `setTheme` | `theme: 'light' \| 'dark'` | Updates theme and redraws Mermaid diagrams. |
| `setWidth` | `width: 'narrow' \| 'normal' \| 'wide'` | Updates reading column width while preserving scroll position. |
| `setFrontMatter` | `shown: boolean` | Shows or hides the front-matter card. |
| `setCommentingControls` | `enabled: boolean` | Enables/disables margin `+` and in-frame comment popover. |
| `setPreview` | `enabled: boolean` | Toggles read-only preview mode (disables task checkboxes and commenting). |
| `setRail` | `side: 'left' \| 'right' \| '' \| null` | Moves or hides the outline/notes rail. |
| `setTextScale` | `scale: number` (10..32) | Adjusts `--size-body` in px while preserving scroll position. |
| `setTopInset` | `points: number` (>= 0) | Sets `--top-inset` for sticky toolbar clearance. |
| `setReviewing` | `enabled: boolean` | Expands/collapses all note cards ("Show All"). |
| `stepNote` | `delta: number` | Steps to next/previous note (`1` or `-1`). |
| `revealNote` | `index: number` | Scrolls to and opens the note at `index`. |
| `find` | `query: string` | Highlights matches and emits `find`. |
| `findStep` | `delta: number` | Steps active find match (`1` or `-1`). |
| `findClear` | — | Clears find highlights. |
| `scrollToAnchor` | `anchor: string` | Smooth-scrolls to heading id or `#L<n>` line anchor. |
| `scrollToOffset` | `y: number` | Smooth-scrolls to vertical pixel offset `y`. |
| `scrollToLine` | `line: number` | Scrolls to 0-based file line `line`. |
| `clearSelection` | — | Clears text selection and block highlight. |
| `markMissing` | `targets: string[]` | Marks unresolved `[[wikilink]]` targets with `data-missing="true"`. |

## Guest -> Host Messages

| `type` | Payload Fields | Notes |
| --- | --- | --- |
| `ready` | — | Emitted once when the guest script finishes initializing. |
| `rendered` | — | Emitted after `render` completes (including Mermaid diagrams). |
| `toc` | `items: Array<{ id: string, level: number, title: string }>` | Extracted headings H1–H6. |
| `comments` | `count: number`, `reviewing: boolean`, `items: Array<{ quote, colour, by, when, text, orphan, scope? }>` | Attached notes in document order. |
| `meta` | `words: number`, `minutes: number` | Word count and estimated reading time. |
| `task` | `line: number`, `checked: boolean`, `revision: string \| null` | Task checkbox toggle (`line` is 0-based; `revision` echoes current render revision). |
| `commentInsert` | `quote: string`, `body: string`, `color: 'standard' \| 'amber' \| 'green' \| 'blue' \| 'red'`, `afterLine: number`, `occurrence: number`, `scope: 'block' \| 'file'`, `revision: string \| null` | Submitted from in-frame selection or margin `+` popover. List/table selections translate to piece quote and `afterLine` after the enclosing list/table. `revision` echoes the revision captured when the action row or composer opened. |
| `commentUpdate` | `start: number`, `end: number`, `body: string`, `color: 'standard' \| 'amber' \| 'green' \| 'blue' \| 'red'`, `revision: string \| null` | Submitted from in-frame Edit popover (0-based inclusive `start..end`). `revision` echoes the revision captured when the composer opened. |
| `commentRemove` | `start: number`, `end: number`, `revision: string \| null` | Emitted when clicking Delete on a note card (0-based inclusive `start..end`; `revision` echoes current render revision). |
| `composer` | `open: boolean`, `dirty: boolean` | Emitted on every composer state transition (`open/clean`, `open/dirty`, `closed`). Host panes can use `dirty: true` to defer re-renders while editing. |
| `selection` | `text: string`, `rect: { x, y, width, height }`, `inline: { start, end } \| null`, `block: { start, end } \| null`, `occurrence: number`, `directComment?: boolean` | Informational selection / `+` click event. |
| `selectionCleared` | — | Emitted when document selection is cleared. |
| `openExternal` | `url: string` | Safe `http:`, `https:`, or `mailto:` link click. |
| `openLocal` | `path: string`, `anchor: string` | Relative local link click. |
| `openWiki` | `target: string` | `[[wikilink]]` click. |
| `find` | `count: number`, `index: number` | Find match count and 1-based current index. |
| `active` | `id: string` | Active heading id near top of viewport. |
| `scrolled` | `y: number` | Current scroll Y offset. |
| `jump` | `from: number`, `to: number` | Emitted on anchor jump for back/forward history. |
| `wikilinks` | `targets: string[]` | Unique `[[wikilink]]` targets present in the document. |

## Revision & Dirty Composer Semantics

- The host may pass an opaque `revision` string (at most 128 characters) in `render`. When omitted or invalid, the guest treats it as `null`.
- The guest captures the active `revision` when the selection action row or comment composer opens, and echoes that captured `revision` on `commentInsert` and `commentUpdate` (even if a re-render occurred while a dirty draft was preserved). `task` and `commentRemove` echo the current render's `revision`.
- The guest emits `{ type: 'composer', open, dirty }` on every state transition so the host pane can defer poll/change re-renders while a draft is open or dirty.
- If a `commentInsert`, `commentUpdate`, `commentRemove`, or `task` arrives at the host with a `revision` that does not match the host's current document revision, the host **must** treat the mismatch as a recoverable stale conflict and keep the user's `body` (preserving the draft for re-anchoring or retry rather than discarding it).
