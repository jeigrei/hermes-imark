# Imark Sandboxed Guest Renderer — Message Protocol

This document defines the typed `postMessage` contract between the Hermes Desktop host pane (`desktop/plugin.js`) and the sandboxed Imark guest renderer (`renderer/dist/bootstrap.html` + verified parts `bundle.css`, `mermaid.js`, `bundle.js`, loaded inside `<SandboxedFrame sandbox="allow-scripts">` via a `<1 MiB` `data:text/html;base64,...` URL).

## Bootstrap Delivery & Trust Boundary (`imark-bootstrap/v1`)

1. **Why a bootstrap shell:** `renderer/dist/shell.html` (~12.3 MB) produces a ~16.45M-char `data:` URL that exceeds Chromium/Electron's 2 MiB `url::kMaxURLChars` limit on `<iframe src="data:...">`. Instead, the host fetches `GET /api/plugins/imark/renderer-bootstrap` (authenticated via `ctx.rest`) and loads `bootstrapHtml` (~15 KB) as `data:text/html;base64,...` (`< 1 MiB`).
2. **Opaque origin & Web Crypto:** Inside native `<iframe sandbox="allow-scripts" src="data:...">`, `window.origin` is `'null'` and `window.isSecureContext` is `false`, so `crypto.subtle` is `undefined`. (On the browser-hosted web intermediary path, `webapp-guest.html` nests a `srcdoc` guest where `window.origin` is `'null'`, `window.isSecureContext` is `true`, and `crypto.subtle` is present.) To work identically in both contexts without weakening the sandbox, the bootstrap's CSP-hashed inline `<script>` (`'sha256-...'`) uses `crypto.getRandomValues` for `bootNonce` and a self-contained pure-JS FIPS 180-4 SHA-256 implementation over UTF-8 bytes.
3. **Trust boundary & why CSP `blob:` is NOT the integrity boundary:** `bootstrap.html` sets:
   `default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:; script-src 'sha256-<bootstrapScriptHash>' blob:; connect-src 'none'; frame-src 'none'; object-src 'none'; form-action 'none'; base-uri 'none';`
   - **CSP `blob:` admits *any* `blob:` script created by code already in the realm.** CSP alone does not verify `blob:` contents.
   - **No unverified code can run:** Initially, only the CSP-hashed bootstrap `<script>` can execute. It pins the exact ordered `EXPECTED_PARTS` (`bundle.css`, `mermaid.js`, `bundle.js`), their `kind`, `byteLength`, and `sha256` hex digests inside its hashed script.
   - It accepts messages strictly from `event.source === window.parent` (the host frame on native Desktop; on web, the `webapp-guest.html` shell, which only relays down from its own app-origin parent — integrity never rests on sender authentication alone), rejects out-of-order, duplicate, missing, malformed, or wrong-nonce/session messages, and verifies **all** parts' byte lengths and SHA-256 hashes **before** creating or executing **any** `blob:` URL.
   - Before executing the verified `blob:` parts, it removes the bootstrap message listener so late/replayed `bootstrapInit`/`bootstrapPart` messages cannot re-trigger execution.
   - Inline event handlers and `javascript:` URLs are blocked by the hash-only `script-src` (no `'unsafe-inline'` or `'unsafe-hashes'`). `<script>` elements inserted through `innerHTML` are inert. `shared/sanitize.js` strips `<script>`, `<iframe>`, `<object>`, `<embed>`, `<meta>`, `<base>`, `<form>`, `<link>`, `<style>`, event handlers, and unsafe URLs from rendered Markdown, and `frame-src 'none'` / `object-src 'none'` block subframes and plugins.
   - The verified bundles (`bundle.js` and `mermaid.js`) contain zero `createObjectURL` or `createContextualFragment` calls (this invariant must be rechecked on every dependency bump).
   - CSS retains `'unsafe-inline'` from the approved shell, but cannot fetch external resources or execute code (`img-src data:`, `font-src data:`, `connect-src 'none'`).

### Bootstrap Handshake Messages

| Direction | `type` | Payload Fields | Notes |
| --- | --- | --- | --- |
| Guest -> Host | `bootstrapReady` | `protocol: 'imark-bootstrap/v1'`, `bootNonce: string` | Emitted once on bootstrap load with a fresh 128-bit hex `bootNonce`. |
| Host -> Guest | `bootstrapInit` | `protocol: 'imark-bootstrap/v1'`, `bootNonce: string`, `sessionId: string`, `totalParts: 3` | Sent once in response to `bootstrapReady`. `sessionId` is `[A-Za-z0-9_-]{16,128}`. |
| Host -> Guest | `bootstrapPart` | `protocol: 'imark-bootstrap/v1'`, `bootNonce: string`, `sessionId: string`, `index: 0\|1\|2`, `id: string`, `kind: 'css'\|'js'`, `sha256: string`, `byteLength: number`, `data: string` | Sent in exact order `0: bundle.css`, `1: mermaid.js`, `2: bundle.js`. |
| Guest -> Host | `bootstrapError` | `protocol: 'imark-bootstrap/v1'`, `code: string`, `message: string`, `bootNonce: string \| null`, `sessionId: string \| null` | Emitted on any validation, hash, sequencing, or timeout failure; guest also shows a visible error banner. |
| Guest -> Host | `ready` | — | Emitted by `bundle.js` once all verified parts have executed and the document bridge is active. |

### Host Integration Contract (`desktop/bootstrap_client.mjs`)

- Fetch `/renderer-bootstrap`, build the `< 1 MiB` URL with `toBootstrapDataUrl(res.bootstrapHtml)`, and drive the handshake with `createBootstrapController({ frame, getFrameWindow, postToFrame, onStateChange, timeoutMs })`.
- **Host frame-source authentication:** Always pass `frame` (or `getFrameWindow: () => frame.contentWindow`) to `createBootstrapController` and pass the raw `MessageEvent` (`event`) to `ctrl.handleMessage(event)`. The controller ignores any message where `event.source !== expectedWindow` (on web, `expectedWindow` is the `webapp-guest.html` shell window per `SandboxedFrame`'s relay contract), preventing rogue sibling frames from hijacking `bootstrapReady`, spoofing `ready`, or triggering `bootstrapError`. The host's own message listener must likewise verify `event.source === frame.contentWindow` before acting on any guest message.
- **Guest reload handling:** If the authenticated frame reloads and sends `bootstrapReady` with a *new* `bootNonce`, `createBootstrapController` restarts the bootstrap session (generates a new `sessionId`, resends parts, resets the timeout timer). A duplicate `bootstrapReady` with the *same* `bootNonce` is ignored.
- **Ordering rule 1 (`start` before load):** Call `ctrl.start(bundle)` **before** setting `frame.src` (native) or posting `hermes-preview-document` (web), because `bootstrapReady` arrives before the frame's `load` event.
- **Ordering rule 2 (no non-bootstrap messages before `ready`):** Post **nothing** except bootstrap messages (`bootstrapInit`, `bootstrapPart`) until `ready` is received; any other parent message arriving during bootstrap fails the guest's bootstrap state machine (`unexpected_message`).
- Surface `loading` and `failed` states visibly in the pane (never leave a silent blank pane) and call `controller.dispose()` on unmount/navigation to clean up timers.
- Filter `hermes-guest-loaded` (sent by the browser-hosted Desktop `/assets/webapp-guest.html` intermediary) before handling guest commands.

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
